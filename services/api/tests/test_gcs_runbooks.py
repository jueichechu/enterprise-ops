from base64 import b64encode
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import sys
import unittest
from unittest.mock import patch

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
import google_crc32c
from requests import ConnectionError, Response, Session

from enterpriseops_api.integrations.gcs_runbooks import (
    MAX_METADATA_BYTES, MAX_RUNBOOK_BYTES, READ_SCOPE, RunbookChanged, RunbookMissing,
    RunbookReadError, RunbookSource, main, read_runbook,
)


SOURCE = RunbookSource("fixture-runbooks", "northstar/runbooks/Checkout #1 100%.md")
URL = "https://storage.googleapis.com/storage/v1/b/fixture-runbooks/o/northstar%2Frunbooks%2FCheckout%20%231%20100%25.md"
CONTENT = "# Checkout\nInvestigate the affected tenant’s release.\n".encode()


def metadata(content=CONTENT):
    return {
        "bucket": SOURCE.bucket, "name": SOURCE.object_name, "generation": "1760000000000001",
        "metageneration": "2", "size": str(len(content)), "updated": "2026-12-05T00:00:00Z",
        "contentType": "text/markdown; charset=utf-8",
        "crc32c": b64encode(google_crc32c.value(content).to_bytes(4, "big")).decode(),
    }


def response(content=b"", *, status=200, headers=None):
    reply = Response()
    reply.status_code = status
    reply.headers.update(headers or {})
    reply._content = json.dumps(content).encode() if isinstance(content, dict) else content
    reply._content_consumed = True
    return reply


class GCSRunbookTest(unittest.TestCase):
    def setUp(self):
        self.session = self.enterContext(Session())
        self.get = self.enterContext(patch.object(self.session, "get"))

    def test_reads_the_exact_current_object_and_preserves_provenance(self):
        version = metadata()
        self.get.side_effect = [response(version | {"mediaLink": "https://untrusted.invalid/"}), response(CONTENT)]
        evidence = read_runbook(self.session, SOURCE)
        self.assertEqual(evidence.text, CONTENT.decode())
        self.assertEqual(evidence.sha256, sha256(CONTENT).hexdigest())
        self.assertEqual((evidence.version.bucket, evidence.version.name), (SOURCE.bucket, SOURCE.object_name))
        self.assertEqual(evidence.version.updated.isoformat(), "2026-12-05T00:00:00+00:00")
        self.assertEqual(evidence.version.generation, version["generation"])
        self.assertEqual(evidence.version.metageneration, "2")
        first, second = self.get.call_args_list
        self.assertIn("generation", first.kwargs["params"]["fields"])
        self.assertEqual(second.kwargs["params"], {
            "alt": "media", "ifGenerationMatch": version["generation"], "ifMetagenerationMatch": "2",
        })
        for request in (first, second):
            self.assertEqual(request.args, (URL,))
            self.assertFalse(request.kwargs["allow_redirects"])
            self.assertTrue(request.kwargs["stream"])
            self.assertEqual(request.kwargs["headers"], {"Accept-Encoding": "identity"})
        self.get.side_effect = [response(metadata(b"123456789") | {"crc32c": "4waSgw=="}), response(b"123456789")]
        self.assertEqual(read_runbook(self.session, SOURCE).text, "123456789")

    def test_rejects_path_like_bucket_and_invalid_object_names(self):
        for bucket, name in (("https://other.invalid", "report.md"), ("bucket", ".."), ("bucket", "a\nb")):
            with self.subTest(bucket=bucket, name=name), self.assertRaises(ValueError):
                RunbookSource(bucket, name)
        self.get.assert_not_called()

    def test_rejects_invalid_or_unscoped_metadata_before_download(self):
        for version in (
            metadata() | {"bucket": "unconfigured-bucket"},
            metadata() | {"name": "different.md"},
            metadata() | {"generation": 1760000000000001},
            metadata() | {"metageneration": "-1"},
            metadata() | {"updated": "2026-12-05T00:00:00"},
            metadata() | {"size": str(MAX_RUNBOOK_BYTES + 1)},
            metadata() | {"contentType": "application/pdf"},
            metadata() | {"contentEncoding": "gzip"},
            {key: value for key, value in metadata().items() if key != "crc32c"},
        ):
            with self.subTest(version=version):
                self.get.reset_mock()
                self.get.side_effect = [response(version)]
                with self.assertRaises(RunbookReadError):
                    read_runbook(self.session, SOURCE)
                self.get.assert_called_once()

    def test_distinguishes_missing_replaced_and_inaccessible_objects_without_retrying(self):
        for status, error in ((404, RunbookMissing), (412, RunbookChanged), (403, RunbookReadError), (429, RunbookReadError)):
            with self.subTest(status=status):
                self.get.reset_mock()
                self.get.side_effect = [response(metadata()), response(status=status)]
                with self.assertRaises(error) as caught:
                    read_runbook(self.session, SOURCE)
                self.assertIs(type(caught.exception), error)
                self.assertEqual(self.get.call_count, 2)
        self.get.reset_mock()
        self.get.side_effect = [response(status=404)]
        with self.assertRaises(RunbookMissing):
            read_runbook(self.session, SOURCE)
        self.get.assert_called_once()

    def test_rejects_redirects_without_changing_the_source(self):
        self.get.side_effect = [response(status=302, headers={"Location": "https://untrusted.invalid/"})]
        with self.assertRaisesRegex(RunbookReadError, "HTTP 302"):
            read_runbook(self.session, SOURCE)
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.args, (URL,))
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    def test_prepared_authenticated_request_keeps_the_credential_on_the_gcs_host(self):
        def redirect(request, **_):
            reply = response(status=302, headers={"Location": "https://untrusted.invalid/"})
            reply.request = request
            reply.url = request.url
            return reply

        with AuthorizedSession(Credentials("fixture-access-token"), max_refresh_attempts=0) as client:
            client.trust_env = False
            adapter = client.get_adapter(URL)
            with patch.object(adapter, "send", side_effect=redirect) as send:
                with self.assertRaisesRegex(RunbookReadError, "HTTP 302"):
                    read_runbook(client, SOURCE)
        send.assert_called_once()
        prepared = send.call_args.args[0]
        self.assertEqual(prepared.method, "GET")
        self.assertEqual(prepared.url.partition("?")[0], URL)
        self.assertEqual(prepared.headers["Authorization"], "Bearer fixture-access-token")

    def test_limits_metadata_and_downloads_and_checks_checksum(self):
        for replies, diagnostic in (
            ([response(b"x" * (MAX_METADATA_BYTES + 1))], "size limit"),
            ([response(metadata()), response(CONTENT + b"x")], "size limit"),
            ([response(metadata()), response(CONTENT[:-1])], "size or checksum"),
            ([response(metadata()), response(b"x" * len(CONTENT))], "size or checksum"),
            ([response(metadata()), response(CONTENT, headers={"Content-Encoding": "gzip"})], "encoded"),
            ([response(metadata(b"\xff")), response(b"\xff")], "UTF-8"),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.get.side_effect = replies
                with self.assertRaisesRegex(RunbookReadError, diagnostic):
                    read_runbook(self.session, SOURCE)

    def test_transport_errors_do_not_echo_credentials(self):
        self.get.side_effect = ConnectionError("sensitive-authentication-detail")
        with self.assertRaisesRegex(RunbookReadError, "Could not complete") as caught:
            read_runbook(self.session, SOURCE)
        self.assertNotIn("sensitive-authentication-detail", str(caught.exception))

    def test_cli_uses_read_only_credentials_and_prints_provenance(self):
        self.get.side_effect = [response(metadata()), response(CONTENT)]
        output = StringIO()
        identity = object()
        with (
            patch.object(sys, "argv", ["gcs_runbooks", SOURCE.bucket, SOURCE.object_name]),
            patch("enterpriseops_api.integrations.gcs_runbooks.google.auth.default", return_value=(identity, None)) as auth,
            patch("enterpriseops_api.integrations.gcs_runbooks.AuthorizedSession", return_value=self.session) as session,
            redirect_stdout(output),
        ):
            main()
        auth.assert_called_once_with(scopes=[READ_SCOPE])
        session.assert_called_once_with(identity, max_refresh_attempts=0, refresh_timeout=5)
        printed = json.loads(output.getvalue())
        self.assertEqual(printed["sha256"], sha256(CONTENT).hexdigest())
        self.assertNotIn("text", printed)
