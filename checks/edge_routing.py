"""Exercise HTTPS routing, SNI reload, failover, and HTTP/1.1 connection reuse."""
import argparse
import asyncio
import json
import os
import socket
import ssl
import subprocess
import time
from contextlib import ExitStack
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from proxy_streaming import Origin as StreamingOrigin
from reload import free_port, listening, publish, reload, stop, wait_until
from routing import Origin, JAPKA
from sendfile import read_exact_body, read_head, request

REUSE_PAUSE = 0.02


class EdgeOrigin(Origin):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/api/split":
            return StreamingOrigin.do_GET(self)
        if self.path != "/api/cancel":
            return super().do_GET()

        # Leave the body incomplete so an upstream close proves cancellation.
        self.connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nfirst")
        self.close_connection = True
        self.connection.settimeout(5)
        try:
            closed = self.connection.recv(1) == b""
        except ConnectionResetError:
            closed = True
        except TimeoutError:
            closed = False
        if closed:
            self.server.cancelled.set()

    def do_POST(self):
        assert self.path == "/upload/echo", self.path
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def certificate(root, label, dns):
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={dns}/O={label}", "-addext", f"subjectAltName=DNS:{dns}",
                    "-keyout", str(root / f"{label}.key"), "-out", str(root / f"{label}.pem")],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return {"cert": f"{label}.pem", "key": f"{label}.key"}


async def quic_handshake(port, cert):
    from aioquic.asyncio import connect
    from aioquic.quic.configuration import QuicConfiguration

    config = QuicConfiguration(is_client=True, alpn_protocols=["h3"], server_name="site.test")
    config.load_verify_locations(cafile=str(cert))
    async with connect("127.0.0.1", port, configuration=config):
        pass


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

    with ExitStack() as stack:
        client, reader = connect(stack)
        client.sendall(request("GET", "/api/cancel", {"Host": name}))
        assert int(read_head(reader)[b"content-length"]) == 10
        assert reader.read(5) == b"first"
    assert backend.cancelled.wait(3), "TLS disconnect did not cancel the pending upstream body"

    with ExitStack() as stack:
        client, _ = connect(stack)
        start = time.monotonic()
        # The 15-second header deadline starts after the previous response and must
        # keep running when only part of the next request arrives.
        time.sleep(8)
        client.sendall(get[:-1])
        client.settimeout(20 - (time.monotonic() - start))
        assert client.recv(1) == b"", "expected TLS connection to close on header timeout"
        elapsed = time.monotonic() - start
        assert 13 <= elapsed <= 20, f"TLS header timeout after {elapsed:.2f}s"


def check(root, backend, refused, http3):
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
               JAPKA_CONFIG=str(path), JAPKA_HTTPS_REDIRECT=f"site.test:{secure}", DOCUMENT_ROOT=str(root))

    def tls_request(host, method="GET", target="/", body=None):
        conn = HTTPConnection("127.0.0.1", secure, timeout=3)
        try:
            conn.connect()
            conn.sock = trust.wrap_socket(conn.sock, server_hostname=host)
            cert = conn.sock.getpeercert(binary_form=True)
            conn.request(method, target, body=body, headers={"Host": host})
            response = conn.getresponse()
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
            config["tls"]["hosts"] = [dict(rotated, host="site.test")]
            publish(path, config)
            reload(proc, log, b"configuration reloaded")
            if http3:
                asyncio.run(asyncio.wait_for(quic_handshake(secure, root / rotated["cert"]), 5))
            second = tls_request("site.test")[0]
            assert second != first
            config["tls"]["hosts"][0]["key"] = default["key"]
            publish(path, config)
            reload(proc, log, b"reload rejected")
            assert tls_request("site.test")[0] == second
            check_tls_http1_reuse(secure, trust, root, backend)
        finally:
            stop(proc)


def check_managed_hosts(root, backend):
    plain, secure = free_port(), free_port()
    default = certificate(root, "managed-default", "default.test")
    wildcard = certificate(root, "managed-wildcard", "*.apps.test")
    rotated = certificate(root, "managed-rotated", "*.apps.test")
    trust = ssl.create_default_context()
    for entry in (default, wildcard, rotated):
        trust.load_verify_locations(str(root / entry["cert"]))

    token_dir = root / "tokens"
    token_dir.mkdir()
    (token_dir / "test-token").write_text("challenge response")
    path, log = root / "managed.json", root / "managed.log"
    upstream = f"127.0.0.1:{backend.server_port}"
    config = {
        "tls": dict(default, hosts=[dict(wildcard, host="*.apps.test")]),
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

    def request(host, target="/", sni=None):
        conn = HTTPConnection("127.0.0.1", secure if sni else plain, timeout=3)
        try:
            fingerprint = None
            if sni:
                conn.connect()
                conn.sock = trust.wrap_socket(conn.sock, server_hostname=sni)
                fingerprint = conn.sock.getpeercert(binary_form=True)
            conn.request("GET", target, headers={"Host": host})
            res = conn.getresponse()
            return res.status, res.headers, res.read(), fingerprint
        finally:
            conn.close()

    with log.open("w") as stderr:
        proc = subprocess.Popen([JAPKA], env=env, stderr=stderr)
        try:
            wait_until(proc, log, "managed TLS listening", lambda: listening(secure))
            name = "shop.apps.test"
            status, headers, _, _ = request(name, "/shop?q=1")
            assert status == 301 and headers["Location"] == f"https://{name}/shop?q=1"
            assert request("plain.apps.test")[0] == 200
            assert request("plain.apps.test", sni=name)[0] == 421
            assert request(name, "/.well-known/acme-challenge/test-token")[2] == b"challenge response"
            assert request(name, "/.well-known/acme-challenge/absent")[0] == 404
            assert request("missing.test")[0] == 404
            status, headers, _, _ = request("redirect.test", "/shop?q=1")
            assert status == 308 and headers["Location"] == "https://target.test/shop?q=1"
            status, headers, body, first = request(name, "/shop", sni=name)
            assert status == 200 and body == b"healthy /shop" and headers["Strict-Transport-Security"]
            config["tls"]["hosts"] = [dict(rotated, host="*.apps.test")]
            publish(path, config)
            reload(proc, log, b"configuration reloaded")
            assert request(name, sni=name)[3] != first
        finally:
            stop(proc)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http3", action="store_true", help="verify named QUIC certificate after reload using aioquic")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, socket.socket() as refused, ThreadingHTTPServer(("127.0.0.1", 0), EdgeOrigin) as backend:
        # Reserve a non-listening port that also returns ECONNREFUSED on macOS.
        refused.connect(backend.server_address)
        backend.label = "healthy"
        backend.release, backend.cancelled = Event(), Event()
        Thread(target=backend.serve_forever, daemon=True).start()
        try:
            check(Path(tmp), backend, refused.getsockname()[1], args.http3)
            check_managed_hosts(Path(tmp), backend)
        finally:
            backend.shutdown()
    print("HTTPS redirects, SNI selection and rotation, rollback, and connect-error failover passed.")
    print("HTTPS HTTP/1.1 reuse, uploads, streamed responses, cancellation, close_notify, and header timeout passed.")
    print("Managed host settings, wildcard SNI, ACME tokens, and live rotation passed.")
