"""Loopback and container origin for the packaged Japka HTTP checks."""

from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer
import sys


BODY_PREFIX = b"Japka release check: upstream "


class Backend(BaseHTTPRequestHandler):
    def do_GET(self):
        body = BODY_PREFIX + self.path.encode("ascii") + b"\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    with TCPServer(("0.0.0.0", int(sys.argv[1])), Backend) as server:
        print(f"Backend listening on {server.server_address[1]}", flush=True)
        server.serve_forever()
