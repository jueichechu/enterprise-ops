"""Serve an IAM-authenticated Cloud Run dashboard on its registered loopback origin."""
import argparse
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import subprocess


class DashboardProxy(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def forward(self):
        origin = f"localhost:{self.server.server_port}"
        if self.headers.get("Host") != origin or not self.path.startswith("/") or self.path.startswith("//"):
            self.send_error(400)
            return
        if self.command == "POST" and self.headers.get("Origin") != f"http://{origin}":
            self.send_error(403)
            return
        size = self.headers.get("Content-Length", "0")
        if not size.isdecimal() or int(size) > 1048576 or self.headers.get("Transfer-Encoding"):
            self.send_error(413)
            return
        # Only the local proxy supplies forwarding identity. gcloud adds the service ID token.
        headers = {k: v for k, v in self.headers.items() if k.lower() in {
            "accept", "accept-language", "content-type", "cookie", "origin", "next-action",
            "next-router-state-tree", "next-router-prefetch", "next-url", "rsc", "user-agent",
        }}
        headers.update({"X-Forwarded-Host": origin, "Accept-Encoding": "identity"})
        upstream = HTTPConnection("127.0.0.1", self.server.upstream_port, timeout=30)
        try:
            upstream.request(self.command, self.path, self.rfile.read(int(size)) or None, headers)
            reply = upstream.getresponse()
            body = reply.read()
            self.send_response(reply.status)
            for name, value in reply.getheaders():
                if name.lower() not in {"content-length","connection","transfer-encoding","server","date"}:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (OSError, HTTPException):
            self.send_error(502)
        finally:
            upstream.close()

    do_GET = do_HEAD = do_POST = forward


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("project","region","service"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--gcloud", default="gcloud")
    parser.add_argument("--port", type=int, default=3001)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), DashboardProxy) as server:
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            server.upstream_port = port.getsockname()[1]
        with subprocess.Popen([args.gcloud, "run", "services", "proxy", args.service, "--project="+args.project,
                               "--region="+args.region, "--port="+str(server.upstream_port), "--quiet"]) as proxy:
            server.timeout = 1
            try:
                while proxy.poll() is None:
                    server.handle_request()
            finally:
                if proxy.poll() is None:
                    proxy.terminate()
            if proxy.returncode:
                raise SystemExit(proxy.returncode)


if __name__ == "__main__":
    main()
