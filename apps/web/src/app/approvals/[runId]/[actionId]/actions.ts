"use server";

import { cookies, headers } from "next/headers";
import { notFound, redirect } from "next/navigation";
import {
  approvalCookie, approvalCookieOptions, approvalPath, approvalToken, decisionInput, readRunApproval,
  proposalMatch, publishRunReplacement, requestRunDeploymentCollection, submitRunDecision,
} from "@/lib/run-approvals";
import { reviewFlowCookie, reviewFlowCookieOptions, reviewSignIn, startReviewSignIn } from "@/lib/review-sign-in";

async function actionPath(runId: string, actionId: string) {
  const path = approvalPath(runId, actionId);
  if (!path) notFound();
  // Next.js checks Origin against the request host for server actions.
  if (!(await headers()).get("origin")) redirect(path + "?notice=request");
  return path;
}

export async function signInToRunApproval(runId: string, actionId: string) {
  const path = await actionPath(runId, actionId);
  const signIn = reviewSignIn();
  if (!signIn || (await headers()).get("origin") !== signIn.origin) redirect(path + "?notice=request");
  const { flow, destination } = await startReviewSignIn(signIn, { runId, actionId });
  (await cookies()).set(reviewFlowCookie, JSON.stringify(flow), reviewFlowCookieOptions);
  redirect(destination.href);
}

export async function connectRunApproval(runId: string, actionId: string, form: FormData) {
  const path = await actionPath(runId, actionId);
  const entered = form.get("token");
  const token = approvalToken.safeParse(typeof entered === "string" ? entered.trim() : entered);
  if (!token.success) redirect(path + "?notice=session");
  const lookup = await readRunApproval(runId, actionId, token.data);
  if (!lookup.ok) redirect(path + "?notice=" + lookup.reason);
  (await cookies()).set(approvalCookie, token.data, { ...approvalCookieOptions(runId), maxAge: 900 });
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
    if (outcome.reason === "session") jar.set(approvalCookie, "", { ...approvalCookieOptions(runId), maxAge: 0 });
    redirect(path + "?notice=" + outcome.reason);
  }
  redirect(path);
}

export async function replaceRunProposal(runId: string, actionId: string, version: number, fingerprint: string) {
  const path = await actionPath(runId, actionId);
  const match = proposalMatch.safeParse({ version, fingerprint });
  if (!match.success) redirect(path + "?notice=request");
  const jar = await cookies();
  const outcome = await publishRunReplacement(runId, actionId, jar.get(approvalCookie)?.value, match.data);
  if (!outcome.ok) {
    if (outcome.reason === "session") jar.set(approvalCookie, "", { ...approvalCookieOptions(runId), maxAge: 0 });
    const notice = outcome.reason === "release_evidence" ? "replacement_evidence" :
      outcome.reason === "forbidden" ? "proposer_required" : outcome.reason;
    redirect(path + "?notice=" + notice);
  }
  redirect(path + "?notice=replacement_published");
}

export async function disconnectRunApproval(runId: string, actionId: string) {
  const path = await actionPath(runId, actionId);
  (await cookies()).set(approvalCookie, "", { ...approvalCookieOptions(runId), maxAge: 0 });
  redirect(path);
}

export async function collectRunDeployments(runId: string, actionId: string, operationId: string, investigation = false) {
  const approval = await actionPath(runId, actionId);
  const path = investigation ? `${approval}/investigation` : approval;
  const jar = await cookies();
  const result = await requestRunDeploymentCollection(runId, actionId, jar.get(approvalCookie)?.value, operationId);
  if (!result.ok) {
    if (result.reason === "session") jar.set(approvalCookie, "", { ...approvalCookieOptions(runId), maxAge: 0 });
    const notice: Partial<Record<typeof result.reason, string>> = {
      stale: "evidence_conflict", missing: "evidence_missing", unavailable: "evidence_unavailable",
    };
    redirect(path + "?notice=" + (notice[result.reason] ?? result.reason));
  }
  redirect(path);
}
