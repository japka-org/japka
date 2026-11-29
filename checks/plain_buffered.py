"""Exercise public HTTP/1 and h2c, including proxy cancellation with and without sendfile."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from gzip import decompress
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
from queue import Queue
import socket
from struct import pack
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep

from routing import JAPKA, launch
from security import clean_env
from sendfile import read_exact_body, read_head


FILE = b"buffered listener\n" * 32768
UPLOAD = b"abcde"


class Origin(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def stall(self):
        self.close_connection = True
        self.connection.settimeout(5)
        if self.path.endswith("pipeline"):
            release = Event()
            self.server.exchanges.put((self.path, release))
            if release.wait(5):
                self.connection.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nfirst"
                )
            return
        if self.path.endswith("body"):
            self.connection.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nfirst"
            )
        if self.path.endswith("upload"):
            if self.headers.get("Transfer-Encoding") == "chunked":
                assert int(self.rfile.readline(), 16) == 1
            assert self.rfile.read(1) == b"x"
        closed = Event()
        self.server.exchanges.put((self.path, closed))
        try:
            if self.connection.recv(1) == b"":
                closed.set()
        except ConnectionResetError:
            closed.set()
        except TimeoutError:
            pass

    do_GET = stall

    def do_POST(self):
        if self.path != "/api/timed-upload":
            return self.stall()
        self.connection.settimeout(45)
        size = int(self.headers["Content-Length"])
        data = self.rfile.read(size)
        if len(data) != size:
            self.close_connection = True
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def check_cancellation(port, origin, method, phase, *, reset=True, upgrade=False):
    path = f"/api/{method.lower()}-{phase}"
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n".encode()
        if upgrade:
            head += b"Connection: Upgrade\r\nUpgrade: h2c\r\n"
        if phase == "upload":
            client.sendall(head + b"Content-Length: 100\r\n\r\nx")
        elif phase == "chunked-upload":
            client.sendall(head + b"Transfer-Encoding: chunked\r\n\r\n1\r\nx\r\n")
        elif method == "POST":
            client.sendall(head + b"Content-Length: 0\r\n\r\n")
        else:
            client.sendall(head + b"\r\n")
        seen, closed = origin.exchanges.get(timeout=5)
        assert seen == path
        if phase == "body":
            with HTTPResponse(client) as response:
                response.begin()
                assert response.status == 200
                assert response.read(5) == b"first"
        if reset:
            linger_format = "HH" if os.name == "nt" else "ii"
            client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, pack(linger_format, 1, 0))
        else:
            client.shutdown(socket.SHUT_WR)
            assert closed.wait(3), f"upstream still open after incomplete upload at {path}"
    if reset:
        assert closed.wait(3), f"upstream still open after reset at {path}"


def check_half_close(port, origin, method, *, pipeline):
    path = f"/api/{method.lower()}-{'pipeline' if pipeline else 'isolated-pipeline'}"
    first = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n".encode()
    second = b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(first + second if pipeline else first)
        seen, release = origin.exchanges.get(timeout=5)
        assert seen == path
        try:
            client.shutdown(socket.SHUT_WR)
            # Let the watcher observe EOF while the first response is stalled.
            sleep(0.15)
        finally:
            release.set()
        with client.makefile("rb") as reader:
            read_exact_body(reader, read_head(reader), b"first")
            if pipeline:
                read_exact_body(reader, read_head(reader), b"ready")
            assert reader.read(1) == b""


def check_http1(port, compression):
    client = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        client.connect()
        original_socket = client.sock
        for method, path, headers, status, expected in (
            ("GET", "/large.txt", {"Accept-Encoding": "gzip"}, 200, FILE),
            ("HEAD", "/large.txt", {}, 200, b""),
            ("GET", "/", {"X-Large": "a" * (32 * 1024)}, 200, b"ready"),
        ):
            client.request(method, path, headers=headers)
            response = client.getresponse()
            assert response.status == status
            encoded = response.getheader("Content-Encoding")
            assert encoded == ("gzip" if compression and path == "/large.txt" and method == "GET" else None)
            body = response.read()
            assert (decompress(body) if encoded else body) == expected
            assert client.sock is original_socket
        client.request("HEAD", "/large.txt", headers={"If-None-Match": "*"})
        response = client.getresponse()
        assert response.status == 304
        assert response.getheader("content-length") is None
        assert response.read() == b""
        client.request("GET", "/", headers={f"X-Test-{i}": "v" for i in range(101)})
        response = client.getresponse()
        assert response.status in (400, 431), response.status
        response.read()
    finally:
        client.close()


def check_head_limit(port):
    client = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        client.request("GET", "/", headers={"X-Large": "a" * (70 * 1024)})
        response = client.getresponse()
        assert response.status == 431, response.status
        response.read()
    finally:
        client.close()


def check_upload_timeout(port, *, progressing):
    head = (b"POST /api/timed-upload HTTP/1.1\r\nHost: localhost\r\n"
            b"Content-Length: 5\r\nExpect: 100-continue\r\n\r\n")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client, client.makefile("rb") as reader:
        client.sendall(head)
        read_head(reader, status=100)
        started = monotonic()
        client.sendall(UPLOAD[:1])
        if not progressing:
            # Leave both halves open so the body timer, rather than EOF, ends the upload.
            client.settimeout(40)
            read_head(reader, status=502)
            elapsed = monotonic() - started
            assert 25 <= elapsed <= 40, f"stalled upload ended after {elapsed:.2f}s"
            client.settimeout(5)
            assert reader.read(), "missing error response body"
            return

        for offset in range(1, len(UPLOAD) - 1):
            sleep(8.5)
            client.sendall(UPLOAD[offset:offset + 1])
        sleep(8.5)
        assert monotonic() - started > 30
        # Pipeline a new request immediately after the final upload byte.
        client.sendall(UPLOAD[-1:] + b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        read_exact_body(reader, read_head(reader), UPLOAD)
        read_exact_body(reader, read_head(reader), b"ready")
        assert reader.read(1) == b""


def check_head_timeout_after_idle(port):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client, client.makefile("rb") as reader:
        client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
        read_exact_body(reader, read_head(reader), b"ready")
        sleep(8)
        started = monotonic()
        client.sendall(b"GET / HTTP/1.1\r\n")
        sleep(12)
        client.sendall(b"Host: localhost\r\n")
        client.settimeout(40 - (monotonic() - started))
        read_head(reader, status=408)
        elapsed = monotonic() - started
        assert 25 <= elapsed <= 40, f"partial head after idle ended after {elapsed:.2f}s"


def check_timeouts(env):
    with ExitStack() as stack, ThreadPoolExecutor(max_workers=6) as executor:
        results = []
        for sendfile in ("0", "1"):
            port = stack.enter_context(launch([JAPKA], dict(env, JAPKA_SENDFILE=sendfile, COMPRESS="0")))
            results.extend([
                (sendfile, "stalled upload", executor.submit(check_upload_timeout, port, progressing=False)),
                (sendfile, "progressing upload", executor.submit(check_upload_timeout, port, progressing=True)),
                (sendfile, "partial head after idle", executor.submit(check_head_timeout_after_idle, port)),
            ])
        for sendfile, case, result in results:
            try:
                result.result()
            except Exception as error:
                raise AssertionError(f"{case} failed with JAPKA_SENDFILE={sendfile}") from error


def h2_frame(kind, flags, stream, payload):
    return (len(payload).to_bytes(3, "big") + bytes((kind, flags))
            + stream.to_bytes(4, "big") + payload)


def check_h2c(port):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        # HPACK static-table entries for GET, http and /, then a literal :authority.
        headers = b"\x82\x86\x84\x01\x09localhost"
        client.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
                       + h2_frame(4, 0, 0, b"") + h2_frame(1, 5, 1, headers))
        body = bytearray()
        with client.makefile("rb") as reader:
            while True:
                head = reader.read(9)
                assert len(head) == 9, head
                size = int.from_bytes(head[:3], "big")
                kind, flags = head[3:5]
                stream = int.from_bytes(head[5:], "big")
                data = reader.read(size)
                if kind == 4 and not flags & 1:
                    client.sendall(h2_frame(4, 1, 0, b""))
                if kind == 0 and stream == 1:
                    body.extend(data)
                assert kind not in (3, 7), (kind, data)
                if stream == 1 and flags & 1:
                    break
        assert body == b"ready", body


def main():
    with TemporaryDirectory() as directory, ThreadingHTTPServer(("127.0.0.1", 0), Origin) as origin:
        root = Path(directory)
        (root / "large.txt").write_bytes(FILE)
        (root / "index.html").write_bytes(b"ready")
        origin.exchanges = Queue()
        worker = Thread(target=origin.serve_forever, daemon=True)
        worker.start()
        try:
            env = clean_env(DOCUMENT_ROOT=directory, UPSTREAMS=f"127.0.0.1:{origin.server_port}",
                            TOKIO_WORKER_THREADS="2")
            with launch([JAPKA], dict(env, JAPKA_SENDFILE="0")) as port:
                check_http1(port, False)
                check_head_limit(port)
                for method in ("POST", "GET"):
                    for phase in ("head", "body"):
                        check_cancellation(port, origin, method, phase)
                    for pipeline in (True, False):
                        check_half_close(port, origin, method, pipeline=pipeline)
                check_cancellation(port, origin, "POST", "upload")
                for phase in ("upload", "chunked-upload"):
                    check_cancellation(port, origin, "POST", phase, reset=False)
            with launch([JAPKA], dict(env, JAPKA_SENDFILE="1", COMPRESS="1", ALLOW_IPS="127.0.0.1")) as port:
                check_http1(port, True)
                check_h2c(port)
                check_cancellation(port, origin, "GET", "head")
            # Disabling compression allows the listener to use file regions.
            with launch([JAPKA], dict(env, JAPKA_SENDFILE="1", COMPRESS="0")) as port:
                check_head_limit(port)
                for method in ("GET", "POST"):
                    for phase in ("head", "body"):
                        check_cancellation(port, origin, method, phase)
                    check_half_close(port, origin, method, pipeline=True)
                check_cancellation(port, origin, "GET", "body", upgrade=True)
                check_cancellation(port, origin, "POST", "upload", reset=False)
            check_timeouts(env)
        finally:
            origin.shutdown()
            worker.join()
    print("Buffered files, gzip, peer policy, H1 limits, h2c and proxy disconnects with and without sendfile passed.")
    print("Plaintext upload idle deadlines, upload progress with pipelining, and post-idle head deadlines passed in both modes.")


if __name__ == "__main__":
    main()
