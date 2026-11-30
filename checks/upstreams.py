"""Check pooled HTTP, health routing, TLS identity and coalesced cache misses."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
from threading import Barrier, Event, Lock, Thread
import time

from policy import request
from reload import free_port, listening, publish, reload, wait_until
from routing import JAPKA, launch, stop
from security import clean_env, raw_exchange, status_of


class Origin(BaseHTTPRequestHandler):
    def do_GET(self):
        srv = self.server
        with srv.lock:
            srv.hosts[self.path] = self.headers.get_all("Host", [])
            srv.calls[self.path] += 1
            n = srv.calls[self.path]
        if self.path.startswith("/api/burst"):
            time.sleep(.15)
        status = 503 if self.path == "/ready" and not srv.healthy else 200
        body = (f"{srv.label}:{n}" if self.path.startswith("/api/burst") else srv.label).encode()
        if self.path == "/api/via":
            body = ", ".join(self.headers.get_all("Via", [])).encode()
        if self.path == "/api/version":
            body = self.server.version
        if self.path == "/api/redirect":
            status = 302
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "https://app.example:8443/sign-in?from=api")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private" if "private" in self.path else "public, max-age=30")
        self.end_headers()
        if self.path == "/api/version" and body == b"old":
            self.server.started.set()
            assert self.server.release.wait(5)
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.server.calls[self.path] += 1
        body = self.headers["Max-Forwards"].encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.server.version = b"new"
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


class OriginServer(ThreadingHTTPServer):
    # Admit the full eight-client burst even before the accept loop runs.
    request_queue_size = 16


@contextmanager
def origin(label, port=0, tls=None):
    with OriginServer(("127.0.0.1", port), Origin) as srv:
        srv.label, srv.calls, srv.lock, srv.healthy = label, Counter(), Lock(), True
        srv.hosts = {}
        srv.started, srv.release, srv.version = Event(), Event(), b"old"
        if tls:
            srv.socket = tls.wrap_socket(srv.socket, server_side=True)
        thread = Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield srv
        finally:
            srv.shutdown()
            thread.join()


def eventually(check):
    until = time.monotonic() + 6
    while not check():
        if time.monotonic() > until:
            raise AssertionError("expected health transition did not occur")
        time.sleep(.05)


def start(root, peers, *, stderr=None, **settings):
    env = {k: v for k, v in os.environ.items() if k not in {"CACHE_TTL", "CACHE_COALESCE", "UPSTREAMS", "JAPKA_ROUTES"} and not k.startswith(("JAPKA_UPSTREAM_", "JAPKA_HEALTH_"))}
    return launch([JAPKA], dict(env, DOCUMENT_ROOT=str(root), UPSTREAMS=peers, **settings), stderr=stderr)


class KeepAliveOrigin(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/api/disconnect":
            self.server.disconnects.append(str(self.client_address[1]))
            self.close_connection = True
            return
        body = f"{self.client_address[1]} {self.headers['Host']} {self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        if self.path == "/api/retire":
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def pooled_get(port, path, authority):
    status, _, body = request(port, path)
    assert status == 200, (status, body)
    source, host, target = body.decode().split()
    assert (host, target) == (authority, path), (host, target)
    return source


def pooled_reload(root, peer):
    config = root / "pool.json"
    logfile = root / "pool.log"
    port = free_port()
    env = clean_env(DOCUMENT_ROOT=str(root), LISTEN=f"127.0.0.1:{port}",
                    JAPKA_CONFIG=str(config), UPSTREAMS=peer)
    publish(config, {})
    with logfile.open("wb") as output:
        proc = subprocess.Popen([JAPKA], env=env, stderr=output)
    try:
        wait_until(proc, logfile, "pooled listener ready", lambda: listening(port))
        original = pooled_get(port, "/api/before-reload", peer)
        assert pooled_get(port, "/api/warm", peer) == original

        publish(config, {"routes": [{"prefix": "/api/", "upstreams": []}]})
        reload(proc, logfile, b"Japka reload rejected:")
        assert pooled_get(port, "/api/after-rejected-reload", peer) == original

        publish(config, {"routes": [{"prefix": "/api/", "upstreams": [peer]}]})
        reload(proc, logfile, b"Japka configuration reloaded")
        current = pooled_get(port, "/api/after-reload", peer)
        assert current != original
        assert pooled_get(port, "/api/reuse-after-reload", peer) == current
    finally:
        stop(proc)
    print("A rejected reload kept the warm HTTP pool and an accepted reload created a reusable pool")


def pooled_http(root):
    with OriginServer(("127.0.0.1", 0), KeepAliveOrigin) as srv:
        srv.disconnects = []
        peer = f"127.0.0.1:{srv.server_port}"
        thread = Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            with start(root, peer) as port:
                # Each request opens a fresh downstream connection. The upstream stays reusable.
                first = pooled_get(port, "/api/item?x=1&x=2", peer)
                assert pooled_get(port, "/api/retire", peer) == first
                second = pooled_get(port, "/api/item?x=3", peer)
                assert second != first
                assert request(port, "/api/disconnect")[0] == 502
                assert srv.disconnects == [second], srv.disconnects
                recovered = pooled_get(port, "/api/after-error", peer)
                assert recovered != second
                assert pooled_get(port, "/api/reuse-after-error", peer) == recovered
                assert request(port, "/outside-route")[0] == 404
            print("Pooled keep-alive, origin-form query, retirement and recovery without replay passed")
            if os.name == "posix":
                pooled_reload(root, peer)
        finally:
            srv.shutdown()
            thread.join()


def preserve_host(root):
    with origin("app") as o, socket.socket() as refused:
        refused.connect(o.server_address)
        peer = f"127.0.0.1:{o.server_port}"
        peers = [f"127.0.0.1:{refused.getsockname()[1]}", peer]
        # Each route starts with the refused peer so its first GET exercises failover.
        routes = [
            {"prefix": "/api/", "upstreams": peers, "failover": True, "preserve_host": True},
            {"host": "app.example", "prefix": "/api/internal/", "upstreams": peers, "failover": True},
            {"prefix": "/api/options/", "upstreams": [peer]},
        ]
        public = "app.example:8443"
        with start(root, "", JAPKA_ROUTES=json.dumps(routes)) as port:
            path = "/api/redirect"
            status, headers, body = request(port, path, headers={"Host": public})
            assert (status, body) == (302, b"app"), (status, body)
            assert headers["location"] == "https://app.example:8443/sign-in?from=api", headers
            assert headers["cache-control"] == "public, max-age=30", headers
            assert o.hosts[path] == [public], o.hosts
            status, _, via = request(port, "/api/via", headers={"Via": "1.1 edge"})
            assert status == 200 and via.startswith(b"1.1 edge, 1.1 japka-"), via

            options = "/api/options/"
            assert request(port, options, method="OPTIONS", headers={"Max-Forwards": "2"})[2] == b"1"
            assert request(port, options, method="OPTIONS", headers={"Max-Forwards": "0"})[0] == 204
            assert request(port, options, method="TRACE", headers={"Max-Forwards": "0"})[0] == 501
            assert o.calls[options] == 1

            path = "/api/internal/item"
            status, _, body = request(port, path, headers={"Host": public})
            assert (status, body) == (200, b"app"), (status, body)
            assert o.hosts[path] == [peer], o.hosts

            response = raw_exchange(port, b"GET /api/hostless HTTP/1.0\r\n\r\n")
            assert status_of(response) == 200 and response.endswith(b"\r\n\r\napp"), response
            assert o.hosts["/api/hostless"] == [peer], o.hosts

            path = "/api/invalid"
            for target, host in ((f"http://other.example{path}", public), (path, "app.example:65536")):
                status, _, _ = request(port, target, headers={"Host": host})
                assert status == 400 and o.calls[path] == 0, (target, host, status, o.calls)
    print("Route-level Host preservation, failover, authority validation and redirect headers passed")


def health(root):
    for mode in ("round_robin", "least_connections"):
        with origin("a") as a, origin("b") as b:
            peers = f"127.0.0.1:{a.server_port},127.0.0.1:{b.server_port}"
            a.healthy = False
            with start(root, peers, JAPKA_HTTP_BALANCE=mode, JAPKA_HEALTH_PATH="/ready",
                       JAPKA_HEALTH_INTERVAL_SECS="1") as port:
                def bodies():
                    return [request(port, "/api/test")[2] for _ in range(4)]
                eventually(lambda: bodies() == [b"b"] * 4)
                b.healthy = False
                eventually(lambda: request(port, "/api/test")[0] == 503)
                a.healthy = True
                eventually(lambda: bodies() == [b"a"] * 4)
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        backend = reserved.getsockname()[1]
    with start(root, f"127.0.0.1:{backend}", JAPKA_HEALTH_INTERVAL_SECS="1") as port:
        eventually(lambda: request(port, "/api/test")[0] == 503)
        with origin("revived", backend):
            eventually(lambda: request(port, "/api/test")[2] == b"revived")
    print("TCP and HTTP health exclusion, all-down 503, and recovery passed", flush=True)


def certificates(root):
    def sslcmd(*args):
        subprocess.run(["openssl", *args], cwd=root, capture_output=True, check=True)
    sslcmd("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
           "/CN=Test CA", "-keyout", "ca.key", "-out", "ca.pem", "-addext", "basicConstraints=critical,CA:TRUE")
    for name, usage in [("server", "serverAuth"), ("client", "clientAuth")]:
        sslcmd("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + name, "-keyout",
               name + ".key", "-out", name + ".csr")
        ext = "extendedKeyUsage=" + usage + "\n"
        if name == "server":
            ext += "subjectAltName=DNS:localhost\n"
        (root / "ext").write_text(ext)
        sslcmd("x509", "-req", "-in", name + ".csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
               "-days", "1", "-extfile", "ext", "-out", name + ".pem")


def logged_request(root, peer, **settings):
    with tempfile.TemporaryFile(mode="w+") as stderr:
        with start(root, peer, stderr=stderr, JAPKA_ACCESS_LOG="1", **settings) as port:
            status, _, body = request(port, "/api/test?query=example", headers={"Host": "app.example"})
        stderr.seek(0)
        logs = [json.loads(line) for line in stderr if line.startswith('{"')]
    assert len(logs) == 1, logs
    entry = logs[0]
    assert entry["event"] == "access" and entry["status"] == status, entry
    assert entry["host"] == "app.example" and entry["path"] == "/api/test", entry
    assert entry["upstream"] == peer.removeprefix("https://"), entry
    return status, body, entry


def tls(root):
    certificates(root)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(root / "server.pem", root / "server.key")
    ctx.load_verify_locations(root / "ca.pem")
    ca = dict(JAPKA_UPSTREAM_CA=str(root / "ca.pem"))
    identity = dict(JAPKA_UPSTREAM_CERT=str(root / "client.pem"), JAPKA_UPSTREAM_KEY=str(root / "client.key"))
    missing = str(root / "nonexistent.pem")
    for settings, message in (
        (dict(JAPKA_UPSTREAM_CA=missing), "JAPKA_UPSTREAM_CA"),
        (identity, None),
        (dict(identity, JAPKA_UPSTREAM_CERT=missing), "JAPKA_UPSTREAM_CERT"),
        (dict(identity, JAPKA_UPSTREAM_KEY=missing), "JAPKA_UPSTREAM_KEY"),
        (dict(JAPKA_UPSTREAM_CERT=identity["JAPKA_UPSTREAM_CERT"], RILL_UPSTREAM_KEY=identity["JAPKA_UPSTREAM_KEY"]),
         "set JAPKA_UPSTREAM_CERT and JAPKA_UPSTREAM_KEY together"),
        (dict(JAPKA_UPSTREAM_KEY=identity["JAPKA_UPSTREAM_KEY"], RILL_UPSTREAM_CERT=identity["JAPKA_UPSTREAM_CERT"]),
         "set JAPKA_UPSTREAM_CERT and JAPKA_UPSTREAM_KEY together"),
        (dict(identity, JAPKA_UPSTREAM_KEY=str(root / "server.key")), "JAPKA_UPSTREAM_CERT/KEY"),
    ):
        # Check startup credential validation without an HTTPS route.
        env = clean_env(DOCUMENT_ROOT=str(root), **{**ca, **settings})
        result = subprocess.run([JAPKA, "config", "test"], env=env, capture_output=True, text=True, timeout=10)
        assert result.returncode == (0 if message is None else 1), (result.stdout, result.stderr)
        if message is not None:
            error = json.loads(result.stdout)["diagnostics"][0]
            assert message in error["message"], error
    with origin("encrypted", tls=ctx) as o:
        peer = f"https://localhost:{o.server_port}"
        status, body, entry = logged_request(root, peer, **ca)
        assert (status, body) == (200, b"encrypted") and "upstream_tls_error" not in entry, entry
        assert o.hosts["/api/test?query=example"] == [f"localhost:{o.server_port}"], o.hosts
        for target, settings, expected in (
            (peer.replace("localhost", "127.0.0.1"), ca,
             "certificate does not match the upstream hostname"),
            (peer, {}, "certificate issuer is not trusted"),
        ):
            status, body, entry = logged_request(root, target, **settings)
            assert entry["upstream_tls_error"] == expected, entry
            assert status == 502 and b"502 Bad Gateway" in body and expected.encode() not in body, body
        ctx.verify_mode = ssl.CERT_REQUIRED
        for version, expected in (
            (ssl.TLSVersion.TLSv1_2, "upstream sent a TLS alert"),
            (ssl.TLSVersion.TLSv1_3, "upstream requires a client certificate"),
        ):
            ctx.minimum_version = ctx.maximum_version = version
            status, body, entry = logged_request(root, peer, **ca)
            assert status == 502 and b"502 Bad Gateway" in body, (version, status, body)
            assert entry.get("upstream_tls_error") == expected and expected.encode() not in body, entry
        sni = []
        ctx.set_servername_callback(lambda sock, name, context: sni.append(name))
        routes = [{"prefix": "/api/", "upstreams": [peer], "preserve_host": True}]
        with start(root, "", **ca, **identity, JAPKA_ROUTES=json.dumps(routes),
                   JAPKA_HEALTH_PATH="/ready", JAPKA_HEALTH_INTERVAL_SECS="1") as port:
            eventually(lambda: o.calls["/ready"] > 0)
            assert o.hosts["/ready"] == [f"localhost:{o.server_port}"], o.hosts
            public = "app.example:8443"
            status, _, body = request(port, "/api/test", headers={"Host": public})
            assert (status, body) == (200, b"encrypted"), (status, body)
            assert o.hosts["/api/test"] == [public], o.hosts
            assert set(sni) == {"localhost"}, sni
    with socket.socket() as listener, socket.socket() as refused:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        # Keep the client's local port reserved without a listener, as in proxy_failure.py.
        refused.connect(listener.getsockname())
        status, _, entry = logged_request(root, f"https://127.0.0.1:{refused.getsockname()[1]}", **ca)
        assert status == 502 and "upstream_tls_error" not in entry, entry
    print("HTTPS, CA and hostname validation, upstream TLS diagnostics and required mTLS identity passed", flush=True)


def cache(root):
    with origin("cache") as o, start(root, f"127.0.0.1:{o.server_port}", CACHE_COALESCE="1", CACHE_TTL="30") as port:
        def burst(path):
            gate = Barrier(8)
            def one(i):
                gate.wait(timeout=4)
                status, _, body = request(port, path)
                assert status == 200
                return body
            with ThreadPoolExecutor(8) as clients:
                return set(clients.map(one, range(8)))
        assert burst("/api/burst") == {b"cache:1"}
        assert o.calls["/api/burst"] == 1
        assert len(burst("/api/burst-private")) == 8
        assert o.calls["/api/burst-private"] == 8
        # A successful write prevents an older GET for this target from refilling the cache.
        with ThreadPoolExecutor(1) as client:
            pending = client.submit(request, port, "/api/version")
            try:
                assert o.started.wait(3)
                assert request(port, "/api/version", method="POST")[0] == 204
            finally:
                o.release.set()
            assert pending.result()[2] == b"old"
        assert request(port, "/api/version")[2] == b"new"
        assert request(port, "/api/version")[2] == b"new"
        assert o.calls["/api/version"] == 2
    print("Eight simultaneous cacheable misses used one upstream GET; eight private responses stayed independent", flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        pooled_http(root)
        preserve_host(root)
        cache(root)
        health(root)
        keys = root / "certs"
        keys.mkdir()
        tls(keys)
