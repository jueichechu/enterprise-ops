import { createHash, randomBytes, randomUUID } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import postgres from "postgres";
import { z } from "zod";
import { fixtureInvestigationProvider } from "@/lib/fixture-investigations";
import { createWorkspaceState, isRunning, workspaceReducer } from "@/lib/simulation";
import type { Visit } from "@/lib/demo";
import reports from "../readiness/sample-reports.json";

let pool: ReturnType<typeof postgres> | undefined;
const scope = { customerId: z.string().max(64), version: z.uuid() };
const input = z.discriminatedUnion("type", [
  z.strictObject({ type: z.literal("open") }),
  z.strictObject({ ...scope, type: z.enum(["select", "reset", "check"]) }),
  z.strictObject({ ...scope, type: z.literal("decide"), proposalId: z.string().max(80),
    proposalVersion: z.number().int(), reviewed: z.boolean(), decision: z.enum(["approved", "rejected"]) }),
]);

function assess(customerId: string) {
  const sample = reports.find(r => r.tenant === customerId)!;
  const checks = sample.checks.map(c => ({ ...c, passed: c.expected === c.observed }));
  const schema_ready = checks.every(c => c.passed);
  const now = new Date();
  const rows = [
    { key: "A", age: 30 }, { key: null, age: 21 }, { key: "A", age: 14 },
  ];
  const keys = rows.flatMap(row => row.key ? [row.key] : []);
  const age = Math.min(...rows.map(row => row.age));
  const counts = { rows: rows.length, missing: rows.length - keys.length, duplicates: keys.length - new Set(keys).size };
  return { ...sample, source: "synthetic" as const, observed_at: now.toISOString(), checks, schema_ready,
    freshness: { ...sample.freshness, checked_at: schema_ready ? now.toISOString() : null,
      latest_at: schema_ready ? new Date(now.getTime() - age * 60000).toISOString() : null,
      status: !schema_ready ? "incompatible" : age <= sample.freshness.max_age_minutes ? "current" : "stale" },
    key_quality: { ...sample.key_quality, counts: schema_ready ? counts : null,
      status: !schema_ready ? "incompatible" : counts.missing || counts.duplicates ? "defects" : "clean" } };
}

function apply(visit: Visit, action: Exclude<z.infer<typeof input>, { type: "open" }>) {
  const { state } = visit;
  const { customerId, type } = action;
  if (visit.version !== action.version || !Object.hasOwn(state.scenarios, customerId) ||
      (type !== "select" && state.selectedCustomer !== customerId)) return false;
  const scenario = state.scenarios[customerId];
  if (type === "decide") {
    const { proposal } = scenario.fixture.investigation;
    const { decision, proposalVersion, proposalId, reviewed } = action;
    let next = workspaceReducer(state, { type, customerId, reviewed, generation: scenario.generation,
      approval: { customerId, incidentId: proposal.incidentId, proposalId, proposalVersion,
        decision, decidedAt: new Date().toISOString() } });
    if (next === state) return false;
    // Apply and verify only the session's simulator, in the same transaction as approval.
    for (let i = 0; i < 2; i++) {
      const { status, generation } = next.scenarios[customerId];
      if (!isRunning(status)) break;
      next = workspaceReducer(next, { type: "advance", customerId, status, generation,
        occurredAt: new Date().toISOString() });
    }
    visit.state = next;
  } else if (type === "check") {
    visit.reports[customerId] = assess(customerId);
  } else {
    visit.state = workspaceReducer(state, { type, customerId });
    if (type === "reset") delete visit.reports[customerId];
  }
  visit.version = randomUUID();
  return true;
}

const fail = (status: number) => NextResponse.json({ unavailable: true }, { status });

export async function POST(req: NextRequest) {
  const url = process.env.ENTERPRISEOPS_DEMO_DATABASE;
  const origin = process.env.ENTERPRISEOPS_WEB_ORIGIN;
  const instance = process.env.ENTERPRISEOPS_CLOUD_SQL_INSTANCE;
  if (process.env.ENTERPRISEOPS_PUBLIC_DEMO !== "1") return fail(404);
  if (instance !== undefined && !/^[a-z][a-z0-9-]{4,28}[a-z0-9]:[a-z]+-[a-z0-9]+[0-9]:[a-z][a-z0-9-]{0,96}$/.test(instance)) return fail(503);
  if (!url || !origin || process.env.ENTERPRISEOPS_API_URL || process.env.ENTERPRISEOPS_OIDC_ISSUER) return fail(503);
  if (!origin.startsWith("https://") && !/^http:\/\/(localhost|127\.0\.0\.1):[0-9]+$/.test(origin)) return fail(503);
  if (req.headers.get("origin") !== origin || req.headers.get("content-type") !== "application/json") return fail(403);
  const length = Number(req.headers.get("content-length"));
  if (!Number.isInteger(length) || length <= 0 || length > 1024 || req.headers.has("transfer-encoding")) return fail(413);
  const parsed = input.safeParse(await req.json().catch(() => null));
  if (!parsed.success) return fail(400);
  const action = parsed.data;
  const secure = origin.startsWith("https://");
  const name = secure ? "__Host-eops-demo" : "eops-demo";
  const cookie = req.cookies.get(name)?.value;
  const hash = (value: string) => createHash("sha256").update(value).digest("hex");
  try {
    pool ??= postgres(url, {
      // The Cloud Run integration authenticates and encrypts the upstream connection.
      path: instance ? `/cloudsql/${instance}/.s.PGSQL.5432` : undefined,
      max: 4, connect_timeout: 5, idle_timeout: 10,
      connection: { statement_timeout: 3000, lock_timeout: 1000 } });
    return await pool.begin(async sql => {
      // Serialize global admission across replicas. No model or external tool is available here.
      const [limit] = await sql`UPDATE demo_control SET
        requests=CASE WHEN minute=date_trunc('minute', now()) THEN requests + 1 ELSE 1 END,
        minute=date_trunc('minute', now()),
        actions=CASE WHEN day=(now() AT TIME ZONE 'UTC')::date THEN actions ELSE 0 END,
        day=(now() AT TIME ZONE 'UTC')::date
        WHERE singleton RETURNING enabled, requests, minute_limit, actions, daily_limit`;
      if (!limit?.enabled) return fail(503);
      if (limit.requests > limit.minute_limit || limit.actions >= limit.daily_limit) return fail(429);
      const [row] = cookie ? await sql`UPDATE demo_visits SET
        requests=CASE WHEN minute=date_trunc('minute', now()) THEN requests + 1 ELSE 1 END,
        minute=date_trunc('minute', now())
        WHERE digest=${hash(cookie)} AND expires>now() RETURNING snapshot, requests` : [];
      if (row?.requests > 20) return fail(429);
      const token = row ? cookie! : randomBytes(32).toString("base64url");
      let visit: Visit;
      if (!row) {
        if (action.type !== "open") return fail(401);
        await sql`DELETE FROM demo_visits WHERE expires<=now()`;
        visit = { version: randomUUID(), state: createWorkspaceState(await fixtureInvestigationProvider.loadWorkspace()), reports: {} };
        await sql`INSERT INTO demo_visits(digest,snapshot) VALUES (${hash(token)},${JSON.stringify(visit)}::text::jsonb)`;
      } else {
        visit = row.snapshot;
        if (action.type !== "open") {
          if (!apply(visit, action)) return fail(409);
          await sql`UPDATE demo_visits SET snapshot=${JSON.stringify(visit)}::text::jsonb WHERE digest=${hash(token)}`;
        }
      }
      if (!row || action.type !== "open") await sql`UPDATE demo_control SET actions=actions+1 WHERE singleton`;
      const response = NextResponse.json(visit, { headers: { "Cache-Control": "private, no-store" } });
      if (!row) response.cookies.set(name, token, { secure, httpOnly: true, sameSite: "strict", path: "/", maxAge: 1800 });
      return response;
    });
  } catch {
    console.error("Public demo storage unavailable");
    return fail(503);
  }
}
