"""Read one page of deployment metadata from an explicitly configured GitHub source."""

import argparse
from dataclasses import dataclass
import json
import os
import re
from typing import Annotated

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, TypeAdapter, ValidationError


API_ROOT = "https://api.github.com"
API_VERSION = "2026-03-10"
MAX_RESPONSE_BYTES = 1024 * 1024


class GitHubReadError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class GitHubRateLimited(GitHubReadError):
    def __init__(self, headers: httpx2.Headers) -> None:
        self.retry_after_seconds = _unsigned_header(headers.get("retry-after"))
        self.reset_at_epoch = _unsigned_header(headers.get("x-ratelimit-reset"))
        if self.retry_after_seconds is not None:
            advice = f"Retry after {self.retry_after_seconds} seconds."
        elif headers.get("x-ratelimit-remaining") == "0" and self.reset_at_epoch is not None:
            advice = f"Retry after Unix time {self.reset_at_epoch}."
        else:
            advice = "Wait at least 60 seconds before retrying."
        super().__init__(f"GitHub rate limited the deployment read. {advice}")


@dataclass(frozen=True)
class GitHubSource:
    repository: str
    environment: str

    def __post_init__(self) -> None:
        owner, separator, name = self.repository.partition("/")
        if (
            not separator
            or not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?", owner)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", name)
            or name in {".", ".."}
        ):
            raise ValueError("Use a GitHub repository in owner/name form.")
        if not self.environment.strip() or len(self.environment) > 255:
            raise ValueError("Specify a GitHub deployment environment of at most 255 characters.")


class DeploymentRecord(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="ignore")

    id: PositiveInt
    sha: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
    environment: str
    created_at: AwareDatetime
    updated_at: AwareDatetime


class DeploymentPage(BaseModel):
    repository: str
    environment: str
    records: list[DeploymentRecord]
    next_page: int | None


DEPLOYMENTS = TypeAdapter(list[DeploymentRecord])


def _unsigned_header(value: str | None) -> int | None:
    if value and re.fullmatch(r"[0-9]{1,12}", value):
        return int(value)
    return None


def _read_body(response: httpx2.Response) -> bytearray:
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=16_384):
        body.extend(chunk)
        if len(body) > MAX_RESPONSE_BYTES:
            raise GitHubReadError("GitHub deployment response exceeded the size limit.")
    return body


def _rate_limited(response: httpx2.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if "retry-after" in response.headers or response.headers.get("x-ratelimit-remaining") == "0":
        return True
    try:
        error = json.loads(_read_body(response))
    except ValueError:
        return False
    message = error.get("message") if isinstance(error, dict) else None
    return isinstance(message, str) and "rate limit" in message.lower()


def read_deployments(
    client: httpx2.Client,
    source: GitHubSource,
    token: str,
    *,
    page: int = 1,
    per_page: int = 20,
) -> DeploymentPage:
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        raise ValueError("Set ENTERPRISEOPS_GITHUB_TOKEN to a scoped GitHub access token.")
    if page < 1 or not 1 <= per_page <= 100:
        raise ValueError("Page must be positive and per-page must be between 1 and 100.")
    try:
        with client.stream(
            "GET",
            f"{API_ROOT}/repos/{source.repository}/deployments",
            params={"environment": source.environment, "page": page, "per_page": per_page},
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "EnterpriseOps",
                "X-GitHub-Api-Version": API_VERSION,
            },
            follow_redirects=False,
            timeout=5.0,
        ) as response:
            if response.status_code != 200:
                if _rate_limited(response):
                    raise GitHubRateLimited(response.headers)
                raise GitHubReadError(
                    f"GitHub deployment read failed with HTTP {response.status_code}.",
                    retryable=response.status_code == 408 or response.status_code >= 500,
                )
            body = _read_body(response)
            # GitHub may return a repository-ID URL. Build the next request from our own source.
            next_page = page + 1 if "next" in response.links else None
    except httpx2.RequestError:
        raise GitHubReadError("Could not complete the GitHub deployment request.", retryable=True) from None

    try:
        records = DEPLOYMENTS.validate_json(body)
    except ValidationError:
        raise GitHubReadError("GitHub returned a malformed deployment page.") from None
    if len(records) > per_page or any(record.environment != source.environment for record in records):
        raise GitHubReadError("GitHub returned records outside the requested page or environment.")
    return DeploymentPage(
        repository=source.repository,
        environment=source.environment,
        records=records,
        next_page=next_page,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", help="GitHub repository in owner/name form")
    parser.add_argument("--environment", required=True, help="Exact GitHub deployment environment")
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--per-page", type=int, default=20)
    args = parser.parse_args()
    try:
        source = GitHubSource(args.repository, args.environment)
        with httpx2.Client(trust_env=False) as client:
            page = read_deployments(
                client, source, os.environ.get("ENTERPRISEOPS_GITHUB_TOKEN", ""),
                page=args.page, per_page=args.per_page,
            )
    except (ValueError, GitHubReadError) as error:
        parser.exit(1, f"{error}\n")
    print(page.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
