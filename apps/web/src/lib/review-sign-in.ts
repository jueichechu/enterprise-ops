import "server-only";

import {
  allowInsecureRequests, authorizationCodeGrant, buildAuthorizationUrl, calculatePKCECodeChallenge,
  Configuration, randomNonce, randomPKCECodeVerifier, randomState,
} from "openid-client";
import { z } from "zod";

const loopback = ["localhost", "127.0.0.1", "[::1]"];
const callbackPath = "/auth/review/callback";
const flowLifetime = 300;

export const reviewFlowCookie = "__Host-enterpriseops-review-flow";
export const reviewFlowCookieOptions = {
  path: "/", httpOnly: true, secure: true, sameSite: "lax", maxAge: flowLifetime,
} as const;

const secret = z.string().regex(/^[A-Za-z0-9_-]{43}$/);
export const assignmentPage = z.enum(["/incidents", "/runs"]);
export type AssignmentPage = z.infer<typeof assignmentPage>;

const flowDetails = z.object({ state: secret, nonce: secret, verifier: secret, expiresAt: z.number().int() });
const flowSchema = z.union([
  flowDetails.extend({ runId: z.uuid(), actionId: z.uuid() }),
  flowDetails.extend({ queue: z.literal(true), returnTo: assignmentPage.optional() }),
]);
type ReviewFlow = z.infer<typeof flowSchema>;

function configuredUrl(raw: string | undefined) {
  try {
    const url = new URL(raw ?? "");
    return !url.username && !url.password && !url.hash ? url : null;
  } catch {
    return null;
  }
}

export function reviewSignIn() {
  const origin = configuredUrl(process.env.ENTERPRISEOPS_WEB_ORIGIN);
  const issuerId = process.env.ENTERPRISEOPS_OIDC_ISSUER;
  const issuer = configuredUrl(issuerId);
  const authorization = configuredUrl(process.env.ENTERPRISEOPS_OIDC_AUTHORIZATION_URL);
  const token = configuredUrl(process.env.ENTERPRISEOPS_OIDC_TOKEN_URL);
  const audience = process.env.ENTERPRISEOPS_OIDC_AUDIENCE;
  const clientSecret = process.env.ENTERPRISEOPS_OIDC_CLIENT_SECRET;
  if (!origin || origin.pathname !== "/" || origin.search || !issuerId || !issuer || issuer.protocol !== "https:" || issuer.search
    || !authorization || !token || !audience?.trim() || !clientSecret) return null;

  const local = (url: URL) => url.protocol === "http:" && loopback.includes(url.hostname);
  if (origin.protocol !== "https:" && !local(origin)) return null;
  const localProvider = local(origin) && local(authorization) && authorization.origin === token.origin;
  if (!localProvider && (authorization.protocol !== "https:" || token.protocol !== "https:")) return null;

  const config = new Configuration({
    issuer: issuerId,
    authorization_endpoint: authorization.href,
    token_endpoint: token.href,
  }, audience, { client_secret: clientSecret, id_token_signed_response_alg: "RS256" });
  config.timeout = 5;
  if (localProvider) allowInsecureRequests(config);
  return { config, origin: origin.origin, callback: new URL(callbackPath, origin) };
}

type ReviewSignIn = NonNullable<ReturnType<typeof reviewSignIn>>;

export async function startReviewSignIn(
  signIn: ReviewSignIn, target: { runId: string; actionId: string } | { queue: true; returnTo: AssignmentPage },
) {
  const flow: ReviewFlow = {
    ...target, state: randomState(), nonce: randomNonce(), verifier: randomPKCECodeVerifier(),
    expiresAt: Date.now() + flowLifetime * 1000,
  };
  const destination = buildAuthorizationUrl(signIn.config, {
    redirect_uri: signIn.callback.href, scope: "openid", state: flow.state, nonce: flow.nonce,
    code_challenge: await calculatePKCECodeChallenge(flow.verifier), code_challenge_method: "S256",
  });
  return { flow, destination };
}

export function readReviewFlow(cookie: string | undefined, state: string[]) {
  if (!cookie || state.length !== 1) return null;
  try {
    const flow = flowSchema.parse(JSON.parse(cookie));
    return flow.expiresAt > Date.now() && flow.state === state[0] ? flow : null;
  } catch {
    return null;
  }
}

export async function exchangeReviewCode(signIn: ReviewSignIn, flow: ReviewFlow, search: string) {
  const callback = new URL(signIn.callback);
  callback.search = search;
  const tokens = await authorizationCodeGrant(signIn.config, callback, {
    expectedState: flow.state, expectedNonce: flow.nonce, pkceCodeVerifier: flow.verifier,
  });
  return tokens.id_token;
}
