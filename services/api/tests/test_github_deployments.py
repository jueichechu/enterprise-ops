import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx2

from enterpriseops_api.integrations.github_deployments import (
    API_VERSION,
    MAX_RESPONSE_BYTES,
    GitHubRateLimited,
    GitHubReadError,
    GitHubSource,
    read_deployments,
)
from enterpriseops_api.integrations.incident_deployments import INCIDENT_READ, IncidentDeploymentRead, IncidentDeploymentReader
from enterpriseops_api.workflows.workflow_intake import RunScope


SOURCE = GitHubSource("fixture-owner/demo", "enterpriseops-synthetic")
TOKEN = "fixture-token"
DEPLOYMENT = {
    "id": 42,
    "sha": "a" * 40,
    "environment": SOURCE.environment,
    "created_at": "2026-11-23T18:00:00Z",
    "updated_at": "2026-11-23T18:01:00Z",
    "description": "Untrusted fixture text",
    "url": "https://example.invalid/",
}


class GitHubDeploymentTest(unittest.TestCase):
    def client(self, handler):
        return self.enterContext(httpx2.Client(transport=httpx2.MockTransport(handler), follow_redirects=True))

    def test_incident_reader_enforces_scope_and_records_rate_limit(self):
        scope = RunScope("northstar", "demo", uuid4())
        incident = "INC-1042"
        reader = IncidentDeploymentReader({(scope.tenant_id, scope.environment, incident): SOURCE}, TOKEN)
        task = IncidentDeploymentRead(schema_version=1, kind=INCIDENT_READ, incident_id=incident,
                                      repository=SOURCE.repository, github_environment=SOURCE.environment, page=1)
        client = httpx2.Client(transport=httpx2.MockTransport(lambda _: httpx2.Response(429, headers={"Retry-After": "45"})))
        with patch("enterpriseops_api.integrations.incident_deployments.Client", return_value=client) as open_client:
            for wrong_scope, wrong_task in (
                (RunScope("contoso", scope.environment, scope.run_id), task),
                (scope, task.model_copy(update={"repository": "other-owner/other"})),
            ):
                self.assertEqual(reader.read(wrong_scope, wrong_task), {"outcome": "source_unavailable", "source": "github"})
            open_client.assert_not_called()
            self.assertEqual(reader.read(scope, task), {"outcome": "rate_limited", "source": "github",
                                                        "retry_after_seconds": 45, "reset_at_epoch": None})

    def test_read_and_next_page_keep_endpoint_and_scope(self):
        requests = []

        def respond(request):
            requests.append(request)
            page = request.url.params["page"]
            headers = {"Link": '<https://example.invalid/redirect>; rel="next"'} if page == "1" else {}
            record = DEPLOYMENT | {"id": 42 if page == "1" else 43}
            return httpx2.Response(200, json=[record], headers=headers)

        client = self.client(respond)
        first = read_deployments(client, SOURCE, TOKEN, per_page=1)
        self.assertEqual(first.next_page, 2)
        second = read_deployments(client, SOURCE, TOKEN, page=first.next_page, per_page=1)
        self.assertEqual([first.records[0].id, second.records[0].id], [42, 43])
        self.assertIsNone(second.next_page)
        self.assertEqual(first.repository, SOURCE.repository)
        self.assertEqual(first.records[0].sha, "a" * 40)
        self.assertNotIn("description", first.records[0].model_dump())
        self.assertNotIn("url", first.records[0].model_dump())
        for number, request in enumerate(requests, start=1):
            self.assertEqual(request.method, "GET")
            self.assertEqual(
                str(request.url.copy_with(query=None)), "https://api.github.com/repos/fixture-owner/demo/deployments"
            )
            self.assertEqual(
                dict(request.url.params), {"environment": SOURCE.environment, "page": str(number), "per_page": "1"}
            )
            self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
            self.assertEqual(request.headers["x-github-api-version"], API_VERSION)

    def test_successful_empty_page_is_distinct_from_an_access_error(self):
        empty = self.client(lambda request: httpx2.Response(200, json=[]))
        self.assertEqual(read_deployments(empty, SOURCE, TOKEN).records, [])
        for status in (401, 403, 404, 503):
            with self.subTest(status=status):
                client = self.client(lambda request: httpx2.Response(status, json={"message": TOKEN}))
                with self.assertRaisesRegex(GitHubReadError, f"HTTP {status}") as raised:
                    read_deployments(client, SOURCE, TOKEN)
                self.assertNotIn(TOKEN, str(raised.exception))

    def test_redirect_does_not_send_the_token_to_another_endpoint(self):
        visited = []

        def respond(request):
            visited.append(request.url.host)
            return httpx2.Response(302, headers={"Location": "https://example.invalid/"})

        with self.assertRaisesRegex(GitHubReadError, "HTTP 302"):
            read_deployments(self.client(respond), SOURCE, TOKEN)
        self.assertEqual(visited, ["api.github.com"])

    def test_rate_limit_exposes_wait_information_without_retrying(self):
        examples = [
            (429, {"Retry-After": "45"}, {}, "Retry after 45 seconds"),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1795459800"}, {},
             "Retry after Unix time 1795459800"),
            (403, {}, {"message": "You have exceeded a secondary rate limit"}, "Wait at least 60 seconds"),
        ]
        for status, headers, payload, advice in examples:
            with self.subTest(status=status, headers=headers):
                requests = []

                def respond(request):
                    requests.append(request)
                    return httpx2.Response(status, json=payload, headers=headers)

                with self.assertRaisesRegex(GitHubRateLimited, advice):
                    read_deployments(self.client(respond), SOURCE, TOKEN)
                self.assertEqual(len(requests), 1)

    def test_rejects_invalid_or_out_of_scope_pages(self):
        for payload in (
            {"unexpected": []},
            [DEPLOYMENT | {"sha": "main"}],
            [DEPLOYMENT | {"created_at": "2026-11-23T18:00:00"}],
            [DEPLOYMENT | {"environment": "production"}],
            [DEPLOYMENT, DEPLOYMENT],
        ):
            with self.subTest(payload=payload):
                client = self.client(lambda request: httpx2.Response(200, json=payload))
                with self.assertRaises(GitHubReadError):
                    read_deployments(client, SOURCE, TOKEN, per_page=1)

    def test_rejects_oversized_response(self):
        client = self.client(lambda request: httpx2.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1)))
        with self.assertRaisesRegex(GitHubReadError, "exceeded the size limit"):
            read_deployments(client, SOURCE, TOKEN)

    def test_maps_transport_error_without_exposing_upstream_details(self):
        def unavailable(request):
            raise httpx2.ReadTimeout(TOKEN)

        with self.assertRaisesRegex(GitHubReadError, "Could not complete") as raised:
            read_deployments(self.client(unavailable), SOURCE, TOKEN)
        self.assertNotIn(TOKEN, str(raised.exception))

    def test_invalid_configuration_never_contacts_github(self):
        for repo in ("https://github.com/own/repo", "owner/..", "owner/repo/extra", "owner/%2e"):
            with self.subTest(repo=repo), self.assertRaises(ValueError):
                GitHubSource(repo, SOURCE.environment)
        with self.assertRaises(ValueError):
            GitHubSource(SOURCE.repository, " ")

        client = self.client(lambda request: self.fail("Invalid input reached the transport"))
        for token in ("", "broken\r\nheader", "invalidé"):
            with self.subTest(token=token), self.assertRaises(ValueError):
                read_deployments(client, SOURCE, token)
        for page, per_page in ((0, 1), (1, 0), (1, 101)):
            with self.subTest(page=page, per_page=per_page), self.assertRaises(ValueError):
                read_deployments(client, SOURCE, TOKEN, page=page, per_page=per_page)
