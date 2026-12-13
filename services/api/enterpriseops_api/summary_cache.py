"""Scoped, short-lived pointers to independently authorized PostgreSQL summary receipts."""
from hashlib import sha256
import json
import os
from urllib.parse import urlsplit
from uuid import UUID

from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry


def configured_cache():
    url = os.environ.get("ENTERPRISEOPS_SUMMARY_REDIS_URL")
    if not url:
        return None
    parsed = urlsplit(url)
    if (parsed.query or parsed.fragment or not parsed.hostname or
            not (parsed.scheme == "rediss" or parsed.scheme == "redis" and parsed.hostname in ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("Use TLS for remote summary caches.")
    return Redis.from_url(url, socket_connect_timeout=0.25, socket_timeout=0.25, retry=Retry(NoBackoff(), 0))


def context_key(scope, principal, group, evidence, provider, facts):
    identity = [*scope.key, principal, group, evidence.sourceRecordId, evidence.observedAt,
                provider.mode, provider.target, provider.summary_payload(facts)]
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode()
    return "release-summary:v1:" + sha256(encoded).hexdigest()


def lookup(cache, key):
    try:
        value = cache.get(key)
        return UUID(bytes=value) if isinstance(value, bytes) and len(value) == 16 else None
    except RedisError:
        return None


def remember(cache, key, call_id):
    try:
        cache.set(key, call_id.bytes, ex=300)
    except RedisError:
        pass  # The admitted call is already durable.
