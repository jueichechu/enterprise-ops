import "server-only";

import { z } from "zod";
import { fetchApi } from "./api-transport";
import { deploymentSchema } from "./deployment-evidence";

const uuid = z.uuid();
export const approvalToken = z.string().regex(/^[A-Za-z0-9_-]{43}$/);
export const proposalMatch = z.object({
  version: z.number().int().positive(),
  fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
});
export const decisionInput = proposalMatch.extend({
  decision: z.enum(["approved", "rejected"]),
});

const decisionSchema = z.object({
  decision: decisionInput.shape.decision,
  decided_at: z.iso.datetime({ offset: true }),
  revoked_at: z.iso.datetime({ offset: true }).nullable(),
  task_id: uuid.nullable(),
});

const releaseEvidenceFailure = z.enum(["release_evidence_unavailable", "release_evidence_mismatch"]);
export type ReleaseEvidenceFailure = z.infer<typeof releaseEvidenceFailure>;

const proposalSchema = z.object({
  tenant_id: z.string(),
  environment: z.string(),
  fingerprint: decisionInput.shape.fingerprint,
  can_decide: z.boolean(),
  can_replace: z.boolean().default(false),
  runbook_block: z.string().nullable().optional(),
  release_evidence_blocked: z.boolean().default(false),
  incident_id: z.string().regex(/^INC-[0-9]{1,12}$/).nullable().optional(),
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
    runbook_block: z.string().nullable().optional(),
    reason_code: releaseEvidenceFailure.optional(),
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
type Failure = "session" | "forbidden" | "missing" | "stale" | "unavailable" | "release_evidence" | "runbook";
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
  path: string | null, token: string | undefined, schema: z.ZodType<T>,
  { method = "GET", body, identity = false }: { method?: "GET" | "POST" | "DELETE"; body?: object; identity?: boolean } = {},
): Promise<Result<T>> {
  const service = approvalService();
  if (!service) return { ok: false, reason: "unavailable" };
  if (!path) return { ok: false, reason: "missing" };
  if (!token || (!identity && !approvalToken.safeParse(token).success)) return { ok: false, reason: "session" };
  try {
    const response = await fetchApi(service, path, {
      method,
      body: body ? JSON.stringify(body) : undefined,
      headers: { Authorization: `Bearer ${token}`, ...(body ? { "Content-Type": "application/json" } : {}) },
      signal: AbortSignal.timeout(7000),
    });
    if (!response.ok) {
      const reasons: Partial<Record<number, Failure>> = {
        401: "session", 403: "forbidden", 404: "missing", 409: "stale", 412: "release_evidence", 424: "runbook",
      };
      return { ok: false, reason: reasons[response.status] ?? "unavailable" };
    }
    return { ok: true, value: schema.parse(response.status === 204 ? undefined : await response.json()) };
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

const releaseEvidenceSchema = z.object({
  proposal_fingerprint: decisionInput.shape.fingerprint,
  evidence: deploymentSchema,
}).nullable();

export function readProposalReleaseEvidence(runId: string, actionId: string, token?: string) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/release-evidence`, token, releaseEvidenceSchema);
}

const activityEvent = z.object({ id: z.string(), occurred_at: z.iso.datetime({ offset: true }) });
const investigationActivity = z.object({
  proposal_version: z.number().int().positive(),
  older_attempts_omitted: z.boolean().default(false),
  events: z.array(z.union([
    activityEvent.extend({
      kind: z.enum(["collection_requested", "deployments_collected", "no_deployments", "collection_rate_limited",
        "collection_unavailable", "collection_invalid"]),
      page: z.number().int().positive(),
    }),
    activityEvent.extend({
      kind: z.enum(["approved", "rejected", "approval_revoked", "rollback_applied", "rollback_blocked",
        "rollback_invalid", "recovery_verified", "recovery_failed"]),
      version: z.number().int().positive(),
      release: z.string(),
      reason_code: releaseEvidenceFailure.optional(),
    }),
  ])).max(60),
});
export type InvestigationActivity = z.infer<typeof investigationActivity>;

export function readInvestigationActivity(runId: string, actionId: string, token?: string) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/activity`, token, investigationActivity);
}

export function submitRunDecision(runId: string, actionId: string, token: string | undefined, decision: DecisionInput) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/decision`, token, decisionSchema, { method: "POST", body: decision });
}

export function requestRunDeploymentCollection(runId: string, actionId: string, token: string | undefined, operationId: string) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/deployment-evidence`, token, z.object({ task_id: uuid }),
    { method: "POST", body: { operation_id: operationId } });
}

export function publishRunReplacement(runId: string, actionId: string, token: string | undefined, match: z.infer<typeof proposalMatch>) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/replacement`, token, proposalMatch.extend({ operation_id: uuid }), { method: "POST", body: match });
}

const issuedSession = z.object({ token: approvalToken, expires_at: z.iso.datetime({ offset: true }) });

export function issueRunReviewSession(runId: string, idToken: string) {
  const path = uuid.safeParse(runId).success ? `/v1/approval-runs/${runId}/sessions` : null;
  return request(path, idToken, issuedSession, { method: "POST", identity: true });
}

const assignmentKey = z.object({ run_id: uuid, action_id: uuid });
const assignmentsPage = z.object({
  assignments: z.array(assignmentKey.extend({
    tenant_id: z.string(), environment: z.string(), service_id: z.string(),
    incident_id: z.string().regex(/^INC-[0-9]{1,12}$/).nullable(),
  })).max(50),
  next_after: assignmentKey.nullable(),
});

export function issueInvestigationSession(idToken: string) {
  return request("/v1/investigation-sessions", idToken, issuedSession, { method: "POST", identity: true });
}

export function readAssignedInvestigations(token: string, afterRun?: string, afterAction?: string) {
  const cursor = assignmentKey.safeParse({ run_id: afterRun, action_id: afterAction });
  const query = cursor.success ? "?" + new URLSearchParams({
    after_run: cursor.data.run_id, after_action: cursor.data.action_id,
  }) : "";
  return request("/v1/investigations" + query, token, assignmentsPage);
}

export function openInvestigationSession(runId: string, actionId: string, token?: string) {
  const path = approvalPath(runId, actionId) ? `/v1/investigations/${runId}/${actionId}/session` : null;
  return request(path, token, issuedSession, { method: "POST" });
}

export function endInvestigationSession(token: string) {
  return request("/v1/investigation-sessions/current", token, z.undefined(), { method: "DELETE" });
}

export function sessionMaxAge(expiresAt: string) {
  return Math.min(900, Math.floor((Date.parse(expiresAt) - Date.now()) / 1000));
}

export const approvalCookie = "enterpriseops-approval-session";
export const investigationCookie = "__Host-enterpriseops-investigations";
export const investigationCookieOptions = { path: "/", httpOnly: true, sameSite: "strict", secure: true } as const;

export function approvalCookieOptions(runId: string) {
  return { path: `/approvals/${runId}`, httpOnly: true, sameSite: "strict", secure: true } as const;
}

const readinessReport = z.object({
  tenant: z.string(), environment: z.string(), source: z.enum(["live", "synthetic", "sqlserver"]), observed_at: z.iso.datetime({ offset: true }),
  table: z.union([z.object({ projectId: z.string(), datasetId: z.string(), tableId: z.string() }),
    z.object({ database: z.string(), owner: z.string(), name: z.string() })]),
  etag: z.string(), schema_ready: z.boolean(),
  review: z.object({ status: z.enum(["ready", "blocked", "incomplete"]),
    actions: z.array(z.object({ check: z.string(), action: z.string() })),
  }).optional(),
  key_quality: z.object({
    column: z.string(), status: z.string(),
    counts: z.object({ rows: z.number().int().nonnegative(), missing: z.number().int().nonnegative(),
      duplicates: z.number().int().nonnegative() }).nullable(),
  }).optional(),
  freshness: z.object({
    status: z.string(), column: z.string(), max_age_minutes: z.number().int().positive(),
    query_job: z.string().optional(), bytes_processed: z.number().int().nonnegative().optional(),
    checked_at: z.iso.datetime({ offset: true }).nullable(), latest_at: z.iso.datetime({ offset: true }).nullable(),
  }).optional(),
  checks: z.array(z.object({
    check: z.string(), expected: z.string(), observed: z.string().nullable(),
    passed: z.boolean(), remediation: z.string().nullable(),
  })),
});
export type SavedReadinessReport = z.infer<typeof readinessReport>;

const sourceHit = z.object({
  origin: z.enum(["synthetic", "bigquery", "gcs"]).default("synthetic"),
  source_updated_at: z.iso.datetime({ offset: true }).nullish(),
  source_ref: z.string(), source_kind: z.enum(["incident", "runbook"]), source_version: z.string(),
  title: z.string(), excerpt: z.string(),
});

export async function searchInvestigation(runId: string, actionId: string, query: string, token?: string,
                                          method: "lexical" | "vector" | "answer" = "lexical") {
  const path = proposalApiPath(runId, actionId);
  if (method === "answer") {
    const result = await request(path && path + "/search/answer?" + new URLSearchParams({ q: query }), token,
      z.object({ incident: sourceHit.nullable(), runbook: sourceHit.nullable() }));
    if (!result.ok) return result;
    return { ok: true as const, value: [result.value.incident, result.value.runbook].filter(hit => hit !== null) };
  }
  return request(path && path + "/search?" + new URLSearchParams({ q: query, method }), token, z.array(sourceHit).max(5));
}

export function readRunReadiness(runId: string, actionId: string, token?: string) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/readiness`, token, z.array(readinessReport).max(10));
}

const runbook = z.object({
  incident_id: z.string(), origin: z.enum(["gcs", "synthetic"]),
  evidence: z.object({
    text: z.string(), sha256: z.string().regex(/^[a-f0-9]{64}$/),
    version: z.object({
      bucket: z.string(), name: z.string(), generation: z.string(), metageneration: z.string(),
      updated: z.iso.datetime({ offset: true }),
    }),
  }),
});

export function readInvestigationRunbook(runId: string, actionId: string, token?: string) {
  const path = proposalApiPath(runId, actionId);
  return request(path && `${path}/runbook`, token, runbook.nullable());
}
