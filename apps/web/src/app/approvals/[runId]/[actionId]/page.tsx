import Link from "next/link";
import { cookies } from "next/headers";
import { notFound } from "next/navigation";
import { StatusLabel, VersionChange } from "@/components/workflow-ui";
import { reviewSignIn } from "@/lib/review-sign-in";
import { approvalCookie, approvalPath, readRunApproval, type ProposalView } from "@/lib/run-approvals";
import { connectRunApproval, decideRunApproval, disconnectRunApproval, signInToRunApproval } from "./actions";

const messages: Record<string, string> = {
  session: "This session is invalid or expired. Enter a current review token.",
  forbidden: "Your session can view this run. Approval permission is required to decide.",
  missing: "This proposal is unavailable in your run.",
  stale: "The proposal or its decision changed. Review the current details before continuing.",
  unavailable: "The approval service is unavailable. Refresh to try again.",
  request: "This request could not be verified. Refresh before continuing.",
  review: "Confirm that you reviewed the change before approving.",
  signin: "Sign-in could not be verified. Try signing in again.",
  membership: "This account needs review access for this run.",
};

const deadlineFormat = new Intl.DateTimeFormat("en-US", {
  dateStyle: "medium", timeStyle: "short", timeZone: "UTC",
});

function RunStatus({ view, expired }: { view: ProposalView; expired: boolean }) {
  const outcome = view.delivery?.outcome;
  if (outcome === "verified") return <StatusLabel status="verified" />;
  if (outcome === "verification_failed") return <StatusLabel status="verification_failed" />;
  if (outcome === "blocked" || outcome === "invalid_request") return <StatusLabel status="execution_failed" />;
  if (view.decision?.decision === "rejected") return <StatusLabel status="rejected" />;
  if (view.decision?.revoked_at) return <span className="pill neutral">Approval revoked</span>;
  if (outcome === "queued" || outcome === "processing") {
    return <span className="pill warning">{outcome === "queued" ? "Queued for execution" : "Rollback in progress"}</span>;
  }
  if (expired) return <span className="pill neutral">Proposal expired</span>;
  if (view.decision) return <span className="pill neutral">Approval recorded</span>;
  return <StatusLabel status="awaiting_approval" />;
}

export default async function RunApprovalPage({ params, searchParams }: {
  params: Promise<{ runId: string; actionId: string }>;
  searchParams: Promise<{ notice?: string | string[] }>;
}) {
  const { runId, actionId } = await params;
  const path = approvalPath(runId, actionId);
  if (!path) notFound();
  const query = await searchParams;
  const notice = typeof query.notice === "string" && Object.hasOwn(messages, query.notice) ? messages[query.notice] : null;
  const jar = await cookies();
  const token = jar.get(approvalCookie)?.value;
  const result = await readRunApproval(runId, actionId, token);
  const canSignIn = !result.ok && result.reason === "session" && Boolean(reviewSignIn());

  return (
    <div className="standard-page run-approval">
      <Link href="/approvals">Approvals</Link>
      <h1 className="page-title">Run approval</h1>
      {notice && <p role="alert">{notice}</p>}
      {!result.ok ? (
        <section className="panel run-approval-access">
          {result.reason === "session" ? (
            <>
              {token && !notice && <p role="alert">{messages.session}</p>}
              {canSignIn && (
                <form action={signInToRunApproval.bind(null, runId, actionId)}>
                  <button className="button primary" type="submit">Sign in to review</button>
                </form>
              )}
              <form action={connectRunApproval.bind(null, runId, actionId)}>
                <label htmlFor="approval-token">Run review token</label>
                <input id="approval-token" name="token" type="password" autoComplete="off"
                  aria-describedby="approval-token-help" required />
                <p id="approval-token-help" className="muted">Use the token issued for this simulator run.</p>
                <button className={canSignIn ? "button secondary" : "button primary"} type="submit">Open review</button>
              </form>
            </>
          ) : (
            <>
              <p role="status">{messages[result.reason]}</p>
              <a className="button secondary" href={path}>Refresh review</a>
            </>
          )}
          {token && (
            <form action={disconnectRunApproval.bind(null, runId, actionId)}>
              <button type="submit" className="button text">End review session</button>
            </form>
          )}
        </section>
      ) : (
        <ReviewPanel view={result.value} path={path} runId={runId} actionId={actionId} />
      )}
    </div>
  );
}

function ReviewPanel({ view, path, runId, actionId }: {
  view: ProposalView; path: string; runId: string; actionId: string;
}) {
  const { proposal, delivery } = view;
  const expired = Date.parse(proposal.expires_at) <= Date.now();
  const verification = delivery?.verification;
  return (
    <section className="approval-summary panel run-approval-panel" aria-label="Proposed rollback">
      <div>
        <RunStatus view={view} expired={expired} />
        <h2>Roll back {proposal.service_id}</h2>
        <p className="muted">{view.tenant_id} · {view.environment} · Isolated simulator</p>
        <VersionChange proposal={{ expectedRelease: proposal.expected_release, targetRelease: proposal.rollback_release }} />
        <dl className="detail-list">
          <div><dt>Required revision</dt><dd>{proposal.expected_revision}</dd></div>
          <div><dt>Proposal version</dt><dd>{proposal.version}</dd></div>
          <div><dt>Expires</dt><dd><time dateTime={proposal.expires_at}>{deadlineFormat.format(new Date(proposal.expires_at))} UTC</time></dd></div>
        </dl>
        <h3>Evidence references</h3>
        <ul>
          {proposal.evidence_refs.map((ref, index) => <li key={`${index}:${ref}`}>{ref}</li>)}
        </ul>
      </div>
      <div>
        {verification && (
          <>
            <h3>Verification</h3>
            <dl className="detail-list">
              <div><dt>Observed release</dt><dd>{verification.observed_release}</dd></div>
              <div><dt>Observed revision</dt><dd>{verification.observed_revision}</dd></div>
              <div><dt>Simulated health</dt><dd>{verification.healthy ? "Healthy" : "Unhealthy"}</dd></div>
            </dl>
          </>
        )}
        {!view.decision && (expired ? <p>This proposal has expired.</p> : (
          view.can_decide ? (
            <form action={decideRunApproval.bind(null, runId, actionId, proposal.version, view.fingerprint)}>
              <label className="review-checkbox">
                <input type="checkbox" name="reviewed" required />
                <span>I reviewed the evidence and this simulated change.</span>
              </label>
              <div className="inline-actions">
                <button className="button primary" name="decision" value="approved" type="submit">Approve simulated rollback</button>
                <button className="button secondary" name="decision" value="rejected" type="submit" formNoValidate>Reject change</button>
              </div>
            </form>
          ) : <p>{messages.forbidden}</p>
        ))}
        <div className="inline-actions">
          <a className="button secondary" href={path}>Refresh status</a>
          <form action={disconnectRunApproval.bind(null, runId, actionId)}>
            <button className="button text" type="submit">End review session</button>
          </form>
        </div>
      </div>
    </section>
  );
}
