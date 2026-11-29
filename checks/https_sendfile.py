"""Verify native HTTPS/1.1 sendfile on a Linux kTLS host. Requires strace and openssl."""
import os
import re
import signal
import ssl
import subprocess
from http.client import HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory

from edge_routing import certificate
from reload import free_port, listening, wait_until
from routing import JAPKA
from sendfile import SLOW


def check(root, cert, version):
    port = free_port()
    env = dict(os.environ, LISTEN="127.0.0.1:0", TLS_LISTEN=f"127.0.0.1:{port}",
               TLS_CERT=str(root / cert["cert"]), TLS_KEY=str(root / cert["key"]),
               DOCUMENT_ROOT=str(root / "site"), JAPKA_SENDFILE="1", COMPRESS="0")
    trace = root / version.name
    log = root / "server.log"
    asset = root / "site" / "large.bin"
    trust = ssl.create_default_context(cafile=env["TLS_CERT"])
    trust.minimum_version = trust.maximum_version = version
    trust.set_alpn_protocols(["http/1.1"])
    with log.open("w") as stderr:
        proc = subprocess.Popen(["strace", "-ff", "-qq", "-yy", "-s", "0",
                                 "-e", "trace=setsockopt,sendfile", "-o", trace, JAPKA],
                                env=env, stderr=stderr, start_new_session=True)
        try:
            wait_until(proc, log, "TLS listener", lambda: listening(port))
            conn = HTTPSConnection("localhost", port, context=trust, timeout=10)
            try:
                conn.connect()
                assert conn.sock.selected_alpn_protocol() == "http/1.1"
                for _ in range(2):
                    conn.request("GET", "/large.bin")
                    response = conn.getresponse()
                    assert response.status == 200 and response.read() == SLOW
            finally:
                conn.close()
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)

    encrypted = set()
    transfers = {}
    for path in root.glob(trace.name + ".*"):
        for line in path.read_text().splitlines():
            # -yy identifies the actual socket even when two threads reuse the same fd number.
            call = re.match(r"(setsockopt|sendfile)\(\d+<(TCP:\[[^\]]+\])>,", line)
            if call is None:
                continue
            name, sock = call.groups()
            if name == "setsockopt" and ", SOL_TLS, TLS_TX," in line and line.endswith("= 0"):
                encrypted.add(sock)
            if name == "sendfile" and f"<{asset}>" in line:
                count = re.search(r" = (\d+)$", line)
                if count:
                    transfers[sock] = transfers.get(sock, 0) + int(count[1])
    sent = sum(transfers.get(sock, 0) for sock in encrypted)
    assert sent == 2 * len(SLOW), f"{version.name}: {sent} bytes sent through sendfile on kTLS sockets"
    print(f"{version.name}: {sent} sendfile bytes verified over HTTPS/1.1")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "site").mkdir()
        (root / "site" / "large.bin").write_bytes(SLOW)
        cert = certificate(root, "local", "localhost")
        for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
            check(root, cert, version)
