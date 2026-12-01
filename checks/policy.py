"""Exercise HTTP policy behavior over real sockets. Run after cargo build --locked."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import gzip
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import tempfile
from threading import Event, Thread
import time

from routing import JAPKA, launch

POLICY = {"ALLOW_IPS", "DENY_IPS", "RATE_LIMIT", "COMPRESS", "CACHE_TTL", "CACHE_COALESCE"}
PLAIN = b"compressible body\n" * 256


class Backend(BaseHTTPRequestHandler):
    calls = Counter()

    def do_GET(self):
        self.calls[self.path] += 1
        attempt = self.calls[self.path]
        body = f"{attempt}:".encode() + PLAIN
        hold = getattr(self.server, "held_gets", {}).get((self.path, attempt))
        if self.command == "GET" and hold:
            started, release = hold
            started.set()
            assert release.wait(8), "timed out waiting to release GET"
        if self.path == "/api/oversized":
            body *= 30
        if self.path == "/api/slow-origin" and attempt == 1:
            time.sleep(1.1)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"stable"')
        self.send_header("Cache-Control", {
            "/api/private": "private, max-age=60",
            "/api/no-transform": "public, max-age=60, no-transform",
            "/api/expires": "public, max-age=1",
            "/api/no-cache": "public, max-age=60, no-cache",
            "/api/shared": "public, max-age=0, s-maxage=60",
        }.get(self.path, "public, max-age=60"))
        if self.path == "/api/cookie":
            self.send_header("Set-Cookie", "session=upstream")
        if self.path == "/api/vary":
            self.send_header("Vary", "Authorization")
        if self.path == "/api/connection-option":
            self.send_header("Connection", "Example-Option")
            self.send_header("Example-Option", "origin")
        if self.path == "/api/stale":
            self.send_header("Age", "61")
        if self.path == "/api/slow-origin":
            self.send_header("Age", "59")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_GET

    def do_POST(self):
        if self.path == "/api/read-only":
            self.send_error(403)
        else:
            self.do_GET()

    def log_message(self, *args):
        pass


def request(port, path="/", method="GET", headers=None, host="127.0.0.1"):
    connection = HTTPConnection(host, port, timeout=5)
    connection.request(method, path, headers=headers or {})
    response = connection.getresponse()
    result = response.status, dict((k.lower(), v) for k, v in response.getheaders()), response.read()
    connection.close()
    return result


def running(root, backend, **settings):
    env = {key: value for key, value in os.environ.items() if key not in POLICY}
    env.update(DOCUMENT_ROOT=str(root), UPSTREAMS=f"127.0.0.1:{backend.server_port}", **settings)
    return launch([JAPKA], env)


def cache_checks(root, backend):
    with running(root, backend, CACHE_TTL="10", COMPRESS="1") as port:
        path = "/api/public?first"
        status, headers, first = request(port, path)
        assert status == 200 and "age" not in headers
        status, headers, hit = request(port, path)
        assert status == 200 and 0 <= int(headers["age"]) < 10 and first == hit
        assert backend.RequestHandlerClass.calls[path] == 1
        assert request(port, "/api/public?second")[2] == first
        assert request(port, path, headers={"Host": "distinct.test"})[2] != first

        for header in ("Authorization", "Cookie", "If-Match", "Range", "Cache-Control",
                       "X-Forwarded-For", "X-Session"):
            assert request(port, path, headers={header: "test"})[2] != first
        status, _, independent = request(port, path, headers={
            "Connection": "Example-Option", "Example-Option": "client",
        })
        assert status == 200 and independent != first
        assert request(port, path)[2] == first
        assert request(port, path, method="HEAD")[0] == 200
        assert request(port, path, method="POST")[0] == 200
        assert request(port, path)[2] != first

        path = "/api/items"
        first = request(port, path)[2]
        assert request(port, path)[2] == first
        assert request(port, "/api/%69tems", method="POST")[0] == 200
        assert request(port, path)[2] != first
        assert backend.RequestHandlerClass.calls[path] == 2

        path = "/api/read-only"
        original = request(port, path)[2]
        assert request(port, path, method="POST")[0] == 403
        status, headers, cached = request(port, path)
        assert status == 200 and "age" in headers and cached == original
        assert backend.RequestHandlerClass.calls[path] == 1

        for name in ("private", "no-cache", "cookie", "vary", "stale", "oversized", "connection-option"):
            path = f"/api/{name}"
            assert request(port, path)[2] != request(port, path)[2], name

        path = "/api/slow-origin"
        status, _, first = request(port, path)
        assert status == 200
        status, _, second = request(port, path)
        assert status == 200 and first != second, "upstream delay exhausted the remaining max-age"
        assert backend.RequestHandlerClass.calls[path] == 2

        shared = request(port, "/api/shared")[2]
        assert request(port, "/api/shared")[2] == shared
        expiring = request(port, "/api/expires")[2]
        time.sleep(1.05)
        assert request(port, "/api/expires")[2] != expiring

        gzip_headers = {"Accept-Encoding": "gzip"}
        status, headers, compressed = request(port, "/", headers=gzip_headers)
        assert status == 200 and headers["content-encoding"] == "gzip"
        assert "accept-encoding" in headers["vary"].lower()
        assert gzip.decompress(compressed) == PLAIN
        assert headers["etag"].startswith("W/")
        assert request(port, "/", headers={"Accept-Encoding": "gzip;q=0"})[2] == PLAIN
        assert request(port, "/", headers={**gzip_headers, "Range": "bytes=0-7"})[2] == PLAIN[:8]
        assert "content-encoding" not in request(port, "/", method="HEAD", headers=gzip_headers)[1]
        assert "content-encoding" not in request(port, "/api/no-transform", headers=gzip_headers)[1]
        path = "/api/compressed"
        status, headers, compressed = request(port, path, headers=gzip_headers)
        assert status == 200 and gzip.decompress(compressed).endswith(PLAIN)
        status, headers, hit = request(port, path, headers=gzip_headers)
        assert status == 200 and 0 <= int(headers["age"]) < 10 and compressed == hit


def inflight_cache_checks(root, backend):
    for mode in ("0", "1"):
        with running(root, backend, CACHE_TTL="30", CACHE_COALESCE=mode) as port, ThreadPoolExecutor(2) as clients:
            for same_target in (False, True):
                path = f"/api/item?mode={mode}&same={int(same_target)}"
                first_started, release_first = Event(), Event()
                next_started, release_next = Event(), Event()
                backend.held_gets = {(path, 1): (first_started, release_first)}
                if same_target:
                    backend.held_gets[path, 2] = next_started, release_next
                first = clients.submit(request, port, path)
                try:
                    assert first_started.wait(3), "first GET did not reach the origin"
                    # Preserve the query while using an alternate spelling of the same path.
                    write = path.replace("/item?", "/./item?") if same_target else path + "&other"
                    assert request(port, write, method="POST")[0] == 200
                    if same_target:
                        replacement = clients.submit(request, port, path)
                        assert next_started.wait(3), "replacement GET did not reach the origin"
                    release_first.set()
                    old = first.result()[2]
                finally:
                    release_first.set()
                    release_next.set()
                expected = replacement.result()[2] if same_target else old
                assert not same_target or expected != old
                status, headers, cached = request(port, path)
                assert status == 200 and "age" in headers, (mode, path, headers)
                assert cached == expected
                assert backend.RequestHandlerClass.calls[path] == (2 if same_target else 1)
    backend.held_gets = {}


def pending_key_limit_checks(root, backend):
    for mode in ("0", "1"):
        with running(root, backend, CACHE_TTL="30", CACHE_COALESCE=mode) as port, ThreadPoolExecutor(16) as clients:
            release = Event()
            pending = []
            backend.held_gets = {}
            try:
                # Keep 16 keys pending before any response body needs a copy permit.
                for i in range(16):
                    path = f"/api/held/{mode}/{i}"
                    started = Event()
                    backend.held_gets[path, 1] = started, release
                    pending.append(clients.submit(request, port, path))
                    assert started.wait(3), path
                path = f"/api/overflow/{mode}"
                status, _, first = request(port, path)
                assert status == 200
                status, headers, second = request(port, path)
                assert status == 200
                assert "age" not in headers and first != second, (mode, headers)
                assert backend.RequestHandlerClass.calls[path] == 2
            finally:
                release.set()
            assert all(item.result()[0] == 200 for item in pending)
            status, _, fresh = request(port, path)
            assert status == 200
            status, headers, hit = request(port, path)
            assert status == 200 and "age" in headers and hit == fresh
            assert backend.RequestHandlerClass.calls[path] == 3
    backend.held_gets = {}


def access_checks(root, backend):
    # Exercise two peer identities using only the standard loopback addresses.
    with socket.socket(socket.AF_INET6) as listener:
        listener.bind(("::1", 0))
        v6_port = listener.getsockname()[1]
    second_listener = f"[::1]:{v6_port}"
    with running(root, backend, JAPKA_STATIC_LISTEN=second_listener,
                 ALLOW_IPS="127.0.0.0/8,::1", DENY_IPS="::1") as port:
        assert request(port)[0] == 200
        assert request(v6_port, host="::1", headers={"X-Forwarded-For": "127.0.0.1"})[0] == 403
        assert request(port, headers={"X-Forwarded-For": "::1"})[0] == 200
    with running(root, backend, ALLOW_IPS="::1/128,192.0.2.1") as port:
        assert request(port)[0] == 403
    with running(root, backend, JAPKA_STATIC_LISTEN=second_listener, RATE_LIMIT="2", CACHE_TTL="10") as port:
        assert request(port, "/api/limited")[0] == 200
        assert 0 <= int(request(port, "/api/limited")[1]["age"]) < 10
        status, headers, _ = request(port)
        assert status == 429 and headers["retry-after"] == "1"
        assert request(v6_port, host="::1")[0] == 200
        time.sleep(1.05)
        assert request(port)[0] == 200


def main():
    backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    thread = Thread(target=backend.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "index.html").write_bytes(PLAIN)
            cache_checks(root, backend)
            inflight_cache_checks(root, backend)
            pending_key_limit_checks(root, backend)
            access_checks(root, backend)
    finally:
        backend.shutdown()
        backend.server_close()
        thread.join()
    print("HTTP policy checks passed")


if __name__ == "__main__":
    main()
