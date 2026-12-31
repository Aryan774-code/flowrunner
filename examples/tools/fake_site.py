"""Stand-in for a tool that serves a demo site: three JSON pages on 127.0.0.1.

    python fake_site.py --port 0

Prints ``serving on http://127.0.0.1:PORT`` once it listens (port 0 lets the
system pick a free one) and serves until it is stopped.
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer

PAGES = {
    "/": {"links": ["/items/1", "/items/2", "/items/3"]},
    "/items/1": {"name": "anvil", "price": 120.5},
    "/items/2": {"name": "rope", "price": 9.25},
    "/items/3": {"name": "lantern", "price": 30.0},
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        page = PAGES.get(self.path)
        body = json.dumps(page if page is not None else {"error": "not found"}).encode("utf-8")
        self.send_response(200 if page is not None else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        print("request: " + format % args, file=sys.stderr, flush=True)


class Server(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer also looks up the name of this machine here. Nothing needs it, and on macOS it can take 30 s.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    server = Server(("127.0.0.1", args.port), Handler)  # this machine only
    print(f"serving on http://127.0.0.1:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
