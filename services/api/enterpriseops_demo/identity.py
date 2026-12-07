"""Loopback OpenID Connect provider for the fictional reviewers in the demo."""

from base64 import urlsafe_b64encode
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from secrets import compare_digest, token_urlsafe
from threading import Lock, Thread
from time import monotonic, time
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
from jwt.algorithms import RSAAlgorithm

ISSUER = "https://enterpriseops-demo.invalid"
CLIENT_ID = "enterpriseops-local-demo"


@dataclass(frozen=True)
class AuthorizationCode:
    subject: str
    nonce: str
    challenge: str
    expires_at: float


@contextmanager
def provider(callback: str, reviewers: dict[str, str]):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    public_key.update(alg="RS256", use="sig", kid="local-demo")
    client_secret = token_urlsafe(32)
    codes: dict[str, AuthorizationCode] = {}
    lock = Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def send(self, status, payload, content_type="application/json"):
            body = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            request = urlsplit(self.path)
            if request.path == "/keys":
                self.send(200, {"keys": [public_key]})
                return
            if request.path != "/authorize":
                self.send(404, {"error": "not_found"})
                return
            params = parse_qs(request.query)
            expected = {"client_id": CLIENT_ID, "redirect_uri": callback, "scope": "openid",
                        "response_type": "code", "code_challenge_method": "S256"}
            if not all(params.get(name) == [value] for name, value in expected.items()):
                self.send(400, {"error": "invalid_request"})
                return
            state, nonce, challenge = (
                params.get(name, [""])[0] for name in ("state", "nonce", "code_challenge")
            )
            if not all(re.fullmatch(r"[A-Za-z0-9_-]{43}", value) for value in (state, nonce, challenge)):
                self.send(400, {"error": "invalid_request"})
                return
            links = []
            with lock:
                for code in tuple(codes):
                    if codes[code].expires_at <= monotonic():
                        del codes[code]
                if len(codes) >= 100:
                    self.send(429, {"error": "temporarily_unavailable"})
                    return
                for subject, label in reviewers.items():
                    code = token_urlsafe(32)
                    codes[code] = AuthorizationCode(subject, nonce, challenge, monotonic() + 120)
                    href = callback + "?" + urlencode({"code": code, "state": state})
                    links.append(f'<li><a href="{escape(href)}">Continue as {escape(label)}</a></li>')
            self.send(200, '<!doctype html><html lang="en"><meta charset="utf-8">'
                      '<meta name="viewport" content="width=device-width, initial-scale=1">'
                      '<title>EnterpriseOps demo sign-in</title><h1>Choose a fictional reviewer</h1>'
                      '<p>Each reviewer can access their own synthetic investigation.</p>'
                      '<ul>' + "".join(links) + '</ul></html>', "text/html; charset=utf-8")

        def do_POST(self):
            if self.path != "/token":
                self.send(404, {"error": "not_found"})
                return
            length = self.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdecimal() or len(length) > 4 or not 0 < int(length) <= 4096:
                self.send(400, {"error": "invalid_request"})
                return
            try:
                params = parse_qs(self.rfile.read(int(length)).decode(), max_num_fields=12)
            except ValueError:
                self.send(400, {"error": "invalid_request"})
                return
            expected = {"client_id": CLIENT_ID, "client_secret": client_secret, "redirect_uri": callback,
                        "grant_type": "authorization_code"}
            if not all(params.get(name) == [value] for name, value in expected.items()):
                self.send(400, {"error": "invalid_request"})
                return
            with lock:
                code = codes.pop(params.get("code", [""])[0], None)
            verifier = params.get("code_verifier", [""])[0]
            challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
            if code is None or code.expires_at <= monotonic() or not compare_digest(code.challenge, challenge):
                self.send(400, {"error": "invalid_grant"})
                return
            now = int(time())
            id_token = jwt.encode({
                "iss": ISSUER, "sub": code.subject, "aud": CLIENT_ID,
                "iat": now, "exp": now + 900, "nonce": code.nonce,
            }, private_key, algorithm="RS256", headers={"kid": "local-demo"})
            self.send(200, {"access_token": token_urlsafe(32), "token_type": "Bearer", "id_token": id_token})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", client_secret
        finally:
            server.shutdown()
            thread.join()
