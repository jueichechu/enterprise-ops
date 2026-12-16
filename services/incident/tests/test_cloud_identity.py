import asyncio
import base64
import json
import time
import unittest
from unittest.mock import patch

import httpx
from enterpriseops_shared import cloud_identity


class IdentityTest(unittest.TestCase):
    def test_separate_credentials_and_audience_cache(self):
        api, specialist = "https://api.run.app", "https://incident.run.app"
        requested = []
        cloud_identity._cache.clear()
        self.addCleanup(cloud_identity._cache.clear)

        def metadata(url, params, headers):
            self.assertEqual(url, cloud_identity._METADATA)
            self.assertEqual(headers, {"Metadata-Flavor": "Google"})
            audience = params["audience"]
            requested.append(audience)
            claims = json.dumps({"aud": audience, "exp": int(time.time()) + 600}).encode()
            token = "header." + base64.urlsafe_b64encode(claims).decode().rstrip("=") + ".sig"
            return httpx.Response(200, text=token, headers={"Metadata-Flavor": "Google"})

        def receiver(request):
            self.assertEqual(request.headers["Authorization"], "Bearer reviewer")
            self.assertTrue(request.headers["X-Serverless-Authorization"].startswith("Bearer header."))
            return httpx.Response(200)

        transport = httpx.MockTransport(receiver)
        headers = {"Authorization": "Bearer reviewer"}

        async def check_async():
            async with httpx.AsyncClient(transport=transport, auth=cloud_identity.ServiceIdentity(specialist)) as client:
                await client.post(specialist + "/a2a", headers=headers)

        with httpx.Client(transport=transport, auth=cloud_identity.ServiceIdentity(api)) as client:
            with patch.object(cloud_identity.httpx, "Client") as factory:
                get = factory.return_value.__enter__.return_value.get
                get.side_effect = metadata
                for _ in range(2):
                    client.get(api + "/delegation", headers=headers)
                asyncio.run(check_async())
                self.assertEqual(requested, [api, specialist])
                with self.assertRaises(ValueError):
                    client.get(specialist)
                cloud_identity._cache.clear()
                get.side_effect = lambda url, params, headers: metadata(url, {"audience": specialist}, headers)
                with self.assertRaisesRegex(ValueError, "identity is unavailable"):
                    client.get(api)
