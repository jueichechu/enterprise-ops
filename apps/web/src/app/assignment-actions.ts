"use server";

import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import {
  approvalCookie, approvalCookieOptions, approvalPath, endInvestigationSession, investigationCookie,
  investigationCookieOptions, openInvestigationSession, sessionMaxAge,
} from "@/lib/run-approvals";
import {
  assignmentPage, reviewFlowCookie, reviewFlowCookieOptions, reviewSignIn, startReviewSignIn, type AssignmentPage,
} from "@/lib/review-sign-in";

async function requireAssignmentOrigin(returnTo: AssignmentPage) {
  if (!assignmentPage.safeParse(returnTo).success) redirect("/incidents?notice=request");
  const signIn = reviewSignIn();
  if (!signIn || (await headers()).get("origin") !== signIn.origin) redirect(returnTo + "?notice=request");
  return signIn;
}

export async function signInToAssignments(returnTo: AssignmentPage) {
  const signIn = await requireAssignmentOrigin(returnTo);
  const { flow, destination } = await startReviewSignIn(signIn, { queue: true, returnTo });
  (await cookies()).set(reviewFlowCookie, JSON.stringify(flow), reviewFlowCookieOptions);
  redirect(destination.href);
}

export async function openAssignedRun(returnTo: AssignmentPage, runId: string, actionId: string) {
  await requireAssignmentOrigin(returnTo);
  const path = approvalPath(runId, actionId);
  if (!path) redirect(returnTo + "?notice=missing");
  const jar = await cookies();
  const session = await openInvestigationSession(runId, actionId, jar.get(investigationCookie)?.value);
  if (!session.ok) redirect(returnTo + "?notice=" + session.reason);
  const maxAge = sessionMaxAge(session.value.expires_at);
  if (maxAge <= 0) redirect(returnTo + "?notice=session");
  jar.set(approvalCookie, session.value.token, { ...approvalCookieOptions(runId), maxAge });
  redirect(returnTo === "/runs" ? `${path}/activity` : `${path}/investigation`);
}

export async function signOutOfAssignments(returnTo: AssignmentPage) {
  await requireAssignmentOrigin(returnTo);
  const jar = await cookies();
  const token = jar.get(investigationCookie)?.value;
  if (token) {
    const result = await endInvestigationSession(token);
    if (!result.ok && result.reason !== "session") redirect(returnTo + "?notice=signout");
  }
  jar.set(investigationCookie, "", { ...investigationCookieOptions, maxAge: 0 });
  redirect(returnTo);
}
