"""Exercise HTTPS routing, SNI reload, failover, and HTTP/1.1 connection reuse."""
import argparse
import asyncio
import gzip
import json
import os
import socket
import ssl
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection, HTTPResponse
from http.server import ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread

from proxy_streaming import Origin as StreamingOrigin
from reload import free_port, listening, publish, reload, stop, wait_until
from routing import Origin, JAPKA
from sendfile import LARGE, read_exact_body, read_head, request

REUSE_PAUSE = 0.02
LARGE_PATH = "/large.txt"
RELOAD_ROUTE = "/h3-reload/check"
ALT_SVC_ROUTE = "/api/edge-alt-svc"
IP_POLICY_ROUTE = "/api/edge-ip-policy"
HAS_QUICHE = sys.platform in ("darwin", "linux", "win32")
QUICHE_H3 = b"Japka HTTP/3 backend: quiche"
QUICHE_DRAIN = b"draining quiche"

if os.name == "nt" and "JAPKA" not in os.environ:
    JAPKA += ".exe"


class EdgeOrigin(Origin):
    protocol_version = "HTTP/1.1"

    def end_headers(self):
        if self.path == RELOAD_ROUTE:
            self.send_header("X-Upstream-Host", self.headers["Host"])
        super().end_headers()

    def do_GET(self):
        if self.path == IP_POLICY_ROUTE:
            self.server.h3_policy_requests.put(self.path)
        if self.path == ALT_SVC_ROUTE:
            self.send_response(200)
            self.send_header("Alt-Svc", 'h3=":12345", h2=":23456"')
            self.send_header("Alt-Svc", 'h3-29=":34567"')
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if self.path == "/api/split":
            return StreamingOrigin.do_GET(self)
        if self.path == "/api/edge-trailers":
            from edge import send_stream

            return send_stream(self.connection, self.server.h3_release)
        if self.path == "/api/drain":
            return self.incomplete_response(timeout=None)
        if self.path != "/api/cancel":
            return super().do_GET()
        self.incomplete_response()

    def incomplete_response(self, timeout=5):
        # Leave the body incomplete so an upstream close proves cancellation.
        self.connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nfirst")
        self.close_connection = True
        self.connection.settimeout(timeout)
        try:
            closed = self.connection.recv(1) == b""
        except ConnectionResetError:
            closed = True
        except TimeoutError:
            closed = False
        if closed:
            self.server.cancelled.set()

    def do_POST(self):
        if self.path == "/upload/truncated":
            return self.truncated_upload()
        assert self.path in ("/upload/echo", "/upload/cancel"), self.path
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/upload/cancel":
            return self.incomplete_response()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def truncated_upload(self):
        self.close_connection = True
        self.connection.settimeout(5)
        chunked = self.headers.get("Transfer-Encoding") == "chunked"
        if chunked:
            assert int(self.rfile.readline(), 16) == 1
        assert self.rfile.read(1) == b"x"
        if chunked:
            assert self.rfile.read(2) == b"\r\n"
        closed = Event()
        self.server.truncated_uploads.put(closed)
        try:
            if self.rfile.read(1) == b"":
                closed.set()
        except ConnectionResetError:
            closed.set()
        except TimeoutError:
            pass


def certificate(root, label, dns):
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={dns}/O={label}", "-addext", f"subjectAltName=DNS:{dns}",
                    "-keyout", str(root / f"{label}.key"), "-out", str(root / f"{label}.pem")],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return {"cert": f"{label}.pem", "key": f"{label}.key"}


async def check_h3(port, hostname, cert, release=None, *, route=False, before_release=None):
    from edge import check_proxy_stream, verified_h3

    async with asyncio.timeout(15):
        async with verified_h3(port, cert, hostname) as client:
            headers, body, trailers = await client.request(port, LARGE_PATH)
            assert headers[b":status"] == b"200" and body == LARGE and not trailers
            assert int(headers[b"content-length"]) == len(LARGE)
            if release is not None:
                await check_proxy_stream(client, port, release, before_release=before_release)
            if route:
                headers, body, _ = await client.request(port, RELOAD_ROUTE)
                assert (headers[b":status"], body) == (b"200", f"healthy {RELOAD_ROUTE}".encode())
                assert headers[b"x-upstream-host"] == f"{hostname}:{port}".encode(), headers


async def check_h3_routes_reload(proc, log, path, config, port, cert, upstream):
    from edge import verified_h3

    async with asyncio.timeout(15):
        async with verified_h3(port, cert, "default.test") as client:
            headers, _, _ = await client.request(port, RELOAD_ROUTE)
            assert headers[b":status"] == b"404", headers
            config["routes"] = [
                {"prefix": "/api/", "upstreams": [upstream]},
                {"prefix": "/h3-reload/", "upstreams": [upstream], "preserve_host": True},
            ]
            publish(path, config)
            offset = log.stat().st_size
            await asyncio.to_thread(reload, proc, log, b"configuration reloaded")
            headers, body, _ = await client.request(port, RELOAD_ROUTE)
            assert (headers[b":status"], body) == (b"200", f"healthy {RELOAD_ROUTE}".encode())
            assert headers[b"x-upstream-host"] == f"default.test:{port}".encode(), headers
            changes = log.read_bytes()[offset:]
            assert QUICHE_H3 not in changes and QUICHE_DRAIN not in changes, changes


def wait_for_h3_backend(proc, log, marker, offset=0):
    wait_until(proc, log, marker, lambda: marker in log.read_bytes()[offset:])


@contextmanager
def h2_connection(port, cert, hostname):
    from h2.config import H2Configuration
    from h2.connection import H2Connection
    from h2.events import ConnectionTerminated, DataReceived, ResponseReceived, StreamEnded, StreamReset

    trust = ssl.create_default_context(cafile=str(cert))
    trust.set_alpn_protocols(["h2"])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with trust.wrap_socket(raw, server_hostname=hostname) as client:
            assert client.selected_alpn_protocol() == "h2"
            protocol = H2Connection(config=H2Configuration(header_encoding="ascii"))
            protocol.initiate_connection()
            client.sendall(protocol.data_to_send())

            def get(path):
                stream = protocol.get_next_available_stream_id()
                protocol.send_headers(stream, [
                    (":method", "GET"), (":scheme", "https"), (":authority", f"{hostname}:{port}"), (":path", path),
                ], end_stream=True)
                client.sendall(protocol.data_to_send())
                headers, body = None, bytearray()
                ended = False
                while not ended:
                    data = client.recv(65536)
                    assert data, "H2 connection closed before the response completed"
                    for event in protocol.receive_data(data):
                        assert not isinstance(event, (ConnectionTerminated, StreamReset)), event
                        if isinstance(event, ResponseReceived):
                            headers = event.headers
                        if isinstance(event, DataReceived):
                            body.extend(event.data)
                            protocol.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                        if isinstance(event, StreamEnded):
                            ended = True
                    client.sendall(protocol.data_to_send())
                assert headers is not None
                return headers, bytes(body)

            yield get


def check_h2_alt_svc(get, port=None):
    headers, body = get(ALT_SVC_ROUTE)
    assert (dict(headers)[":status"], body) == ("200", b"ok")
    alternatives = [value for name, value in headers if name == "alt-svc"]
    assert alternatives == ([] if port is None else [f'h3=":{port}"']), alternatives


def udp_available(port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        try:
            udp.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


async def check_h3_disconnect(port, cert, backend):
    from edge import verified_h3

    class Disconnected(Exception):
        pass

    backend.cancelled.clear()
    async with asyncio.timeout(10):
        async with verified_h3(port, cert, "default.test") as client:
            async def disconnect(data):
                assert data == b"first", data
                client.close()
                raise Disconnected

            try:
                await client.request(port, "/api/cancel", on_data=disconnect)
            except Disconnected:
                pass
            else:
                raise AssertionError("HTTP/3 client did not disconnect mid-response")
        assert await asyncio.to_thread(backend.cancelled.wait, 3), "QUIC disconnect did not cancel the upstream body"


async def check_h3_bounded_drain(port, cert, backend, reload_certificate, get):
    from edge import verified_h3

    class Drained(Exception):
        pass

    backend.cancelled.clear()
    async with asyncio.timeout(25):
        async with verified_h3(port, cert, "default.test") as client:
            async def while_stalled(data):
                assert data == b"first", data
                await asyncio.to_thread(reload_certificate)
                await asyncio.to_thread(check_h2_alt_svc, get)
                assert not backend.cancelled.is_set(), "old origin closed before the H2 check during drain"
                # Keep the QUIC client open until Japka closes the old origin.
                assert await asyncio.to_thread(backend.cancelled.wait, 12), "quiche drain left the old origin open"
                raise Drained

            try:
                await client.request(port, "/api/drain", on_data=while_stalled)
            except Drained:
                pass
            else:
                raise AssertionError("stalled HTTP/3 response unexpectedly completed")


async def h3_ip_policy_response(port, cert):
    from edge import verified_h3

    async with asyncio.timeout(15):
        async with verified_h3(port, cert, "default.test") as client:
            headers, body, _ = await client.request(port, IP_POLICY_ROUTE)
            return headers[b":status"], body


def check_h3_ip_denied(port, cert, backend, env, log):
    with log.open("w") as stderr:
        proc = subprocess.Popen([JAPKA], env=dict(env, DENY_IPS="127.0.0.1"), stderr=stderr)
        try:
            wait_for_h3_backend(proc, log, QUICHE_H3)
            status, _ = asyncio.run(h3_ip_policy_response(port, cert))
            assert status == b"403", status
        finally:
            stop(proc)
    assert backend.h3_policy_requests.empty(), "denied HTTP/3 request reached the origin"


def check_default_h3(root, backend, *, file_config=False, smoke=False):
    plain, secure = free_port(), free_port()
    source = "file" if file_config else "env"
    initial = certificate(root, f"{source}-initial", "default.test")
    upstream = f"127.0.0.1:{backend.server_port}"
    env = dict(os.environ, LISTEN=f"127.0.0.1:{plain}", TLS_LISTEN=f"127.0.0.1:{secure}",
               DOCUMENT_ROOT=str(root), COMPRESS="0", UPSTREAMS=upstream, ALLOW_IPS="127.0.0.1")
    for suffix in ("CONFIG", "ROUTES", "HTTPS_REDIRECT"):
        env.pop(f"JAPKA_{suffix}", None)
    env.pop("JPM_ACME_WEBROOT", None)
    env.pop("DENY_IPS", None)
    if file_config:
        path = root / "default-h3.json"
        config = {"tls": initial}
        publish(path, config)
        env["JAPKA_CONFIG"] = str(path)
        env.pop("TLS_CERT", None)
        env.pop("TLS_KEY", None)
    else:
        cert, key = root / "active.pem", root / "active.key"
        cert.write_bytes((root / initial["cert"]).read_bytes())
        key.write_bytes((root / initial["key"]).read_bytes())
        env.update(TLS_CERT=str(cert), TLS_KEY=str(key))
    if HAS_QUICHE and not file_config:
        check_h3_ip_denied(secure, root / initial["cert"], backend, env, root / "h3-denied.log")
    log = root / f"{source}-h3.log"
    with log.open("w") as stderr:
        proc = subprocess.Popen([JAPKA], env=env, stderr=stderr)
        try:
            wait_until(proc, log, f"{source} default H3 listening", lambda: listening(secure))
            if not HAS_QUICHE:
                with h2_connection(secure, root / initial["cert"], "default.test") as get:
                    check_h2_alt_svc(get)
                assert udp_available(secure)
                return
            wait_for_h3_backend(proc, log, QUICHE_H3)
            asyncio.run(check_h3(secure, "default.test", root / initial["cert"], backend.h3_release))
            asyncio.run(check_h3_disconnect(secure, root / initial["cert"], backend))
            if not file_config:
                status, body = asyncio.run(h3_ip_policy_response(secure, root / initial["cert"]))
                assert (status, body) == (b"200", f"healthy {IP_POLICY_ROUTE}".encode())
                assert backend.h3_policy_requests.get_nowait() == IP_POLICY_ROUTE
            if smoke:
                return
            rotated = certificate(root, f"{source}-rotated", "default.test")
            if file_config:
                asyncio.run(check_h3_routes_reload(proc, log, path, config, secure, root / initial["cert"], upstream))
                config["tls"] = dict(rotated)
            else:
                cert.write_bytes((root / rotated["cert"]).read_bytes())
                key.write_bytes((root / rotated["key"]).read_bytes())
            offset = log.stat().st_size

            def reload_certificate():
                if file_config:
                    publish(path, config)
                reload(proc, log, b"configuration reloaded")
                wait_for_h3_backend(proc, log, QUICHE_DRAIN, offset)

            if file_config:
                # Keep the old request in flight until the server starts draining.
                try:
                    asyncio.run(check_h3(
                        secure, "default.test", root / initial["cert"], backend.h3_release,
                        before_release=lambda: asyncio.to_thread(reload_certificate),
                    ))
                except TimeoutError as error:
                    raise AssertionError("old HTTP/3 response timed out during certificate rotation") from error
                wait_for_h3_backend(proc, log, QUICHE_H3, offset)
                asyncio.run(check_h3(secure, "default.test", root / rotated["cert"], route=True))
            else:
                with h2_connection(secure, root / initial["cert"], "default.test") as get:
                    check_h2_alt_svc(get, secure)
                    asyncio.run(check_h3_bounded_drain(
                        secure, root / initial["cert"], backend, reload_certificate, get,
                    ))
                    wait_for_h3_backend(proc, log, QUICHE_H3, offset)
                    asyncio.run(check_h3(secure, "default.test", root / rotated["cert"]))
                    check_h2_alt_svc(get, secure)
            if file_config:
                named = certificate(root, "file-added-name", "site.test")
                # Keep this exact connection open through every transition.
                with h2_connection(secure, root / rotated["cert"], "default.test") as get:
                    headers, body = get(RELOAD_ROUTE)
                    assert (dict(headers)[":status"], body) == ("200", f"healthy {RELOAD_ROUTE}".encode())
                    assert dict(headers)["x-upstream-host"] == f"default.test:{secure}", headers
                    check_h2_alt_svc(get, secure)
                    def use_named():
                        config["tls"]["hosts"] = [dict(named, host="site.test")]
                        publish(path, config)
                        reload(proc, log, b"configuration reloaded")
                        check_h2_alt_svc(get)
                        wait_until(proc, log, "named fallback released the QUIC socket",
                                   lambda: udp_available(secure))

                    use_named()
                    with h2_connection(secure, root / named["cert"], "site.test") as named_get:
                        check_h2_alt_svc(named_get)

                    del config["tls"]["hosts"]
                    publish(path, config)
                    offset = log.stat().st_size
                    reload(proc, log, b"configuration reloaded")
                    wait_for_h3_backend(proc, log, QUICHE_H3, offset)
                    check_h2_alt_svc(get, secure)
                    asyncio.run(check_h3(secure, "default.test", root / rotated["cert"], route=True))

                    use_named()
                    del config["tls"]["hosts"]
                    publish(path, config)
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as held:
                        held.bind(("127.0.0.1", secure))
                        offset = log.stat().st_size
                        reload(proc, log, b"configuration reloaded")
                        wait_for_h3_backend(proc, log, b"could not initialize quiche", offset)
                        check_h2_alt_svc(get)
                        with h2_connection(secure, root / rotated["cert"], "default.test") as new_get:
                            check_h2_alt_svc(new_get)

                    offset = log.stat().st_size
                    reload(proc, log, b"configuration reloaded")
                    wait_for_h3_backend(proc, log, QUICHE_H3, offset)
                    check_h2_alt_svc(get, secure)
                    asyncio.run(check_h3(secure, "default.test", root / rotated["cert"], route=True))
        finally:
            stop(proc)


def check_tls_static(port, trust):
    host = {"Host": "site.test"}
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with trust.wrap_socket(raw, server_hostname=host["Host"]) as client, client.makefile("rb") as reader:
            assert client.selected_alpn_protocol() == "http/1.1"
            client.sendall(request("HEAD", LARGE_PATH, host))
            head = read_head(reader)
            assert int(head[b"content-length"]) == len(LARGE)
            assert b"transfer-encoding" not in head
            # Reuse after idle, then pipeline no-body, ranged and complete responses.
            time.sleep(REUSE_PAUSE)
            client.sendall(
                request("HEAD", LARGE_PATH, {**host, "If-None-Match": head[b"etag"].decode()})
                + request("GET", LARGE_PATH, {**host, "If-None-Match": head[b"etag"].decode()})
                + request("GET", LARGE_PATH, dict(host, Range="bytes=123-456"))
                + request("GET", LARGE_PATH, host)
                + request("GET", "/api/after-file", dict(host, Connection="close"))
            )
            for _ in range(2):
                cached = read_head(reader, 304)
                assert cached[b"etag"] == head[b"etag"]
                assert b"content-length" not in cached and b"transfer-encoding" not in cached
            partial = read_head(reader, 206)
            assert partial[b"content-range"] == f"bytes 123-456/{len(LARGE)}".encode()
            read_exact_body(reader, partial, LARGE[123:457])
            complete = read_head(reader)
            for field in (b"content-type", b"accept-ranges", b"etag", b"last-modified"):
                assert complete[field] == head[field], field
            read_exact_body(reader, complete, LARGE)
            read_exact_body(reader, read_head(reader), b"healthy /api/after-file")
            assert reader.read(1) == b"", "expected TLS EOF after Connection: close"


def check_tls_static_fallback(root, env, secure, certificate):
    trust = ssl.create_default_context(cafile=str(certificate))
    # No ALPN forces the listener to default to HTTP/1.1.
    log = root / "fallback.log"
    for sendfile, compress in (("0", "0"), ("1", "1")):
        with log.open("w") as output:
            proc = subprocess.Popen([JAPKA], stderr=output, env=dict(
                env, JAPKA_SENDFILE=sendfile, COMPRESS=compress,
            ))
        try:
            wait_until(proc, log, "fallback TLS listening", lambda: listening(secure))
            with socket.create_connection(("127.0.0.1", secure), timeout=5) as raw:
                with trust.wrap_socket(raw, server_hostname="site.test") as client:
                    assert client.selected_alpn_protocol() is None
                    for encoding in ("identity", "gzip") if compress == "1" else ("identity",):
                        client.sendall(request("GET", LARGE_PATH, {
                            "Host": "site.test", "Accept-Encoding": encoding,
                        }))
                        with HTTPResponse(client) as response:
                            response.begin()
                            assert (response.version, response.status) == (11, 200)
                            data = response.read()
                            if encoding == "gzip":
                                assert response.getheader("Content-Encoding") == "gzip"
                                data = gzip.decompress(data)
                            else:
                                assert response.getheader("Content-Encoding") is None
                                assert int(response.getheader("Content-Length")) == len(LARGE)
                            assert data == LARGE, (sendfile, compress, encoding, len(data))
        finally:
            stop(proc)


def check_tls_http1_reuse(port, trust, root, backend):
    name = "site.test"
    asset = root / "reuse.txt"
    contents = b"static response over reused TLS"
    asset.write_bytes(contents)
    path = f"/{asset.name}"
    get = request("GET", path, {"Host": name})

    def connect(stack):
        raw = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=3))
        client = stack.enter_context(trust.wrap_socket(raw, server_hostname=name))
        assert client.selected_alpn_protocol() == "http/1.1"
        reader = stack.enter_context(client.makefile("rb"))
        client.sendall(get)
        read_exact_body(reader, read_head(reader), contents)
        # Exercise reuse after the connection has been idle briefly.
        time.sleep(REUSE_PAUSE)
        return client, reader

    with ExitStack() as stack:
        client, reader = connect(stack)
        client.sendall(request("HEAD", path, {"Host": name}))
        assert int(read_head(reader)[b"content-length"]) == len(contents)
        time.sleep(REUSE_PAUSE)
        client.sendall(get)
        read_exact_body(reader, read_head(reader), contents)
        reader.close()
        # unwrap sends close_notify and waits for the server's close_notify.
        client.unwrap().close()

    with ExitStack() as stack:
        client, reader = connect(stack)
        # Give Japka the incomplete head in its own TLS record.
        client.sendall(get[:-1])
        time.sleep(0.1)
        client.sendall(get[-1:])
        read_exact_body(reader, read_head(reader), contents)

    with ExitStack() as stack:
        client, reader = connect(stack)
        upload = b"upload sent in multiple TLS records"
        client.sendall(request("POST", "/upload/echo", {
            "Host": name, "Content-Length": str(len(upload)),
        }) + upload[:7])
        time.sleep(0.1)
        client.sendall(upload[7:] + get)
        read_exact_body(reader, read_head(reader), upload)
        read_exact_body(reader, read_head(reader), contents)

    with ExitStack() as stack:
        client, reader = connect(stack)
        client.sendall(request("GET", "/api/split", {"Host": name}))
        try:
            assert int(read_head(reader)[b"content-length"]) == 10
            assert reader.read(5) == b"first"
            client.sendall(get)
        finally:
            backend.release.set()
        assert reader.read(5) == b"-last"
        read_exact_body(reader, read_head(reader), contents)

    for method, cancel_path, body, pipeline in (
        ("GET", "/api/cancel", b"", False),
        ("POST", "/upload/cancel", b"completed upload", False),
        ("GET", "/api/cancel", b"", True),
    ):
        backend.cancelled.clear()
        with ExitStack() as stack:
            client, reader = connect(stack)
            headers = {"Host": name}
            if body:
                headers["Content-Length"] = str(len(body))
            client.sendall(request(method, cancel_path, headers) + body)
            assert int(read_head(reader)[b"content-length"]) == 10
            assert reader.read(5) == b"first"
            if pipeline:
                client.sendall(get)
                time.sleep(0.05)
        assert backend.cancelled.wait(3), (method, pipeline, "TLS disconnect did not cancel upstream body")

    with ExitStack() as stack:
        client, reader = connect(stack)
        client.sendall(request("GET", path, {"Host": name, "X-Large": "x" * (70 * 1024)}))
        read_head(reader, 431)

    def head_deadline():
        with ExitStack() as stack:
            client, reader = connect(stack)
            time.sleep(8)  # Time spent idle before the first byte is separate.
            start = time.monotonic()
            client.sendall(get[:-2])
            time.sleep(8)
            client.sendall(get[-2:-1])
            client.settimeout(20 - (time.monotonic() - start))
            read_head(reader, 408)
            elapsed = time.monotonic() - start
            assert 13 <= elapsed <= 20, f"TLS header timeout after {elapsed:.2f}s"

    def keep_alive_deadline():
        with ExitStack() as stack:
            client, reader = connect(stack)
            client.settimeout(20)
            start = time.monotonic()
            assert reader.read(1) == b"", "idle TLS connection returned a response"
            elapsed = time.monotonic() - start
            assert 13 <= elapsed <= 20, f"TLS keep-alive timeout after {elapsed:.2f}s"

    def body_deadline():
        with ExitStack() as stack:
            progressing, reader = connect(stack)
            stalled, stalled_reader = connect(stack)
            upload = b"body progress renews its own socket read deadline"
            head = request("POST", "/upload/echo", {"Host": name, "Content-Length": str(len(upload))})
            for client in (progressing, stalled):
                client.sendall(head + upload[:7])
            # The upload outlasts both the head deadline and one body-read interval.
            time.sleep(16)
            progressing.sendall(upload[7:14])
            time.sleep(16)
            progressing.sendall(upload[14:] + get)
            read_exact_body(reader, read_head(reader), upload)
            read_exact_body(reader, read_head(reader), contents)
            # The stalled request did not deliver a complete response or keep the socket open.
            status = stalled_reader.readline()
            if status:
                assert status.startswith((b"HTTP/1.1 408 ", b"HTTP/1.1 502 ")), status
                stalled_reader.read()

    with ThreadPoolExecutor(max_workers=2) as tasks:
        head_check = tasks.submit(head_deadline)
        idle_check = tasks.submit(keep_alive_deadline)
        body_deadline()
        head_check.result()
        idle_check.result()


def check_tls_truncated_upload(port, trust, backend, header, value, partial):
    name = "site.test"
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with trust.wrap_socket(raw, server_hostname=name) as client:
            assert client.selected_alpn_protocol() == "http/1.1"
            client.sendall(request("POST", "/upload/truncated", {"Host": name, header: value}) + partial)
            closed = backend.truncated_uploads.get(timeout=5)
            assert not closed.is_set(), f"upstream closed before truncation of {header} upload"
            # Send close_notify without waiting for the server's alert or closing TCP.
            client.setblocking(False)
            try:
                client.unwrap()
            except ssl.SSLWantReadError:
                pass
            assert closed.wait(3), f"upstream still open after TLS close_notify truncated {header} upload"


def check(root, backend, refused):
    plain, secure = free_port(), free_port()
    default = certificate(root, "default", "default.test")
    named = certificate(root, "site", "site.test")
    rotated = certificate(root, "rotated", "site.test")
    trust = ssl.create_default_context()
    trust.set_alpn_protocols(["http/1.1"])
    for entry in (default, named, rotated):
        trust.load_verify_locations(str(root / entry["cert"]))
    peers = [f"127.0.0.1:{refused}", f"127.0.0.1:{backend.server_port}"]
    config = {"tls": dict(default, hosts=[dict(named, host="SITE.test")]),
              "routes": [{"prefix": p, "upstreams": peers, "failover": True}
                         for p in ("/api/", "/post/", "/body/")]
                        + [{"prefix": "/upload/", "upstreams": [peers[1]]}]}
    path, log = root / "config.json", root / "log"
    publish(path, config)
    env = dict(os.environ, LISTEN=f"127.0.0.1:{plain}", TLS_LISTEN=f"127.0.0.1:{secure}",
               JAPKA_CONFIG=str(path), JAPKA_HTTPS_REDIRECT=f"site.test:{secure}", DOCUMENT_ROOT=str(root),
               JAPKA_SENDFILE="1", COMPRESS="0")

    def tls_request(host, method="GET", target="/", body=None):
        conn = HTTPConnection("127.0.0.1", secure, timeout=3)
        try:
            conn.connect()
            conn.sock = trust.wrap_socket(conn.sock, server_hostname=host)
            cert = conn.sock.getpeercert(binary_form=True)
            conn.request(method, target, body=body, headers={"Host": host})
            response = conn.getresponse()
            assert response.getheader("Alt-Svc") is None
            return cert, response.status, response.read()
        finally:
            conn.close()

    with log.open("w") as stderr:
        proc = subprocess.Popen([JAPKA], env=env, stderr=stderr)
        try:
            wait_until(proc, log, "TLS listening", lambda: listening(secure))
            conn = HTTPConnection("127.0.0.1", plain, timeout=3)
            try:
                conn.request("POST", "/api/a%20b?q=x", body=b"data", headers={"Host": "untrusted.test"})
                response = conn.getresponse()
                assert response.status == 308
                assert response.getheader("Location") == f"https://site.test:{secure}/api/a%20b?q=x"
            finally:
                conn.close()
            first, status, data = tls_request("site.test", target="/api/orders?q=2")
            assert (status, data) == (200, b"healthy /api/orders?q=2")
            assert tls_request("default.test")[0] != first
            assert tls_request("site.test", "POST", "/post/write", b"data")[1] == 502
            assert tls_request("site.test", "GET", "/body/read", b"data")[1] == 502
            assert tls_request("site.test", target=ALT_SVC_ROUTE)[1:] == (200, b"ok")
            assert udp_available(secure)
            config["tls"]["hosts"] = [dict(rotated, host="site.test")]
            publish(path, config)
            reload(proc, log, b"configuration reloaded")
            second = tls_request("site.test")[0]
            assert second != first
            config["tls"]["hosts"][0]["key"] = default["key"]
            publish(path, config)
            reload(proc, log, b"reload rejected")
            assert tls_request("site.test")[0] == second
            check_tls_static(secure, trust)
            check_tls_truncated_upload(secure, trust, backend, "Content-Length", "100", b"x")
            check_tls_truncated_upload(secure, trust, backend, "Transfer-Encoding", "chunked", b"1\r\nx\r\n")
            check_tls_http1_reuse(secure, trust, root, backend)
        finally:
            stop(proc)
    config["tls"]["hosts"][0]["key"] = rotated["key"]
    publish(path, config)
    check_tls_static_fallback(root, env, secure, root / rotated["cert"])


def check_managed_hosts(root, backend):
    plain, secure = free_port(), free_port()
    default = certificate(root, "managed-default", "default.test")
    wildcard = certificate(root, "managed-wildcard", "*.apps.test")
    exact = certificate(root, "managed-exact", "exact.apps.test")
    rotated = certificate(root, "managed-rotated", "*.apps.test")
    trust = ssl.create_default_context()
    trust.minimum_version = ssl.TLSVersion.TLSv1_3
    trust.set_alpn_protocols(["http/1.1"])
    for entry in (default, wildcard, exact, rotated):
        trust.load_verify_locations(str(root / entry["cert"]))
    no_sni = ssl.create_default_context(cafile=str(root / default["cert"]))
    # With no reference hostname, check the trusted default certificate by DER.
    no_sni.check_hostname = False
    no_sni.minimum_version = ssl.TLSVersion.TLSv1_3
    no_sni.set_alpn_protocols(["http/1.1"])

    def der(entry):
        return ssl.PEM_cert_to_DER_cert((root / entry["cert"]).read_text())

    token_dir = root / "tokens"
    token_dir.mkdir()
    (token_dir / "test-token").write_text("challenge response")
    path, log = root / "managed.json", root / "managed.log"
    upstream = f"127.0.0.1:{backend.server_port}"
    config = {
        "tls": dict(default, hosts=[
            dict(wildcard, host="*.apps.test"),
            dict(exact, host="exact.apps.test"),
        ]),
        "routes": [
            {"host": "*.apps.test", "prefix": "/", "upstreams": [upstream]},
            {"host": "plain.apps.test", "prefix": "/", "upstreams": [upstream]},
        ],
        "jpm_hosts": [
            {"host": "*.apps.test", "tls": True, "force_https": True, "hsts": True},
            {"host": "plain.apps.test"},
            {"host": "redirect.test", "action": {
                "type": "redirect", "status": 308, "target": "https://target.test", "preserve_path": True,
            }},
            {"host": "missing.test", "action": {"type": "not_found"}},
        ],
    }
    publish(path, config)
    env = dict(os.environ, LISTEN=f"127.0.0.1:{plain}", TLS_LISTEN=f"127.0.0.1:{secure}",
               JAPKA_CONFIG=str(path), JPM_ACME_WEBROOT=str(token_dir), DOCUMENT_ROOT=str(root))
    env.pop("JAPKA_HTTPS_REDIRECT", None)
    candidate = root / "candidate.json"
    config["jpm_hosts"][0]["hsts"] = False
    publish(candidate, config)
    config["jpm_hosts"][0]["hsts"] = True
    plan = json.loads(subprocess.check_output(
        [JAPKA, "config", "plan", str(path), str(candidate), "--json"], env=env))
    changed = plan["jpm_hosts"]["changes"][0]
    assert changed["before"]["hsts"] and not changed["after"]["hsts"]

    def plain_request(host, target="/", method="GET"):
        conn = HTTPConnection("127.0.0.1", plain, timeout=5)
        try:
            conn.request(method, target, headers={"Host": host})
            res = conn.getresponse()
            return res.status, res.headers, res.read()
        finally:
            conn.close()

    def secure_request(host, sni, target="/shop", session=None):
        context = no_sni if sni is None else trust
        with socket.create_connection(("127.0.0.1", secure), timeout=5) as raw:
            with context.wrap_socket(raw, server_hostname=sni, session=session) as client:
                assert client.selected_alpn_protocol() == "http/1.1"
                client.sendall(request("GET", target, {"Host": host}))
                with HTTPResponse(client) as response:
                    response.begin()
                    body = response.read()
                    return (response.status, response.headers, body, client.getpeercert(binary_form=True),
                            client.session, client.session_reused)

    with log.open("w") as stderr:
        proc = subprocess.Popen([JAPKA], env=env, stderr=stderr)
        try:
            wait_until(proc, log, "managed TLS listening", lambda: listening(secure))
            name = "shop.apps.test"
            status, headers, _ = plain_request(name, "/shop?q=1")
            assert status == 301 and headers["Location"] == f"https://{name}/shop?q=1"
            assert plain_request(name + ".", "/shop?q=1")[1]["Location"] == f"https://{name}/shop?q=1"
            assert secure_request(name + ".", name)[0] == 200
            assert plain_request("plain.apps.test")[0] == 200
            assert secure_request("plain.apps.test", name)[0] == 421
            assert plain_request(name, "/.well-known/acme-challenge/test-token")[2] == b"challenge response"
            assert plain_request(name, "/.well-known/acme-challenge/absent")[0] == 404
            challenge = "/.well-known/acme-challenge/"
            status, headers, body = plain_request(name, challenge + "test-token", "HEAD")
            assert status == 200 and int(headers["Content-Length"]) == len(b"challenge response") and not body
            largest = b"x" * 8192
            (token_dir / "large-token").write_bytes(largest)
            assert plain_request(name, challenge + "large-token")[2] == largest
            (token_dir / "large-token").write_bytes(largest + b"x")
            assert plain_request(name, challenge + "large-token")[0] == 404
            pinned = token_dir.rename(root / "original-tokens")
            token_dir.mkdir()
            (token_dir / "test-token").write_text("replacement")
            (pinned / "test-token").write_text("renewed")
            assert plain_request(name, challenge + "test-token")[2] == b"renewed"
            assert plain_request("missing.test")[0] == 404
            status, headers, _ = plain_request("redirect.test", "/shop?q=1")
            assert status == 308 and headers["Location"] == "https://target.test/shop?q=1"
            status, headers, body, first, ticket, reused = secure_request(name, name)
            assert status == 200 and body == b"healthy /shop" and headers["Strict-Transport-Security"]
            assert headers["Alt-Svc"] is None and udp_available(secure)
            assert first == der(wildcard)
            assert not reused and ticket.has_ticket, "initial TLS 1.3 exchange did not yield a ticket"
            status, _, body, cert, next_ticket, reused = secure_request(name, name, session=ticket)
            assert reused, "second TLS 1.3 connection did not resume"
            assert (status, body, cert) == (200, b"healthy /shop", first)
            assert next_ticket.has_ticket and next_ticket.id != ticket.id

            cases = [
                (name, "SHOP.apps.test", 200, wildcard),
                ("exact.apps.test", "exact.apps.test", 200, exact),
                (name, "exact.apps.test", 421, exact),
                (name, "default.test", 421, default),
                (name, None, 421, default),
            ]
            barrier = Barrier(len(cases))

            def check_connection(case):
                host, sni, expected_status, expected_cert = case
                barrier.wait(timeout=5)
                status, _, body, cert, _, _ = secure_request(host, sni)
                assert (status, cert) == (expected_status, der(expected_cert)), (host, sni, status)
                if expected_status == 200:
                    assert body == b"healthy /shop"

            with ThreadPoolExecutor(len(cases)) as pool:
                list(pool.map(check_connection, cases))

            config["tls"]["hosts"][0] = dict(rotated, host="*.apps.test")
            publish(path, config)
            reload(proc, log, b"configuration reloaded")
            status, _, body, cert, _, reused = secure_request(name, name, session=next_ticket)
            assert not reused, "ticket from the previous TLS generation resumed after certificate rotation"
            assert (status, body, cert) == (200, b"healthy /shop", der(rotated))
        finally:
            stop(proc)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--http3", action="store_true", help="check quiche, named TCP fallback and live H2/H3 transitions")
    mode.add_argument("--http3-smoke", action="store_true", help="check default HTTP/3 without Unix reload signals")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), EdgeOrigin) as backend:
        root = Path(tmp)
        (root / LARGE_PATH.lstrip("/")).write_bytes(LARGE)
        backend.label = "healthy"
        backend.release, backend.cancelled = Event(), Event()
        backend.truncated_uploads = Queue()
        backend.h3_release = Event()
        backend.h3_policy_requests = Queue()
        Thread(target=backend.serve_forever, daemon=True).start()
        try:
            if args.http3_smoke:
                check_default_h3(root, backend, smoke=True)
            else:
                with socket.socket() as refused:
                    # Reserve a non-listening port returning ECONNREFUSED on macOS.
                    refused.connect(backend.server_address)
                    check(root, backend, refused.getsockname()[1])
                check_managed_hosts(root, backend)
            if args.http3:
                check_default_h3(root, backend)
                check_default_h3(root, backend, file_config=True)
        finally:
            backend.shutdown()
    if not args.http3_smoke:
        print("HTTPS redirects, SNI selection and rotation, rollback, and connect-error failover passed.")
        print("HTTPS HTTP/1.1 reuse, static framing and fallback, uploads, streaming, cancellation and timeouts passed.")
        print("Managed hosts, concurrent SNI selection, TLS 1.3 resumption, ACME tokens and live rotation passed.")
    if (args.http3 or args.http3_smoke) and HAS_QUICHE:
        print("HTTP/3 static delivery, IP policy, proxy streaming, trailers and disconnect cancellation passed.")
    if args.http3 and HAS_QUICHE:
        print("HTTP/3 graceful and bounded rotation, named fallback, UDP contention and reused-H2 Alt-Svc passed.")
    if (args.http3 or args.http3_smoke) and not HAS_QUICHE:
        print("HTTP/2 fallback suppressed Alt-Svc and left UDP unbound.")
