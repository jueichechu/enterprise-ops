"use server";

import { cookies, headers } from "next/headers";
import { notFound, redirect } from "next/navigation";
import { approvalCookie, approvalPath, approvalToken, decisionInput, readRunApproval, submitRunDecision } from "@/lib/run-approvals";

async function actionPath(runId: string, actionId: string) {
  const path = approvalPath(runId, actionId);
  if (!path) notFound();
  // Next.js checks Origin against the request host for server actions.
  if (!(await headers()).get("origin")) redirect(path + "?notice=request");
  return path;
}

function sessionOptions(runId: string) {
  return { path: `/approvals/${runId}`, httpOnly: true, sameSite: "strict", secure: true } as const;
}

export async function connectRunApproval(runId: string, actionId: string, form: FormData) {
  const path = await actionPath(runId, actionId);
  const entered = form.get("token");
  const token = approvalToken.safeParse(typeof entered === "string" ? entered.trim() : entered);
  if (!token.success) redirect(path + "?notice=session");
  const lookup = await readRunApproval(runId, actionId, token.data);
  if (!lookup.ok) redirect(path + "?notice=" + lookup.reason);
  (await cookies()).set(approvalCookie, token.data, { ...sessionOptions(runId), maxAge: 900 });
  redirect(path);
}

export async function decideRunApproval(
  runId: string, actionId: string, version: number, fingerprint: string, form: FormData,
) {
  const path = await actionPath(runId, actionId);
  const decision = decisionInput.safeParse({ version, fingerprint, decision: form.get("decision") });
  if (!decision.success) redirect(path + "?notice=request");
  if (decision.data.decision === "approved" && form.get("reviewed") !== "on") {
    redirect(path + "?notice=review");
  }
  const jar = await cookies();
  const outcome = await submitRunDecision(runId, actionId, jar.get(approvalCookie)?.value, decision.data);
  if (!outcome.ok) {
    if (outcome.reason === "session") jar.set(approvalCookie, "", { ...sessionOptions(runId), maxAge: 0 });
    redirect(path + "?notice=" + outcome.reason);
  }
  redirect(path);
}

export async function disconnectRunApproval(runId: string, actionId: string) {
  const path = await actionPath(runId, actionId);
  (await cookies()).set(approvalCookie, "", { ...sessionOptions(runId), maxAge: 0 });
  redirect(path);
}
