"""Attach an audience-bound Cloud Run ID token alongside the application credential."""
import asyncio
import base64
import json
import os
from threading import Lock
import time

import httpx


_METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
_cache = {}
_lock = Lock()


class ServiceIdentity(httpx.Auth):
    def __init__(self, origin):
        self.origin = httpx.URL(origin)
        if (self.origin.scheme != "https" or not self.origin.host or self.origin.userinfo or
                self.origin.raw_path != b"/" or self.origin.fragment):
            raise ValueError("Cloud Run authentication requires a canonical HTTPS service origin.")

        self.origin = self.origin.copy_with(path="/")

    def attach(self, request):
        if request.url.copy_with(path="/", query=None, fragment=None) != self.origin:
            raise ValueError("Service token destination differs from its audience.")
        audience = str(self.origin).rstrip("/")
        with _lock:
            cached = _cache.get(audience)
            if not cached or cached[1] <= time.time() + 60:
                try:
                    with httpx.Client(trust_env=False, follow_redirects=False, timeout=3) as client:
                        response = client.get(_METADATA, params={"audience": audience},
                                              headers={"Metadata-Flavor": "Google"})
                    if (response.status_code != 200 or response.headers.get("Metadata-Flavor") != "Google"
                            or len(response.content) > 8192):
                        raise ValueError
                    token = response.text.strip()
                    _, payload, signature = token.split(".")
                    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                    expiry = claims["exp"]
                    if (not signature or claims["aud"] != audience or type(expiry) is not int
                            or expiry <= time.time() + 60):
                        raise ValueError
                except (httpx.HTTPError, KeyError, ValueError, TypeError):
                    raise ValueError("Cloud Run service identity is unavailable.") from None
                cached = _cache[audience] = (token, expiry)
        request.headers["X-Serverless-Authorization"] = "Bearer " + cached[0]

    def sync_auth_flow(self, request):
        self.attach(request)
        yield request

    async def async_auth_flow(self, request):
        await asyncio.to_thread(self.attach, request)
        yield request


def runtime_auth(origin):
    mode = os.environ.get("ENTERPRISEOPS_RUNTIME_AUTH")
    if mode is None:
        return None
    if mode != "cloud-run":
        raise ValueError("Unsupported runtime authentication setting.")
    return ServiceIdentity(origin)
