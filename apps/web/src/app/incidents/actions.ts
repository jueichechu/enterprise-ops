"use server";

import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import {
  approvalCookie, approvalCookieOptions, approvalPath, endInvestigationSession, investigationCookie,
  investigationCookieOptions, openInvestigationSession, sessionMaxAge,
} from "@/lib/run-approvals";
import { reviewFlowCookie, reviewFlowCookieOptions, reviewSignIn, startReviewSignIn } from "@/lib/review-sign-in";

async function requireQueueOrigin() {
  const signIn = reviewSignIn();
  if (!signIn || (await headers()).get("origin") !== signIn.origin) redirect("/incidents?notice=request");
  return signIn;
}

export async function signInToInvestigations() {
  const signIn = await requireQueueOrigin();
  const { flow, destination } = await startReviewSignIn(signIn, { queue: true });
  (await cookies()).set(reviewFlowCookie, JSON.stringify(flow), reviewFlowCookieOptions);
  redirect(destination.href);
}

export async function openAssignedInvestigation(runId: string, actionId: string) {
  await requireQueueOrigin();
  const path = approvalPath(runId, actionId);
  if (!path) redirect("/incidents?notice=missing");
  const jar = await cookies();
  const session = await openInvestigationSession(runId, actionId, jar.get(investigationCookie)?.value);
  if (!session.ok) redirect("/incidents?notice=" + session.reason);
  const maxAge = sessionMaxAge(session.value.expires_at);
  if (maxAge <= 0) redirect("/incidents?notice=session");
  jar.set(approvalCookie, session.value.token, { ...approvalCookieOptions(runId), maxAge });
  redirect(`${path}/investigation`);
}

export async function signOutOfInvestigations() {
  await requireQueueOrigin();
  const jar = await cookies();
  const token = jar.get(investigationCookie)?.value;
  if (token) {
    const result = await endInvestigationSession(token);
    if (!result.ok && result.reason !== "session") redirect("/incidents?notice=signout");
  }
  jar.set(investigationCookie, "", { ...investigationCookieOptions, maxAge: 0 });
  redirect("/incidents");
}
