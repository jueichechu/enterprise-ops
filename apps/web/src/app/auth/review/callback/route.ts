import { NextRequest, NextResponse } from "next/server";
import {
  exchangeReviewCode, readReviewFlow, reviewFlowCookie, reviewFlowCookieOptions, reviewSignIn,
} from "@/lib/review-sign-in";
import { approvalCookie, approvalCookieOptions, approvalPath, issueRunReviewSession, readRunApproval } from "@/lib/run-approvals";

const responseHeaders = { "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" };

export async function GET(request: NextRequest) {
  const signIn = reviewSignIn();
  if (!signIn) return new NextResponse("Review sign-in is unavailable.", { status: 404, headers: responseHeaders });

  const flow = readReviewFlow(request.cookies.get(reviewFlowCookie)?.value, request.nextUrl.searchParams.getAll("state"));
  const path = flow && approvalPath(flow.runId, flow.actionId);
  if (!flow || !path) {
    return new NextResponse("Start sign-in again from your approval link.", { status: 400, headers: responseHeaders });
  }

  function complete(response: NextResponse) {
    for (const [name, value] of Object.entries(responseHeaders)) response.headers.set(name, value);
    response.cookies.set(reviewFlowCookie, "", { ...reviewFlowCookieOptions, maxAge: 0 });
    return response;
  }

  const failure = (notice: string) => complete(NextResponse.redirect(new URL(`${path}?notice=${notice}`, signIn.origin), 303));
  let idToken;
  try {
    idToken = await exchangeReviewCode(signIn, flow, request.nextUrl.search);
  } catch {
    return failure("signin");
  }
  if (!idToken) return failure("signin");
  const session = await issueRunReviewSession(flow.runId, idToken);
  if (!session.ok) {
    return failure(session.reason === "forbidden" ? "membership" : session.reason === "session" ? "signin" : "unavailable");
  }
  const view = await readRunApproval(flow.runId, flow.actionId, session.value.token);
  if (!view.ok) return failure(view.reason);
  const maxAge = Math.min(900, Math.floor((Date.parse(session.value.expires_at) - Date.now()) / 1000));
  if (maxAge <= 0) return failure("signin");

  // Commit a same-origin document before navigating so the Strict review cookie is sent.
  const response = new NextResponse(
    `<!doctype html><html lang="en"><meta charset="utf-8"><title>Open run review</title>`
    + `<meta http-equiv="refresh" content="0;url=${path}"><p><a href="${path}">Open run review</a></p></html>`,
    {
      headers: {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
      },
    },
  );
  response.cookies.set(approvalCookie, session.value.token, { ...approvalCookieOptions(flow.runId), maxAge });
  return complete(response);
}
