import "server-only";

const metadataIdentityUrl =
  "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity";
const refreshMarginMs = 30_000;

type ServiceIdentity = { audience: string; token: string; expiresAt: number };
const identityCacheKey = Symbol.for("enterpriseops.cloud-run-api-identity");
const runtime = globalThis as typeof globalThis & {
  [identityCacheKey]?: {
    current?: ServiceIdentity;
    refreshing?: { audience: string; request: Promise<ServiceIdentity> };
  };
};
// Next.js may load separate server bundles for the same app.
const identityCache = runtime[identityCacheKey] ??= {};

async function readMetadataIdentity(audience: string): Promise<ServiceIdentity> {
  const endpoint = new URL(metadataIdentityUrl);
  endpoint.searchParams.set("audience", audience);
  const response = await fetch(endpoint, {
    headers: { "Metadata-Flavor": "Google" },
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(2000),
  });
  if (!response.ok || response.headers.get("Metadata-Flavor") !== "Google") {
    throw new Error("Service identity is unavailable.");
  }
  const token = (await response.text()).trim();
  if (token.length > 8192 || !/^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(token)) {
    throw new Error("Service identity is invalid.");
  }
  const claims = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString("utf8"));
  const expiresAt = claims?.exp * 1000;
  if (claims?.aud !== audience || !Number.isSafeInteger(claims?.exp) || expiresAt <= Date.now() + refreshMarginMs) {
    throw new Error("Service identity does not match the API audience or lifetime.");
  }
  return { audience, token, expiresAt };
}

async function serviceIdentity(audience: string) {
  const current = identityCache.current;
  if (current?.audience === audience && current.expiresAt > Date.now() + refreshMarginMs) {
    return current.token;
  }
  if (identityCache.refreshing?.audience !== audience) {
    identityCache.refreshing = { audience, request: readMetadataIdentity(audience) };
  }
  const { request } = identityCache.refreshing;
  try {
    identityCache.current = await request;
    return identityCache.current.token;
  } finally {
    if (identityCache.refreshing?.request === request) identityCache.refreshing = undefined;
  }
}

export async function fetchApi(service: URL, path: string, options: RequestInit) {
  const target = new URL(path, service);
  if (target.origin !== service.origin || target.username || target.password) {
    throw new Error("The API request does not match its configured origin.");
  }
  const headers = new Headers(options.headers);
  const authentication = process.env.ENTERPRISEOPS_API_AUTH;
  if (authentication !== undefined) {
    if (authentication !== "cloud-run" || service.protocol !== "https:") {
      throw new Error("Configure an HTTPS Cloud Run API for service authentication.");
    }
    headers.set("X-Serverless-Authorization", `Bearer ${await serviceIdentity(service.origin)}`);
  }
  return fetch(target, { ...options, headers, cache: "no-store", redirect: "error" });
}
