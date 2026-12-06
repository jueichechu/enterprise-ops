import "server-only";

import { z } from "zod";

const uuid = z.uuid();
export const approvalToken = z.string().regex(/^[A-Za-z0-9_-]{43}$/);
export const decisionInput = z.object({
  version: z.number().int().positive(),
  fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
  decision: z.enum(["approved", "rejected"]),
});

const decisionSchema = z.object({
  decision: decisionInput.shape.decision,
  decided_at: z.iso.datetime({ offset: true }),
  revoked_at: z.iso.datetime({ offset: true }).nullable(),
  task_id: uuid.nullable(),
});

const proposalSchema = z.object({
  tenant_id: z.string(),
  environment: z.string(),
  fingerprint: decisionInput.shape.fingerprint,
  can_decide: z.boolean(),
  deployment_incident_id: z.string().regex(/^INC-[0-9]{1,12}$/).nullable().optional(),
  proposal: z.object({
    action_id: uuid,
    version: decisionInput.shape.version,
    service_id: z.string(),
    expected_revision: z.number().int().positive(),
    expected_release: z.string(),
    rollback_release: z.string(),
    evidence_refs: z.array(z.string()),
    expires_at: z.iso.datetime({ offset: true }),
  }),
  decision: decisionSchema.nullable(),
  delivery: z.object({
    outcome: z.enum(["queued", "processing", "verified", "verification_failed", "blocked", "invalid_request"]),
    verification: z.object({
      observed_release: z.string(),
      observed_revision: z.number().int().positive(),
      healthy: z.boolean(),
    }).nullable(),
  }).nullable(),
});

export type ProposalView = z.infer<typeof proposalSchema>;
const deploymentEvidenceSchema = z.object({
  incident_id: z.string().regex(/^INC-[0-9]{1,12}$/),
  repository: z.string().regex(/^[a-zA-Z0-9-]+\/[a-zA-Z0-9_.-]+$/),
  github_environment: z.string(),
  page: z.number().int().positive(),
  outcome: z.enum(["queued", "processing", "found", "not_found", "rate_limited", "source_unavailable", "invalid_request"]),
  collected_at: z.iso.datetime({ offset: true }).nullable(),
  records: z.array(z.object({
    id: z.string().regex(/^[1-9][0-9]*$/),
    sha: z.string().regex(/^[0-9a-f]{40}$/),
    updated_at: z.iso.datetime({ offset: true }),
  })).max(20),
  next_page: z.number().int().positive().nullable(),
});
export type RunDeploymentEvidence = z.infer<typeof deploymentEvidenceSchema>;
type DecisionInput = z.infer<typeof decisionInput>;
type Failure = "session" | "forbidden" | "missing" | "stale" | "unavailable";
type Result<T> = { ok: true; value: T } | { ok: false; reason: Failure };

export function approvalPath(runId: string, actionId: string) {
  if (!uuid.safeParse(runId).success || !uuid.safeParse(actionId).success) return null;
  return `/approvals/${runId}/${actionId}`;
}

function approvalService() {
  const baseUrl = process.env.ENTERPRISEOPS_API_URL;
  if (!baseUrl) return null;
  try {
    const url = new URL(baseUrl);
    if (url.protocol === "https:" || (url.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname))) {
      return url;
    }
  } catch {
    return null;
  }
  return null;
}

async function request<T>(
  path: string | null, token: string | undefined, schema: z.ZodType<T>, body?: object,
): Promise<Result<T>> {
  const service = approvalService();
  if (!service) return { ok: false, reason: "unavailable" };
  if (!path) return { ok: false, reason: "missing" };
  if (!approvalToken.safeParse(token).success) return { ok: false, reason: "session" };
  try {
    const mode = body ? { method: "POST", body: JSON.stringify(body) } : {};
    const response = await fetch(new URL(path, service), {
      ...mode,
      headers: { Authorization: `Bearer ${token}`, ...(body ? { "Content-Type": "application/json" } : {}) },
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(7000),
    });
    if (!response.ok) {
      const reasons: Partial<Record<number, Failure>> = { 401: "session", 403: "forbidden", 404: "missing", 409: "stale" };
      return { ok: false, reason: reasons[response.status] ?? "unavailable" };
    }
    return { ok: true, value: schema.parse(await response.json()) };
  } catch {
    return { ok: false, reason: "unavailable" };
  }
}

function proposalApiPath(runId: string, actionId: string) {
  return approvalPath(runId, actionId) ? `/v1/approval-runs/${runId}/proposals/${actionId}` : null;
}

export function readRunApproval(runId: string, actionId: string, token?: string): Promise<Result<ProposalView>> {
  return request(proposalApiPath(runId, actionId), token, proposalSchema);
}

export function readRunDeploymentEvidence(runId: string, token?: string): Promise<Result<RunDeploymentEvidence | null>> {
  const path = uuid.safeParse(runId).success ? `/v1/approval-runs/${runId}/deployment-evidence` : null;
  return request(path, token, deploymentEvidenceSchema.nullable());
}

export function readInvestigationDeploymentEvidence(runId: string, actionId: string, token?: string) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/deployment-evidence`, token, deploymentEvidenceSchema.nullable());
}

export function submitRunDecision(runId: string, actionId: string, token: string | undefined, decision: DecisionInput) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/decision`, token, decisionSchema, decision);
}

export function requestRunDeploymentCollection(runId: string, actionId: string, token: string | undefined, operationId: string) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/deployment-evidence`, token, z.object({ task_id: uuid }), { operation_id: operationId });
}

const issuedSession = z.object({ token: approvalToken, expires_at: z.iso.datetime({ offset: true }) });

export async function issueRunReviewSession(runId: string, idToken: string): Promise<Result<z.infer<typeof issuedSession>>> {
  const service = approvalService();
  if (!service || !uuid.safeParse(runId).success) return { ok: false, reason: "unavailable" };
  try {
    const response = await fetch(new URL(`/v1/approval-runs/${runId}/sessions`, service), {
      method: "POST",
      headers: { Authorization: `Bearer ${idToken}` },
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(7000),
    });
    if (response.status === 401) return { ok: false, reason: "session" };
    if (response.status === 403) return { ok: false, reason: "forbidden" };
    if (!response.ok) return { ok: false, reason: "unavailable" };
    return { ok: true, value: issuedSession.parse(await response.json()) };
  } catch {
    return { ok: false, reason: "unavailable" };
  }
}

export const approvalCookie = "enterpriseops-approval-session";

export function approvalCookieOptions(runId: string) {
  return { path: `/approvals/${runId}`, httpOnly: true, sameSite: "strict", secure: true } as const;
}
