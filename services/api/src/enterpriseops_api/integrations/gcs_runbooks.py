"""Read a version-checked UTF-8 runbook from a configured Cloud Storage object."""

import argparse
from base64 import b64encode
from dataclasses import dataclass
from hashlib import sha256
import re
from typing import Annotated
from urllib.parse import quote

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
import google_crc32c
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from requests import RequestException, Response, Session


STORAGE_API = "https://storage.googleapis.com/storage/v1"
READ_SCOPE = "https://www.googleapis.com/auth/devstorage.read_only"
MAX_METADATA_BYTES = 16 * 1024
MAX_RUNBOOK_BYTES = 256 * 1024
TEXT_TYPES = {"text/plain", "text/markdown"}


class RunbookReadError(RuntimeError):
    """Cloud Storage did not return a usable runbook."""


class RunbookMissing(RunbookReadError):
    """The currently accessible object no longer exists."""


class RunbookChanged(RunbookReadError):
    """The object or its metadata changed before the body could be read."""


@dataclass(frozen=True)
class RunbookSource:
    """Exact bucket and object selected by trusted connector configuration."""

    bucket: str
    object_name: str

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", self.bucket)
            or any(not component or len(component) > 63 for component in self.bucket.split("."))
        ):
            raise ValueError("Configure a valid Cloud Storage bucket name.")
        if (
            not 1 <= len(self.object_name.encode()) <= 1024
            or self.object_name in {".", ".."}
            or any(ord(character) < 32 or ord(character) == 127 for character in self.object_name)
        ):
            raise ValueError("Configure an exact Cloud Storage object name.")


class RunbookVersion(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    bucket: str
    name: str
    generation: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}$")]
    metageneration: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}$")]
    size: Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,19})$")]
    updated: AwareDatetime
    content_type: str = Field(validation_alias="contentType")
    content_encoding: str | None = Field(default=None, validation_alias="contentEncoding")
    crc32c: Annotated[str, Field(pattern=r"^[A-Za-z0-9+/]{6}==$")]


class RunbookEvidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: RunbookVersion
    sha256: str
    text: str


def _read_response(response: Response, limit: int) -> bytes:
    if response.status_code == 404:
        raise RunbookMissing("The configured Cloud Storage runbook is missing.")
    if response.status_code == 412:
        raise RunbookChanged("The Cloud Storage runbook changed during the read.")
    if response.status_code != 200:
        raise RunbookReadError(f"Cloud Storage runbook read failed with HTTP {response.status_code}.")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise RunbookReadError("Cloud Storage returned an encoded response.")
    body = bytearray()
    for chunk in response.iter_content(chunk_size=16_384):
        if len(body) + len(chunk) > limit:
            raise RunbookReadError("Cloud Storage runbook response exceeded its size limit.")
        body.extend(chunk)
    return bytes(body)


def read_runbook(client: Session, source: RunbookSource) -> RunbookEvidence:
    """Return the current authorized object with its version and verified content digest."""
    url = f"{STORAGE_API}/b/{source.bucket}/o/{quote(source.object_name, safe='')}"
    options = {
        "headers": {"Accept-Encoding": "identity"}, "allow_redirects": False, "timeout": (3, 5), "stream": True,
    }
    try:
        with client.get(
            url, params={"fields": "bucket,name,generation,metageneration,size,updated,contentType,contentEncoding,crc32c"},
            **options,
        ) as response:
            metadata = _read_response(response, MAX_METADATA_BYTES)
        try:
            version = RunbookVersion.model_validate_json(metadata)
        except ValidationError:
            raise RunbookReadError("Cloud Storage returned invalid metadata for the configured runbook.") from None
        if (version.bucket, version.name) != (source.bucket, source.object_name):
            raise RunbookReadError("Cloud Storage returned metadata outside the configured source.")
        media_type = version.content_type.partition(";")[0].strip().lower()
        if media_type not in TEXT_TYPES or version.content_encoding not in (None, "identity"):
            raise RunbookReadError("The configured runbook must be uncompressed text or Markdown.")
        size = int(version.size)
        if size > MAX_RUNBOOK_BYTES:
            raise RunbookReadError("The configured runbook exceeded its size limit.")

        # Match the live version. A historical generation could remain readable after replacement.
        with client.get(
            url, params={"alt": "media", "ifGenerationMatch": version.generation,
                         "ifMetagenerationMatch": version.metageneration}, **options,
        ) as response:
            content = _read_response(response, size)
    except (RequestException, GoogleAuthError):
        raise RunbookReadError("Could not complete the authenticated Cloud Storage runbook request.") from None

    checksum = b64encode(google_crc32c.value(content).to_bytes(4, "big")).decode("ascii")
    if len(content) != size or checksum != version.crc32c:
        raise RunbookReadError("Runbook size or checksum disagreed with Cloud Storage metadata.")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise RunbookReadError("The configured runbook must be valid UTF-8.") from None
    return RunbookEvidence(version=version, sha256=sha256(content).hexdigest(), text=text)


def read_configured_runbook(source: RunbookSource) -> RunbookEvidence:
    credentials, _ = google.auth.default(scopes=[READ_SCOPE])
    with AuthorizedSession(credentials, max_refresh_attempts=0, refresh_timeout=5) as client:
        client.trust_env = False
        return read_runbook(client, source)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bucket")
    parser.add_argument("object_name", help="Exact object name within the configured bucket")
    parser.add_argument("--proposal-reference", action="store_true", help="Print the verified version reference for a rollback proposal")
    args = parser.parse_args()
    try:
        source = RunbookSource(args.bucket, args.object_name)
        evidence = read_configured_runbook(source)
    except GoogleAuthError:
        parser.exit(1, "Cloud Storage application credentials are unavailable.\n")
    except (RunbookReadError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    if args.proposal_reference:
        from enterpriseops_api.incidents.runbook_policy import runbook_reference
        print(runbook_reference(evidence))
        return
    print(evidence.model_dump_json(exclude={"text"}, indent=2))


if __name__ == "__main__":
    main()
