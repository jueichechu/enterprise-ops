import { randomUUID } from "node:crypto";
import Link from "next/link";
import { cookies } from "next/headers";
import { notFound } from "next/navigation";
import { IconChevronRight, IconCode } from "@tabler/icons-react";
import { StateMark, StatusLabel, VersionChange } from "@/components/workflow-ui";
import type { DeploymentEvidence } from "@/contracts/investigation";
import { reviewSignIn } from "@/lib/review-sign-in";
import {
  approvalCookie, approvalPath, readInvestigationActivity, readInvestigationDeploymentEvidence, readRunApproval,
  readProposalReleaseEvidence, readRunDeploymentEvidence, type InvestigationActivity, type ProposalView, type RunDeploymentEvidence,
} from "@/lib/run-approvals";
import {
  collectRunDeployments, connectRunApproval, decideRunApproval, disconnectRunApproval, replaceRunProposal, signInToRunApproval,
} from "./actions";
import { InvestigationTimeline, ReleaseEvidenceBlockDetails } from "./investigation-activity";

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
  evidence_conflict: "A collection is already queued or the request changed. Refresh to see the current evidence.",
  evidence_missing: "This proposal has no configured GitHub deployment source.",
  evidence_unavailable: "The collection request could not be confirmed. Refresh to check its status.",
  runbook: "The runbook could not be verified against this proposal. Refresh the review.",
  release_evidence: "Approval requires matching release evidence. Refresh status after the ledger is restored.",
  replacement_evidence: "The ledger must match the current simulator releases before you can publish a replacement.",
  proposer_required: "Proposal permission is required to publish a replacement.",
  replacement_published: "Replacement published. The new proposal awaits approval.",
};

const deadlineFormat = new Intl.DateTimeFormat("en-US", {
  dateStyle: "medium", timeStyle: "short", timeZone: "UTC",
});

function RunStatus({ view, expired }: { view: ProposalView; expired: boolean }) {
  const outcome = view.delivery?.outcome;
  if (outcome === "verified") return <StatusLabel status="verified" />;
  if (outcome === "verification_failed") return <StatusLabel status="verification_failed" />;
  if (outcome === "blocked" && (view.delivery?.reason_code || view.delivery?.runbook_block)) return <StateMark tone="blocked">Rollback blocked</StateMark>;
  if (outcome === "blocked" || outcome === "invalid_request") return <StatusLabel status="execution_failed" />;
  if (view.decision?.decision === "rejected") return <StatusLabel status="rejected" />;
  if (view.decision?.revoked_at) return <StateMark tone="stopped">Approval revoked</StateMark>;
  if (outcome === "queued" || outcome === "processing") {
    return <StateMark tone="active">{outcome === "queued" ? "Queued for execution" : "Rollback in progress"}</StateMark>;
  }
  if (expired) return <StateMark tone="stopped">Proposal expired</StateMark>;
  if (view.decision) return <StateMark tone="recorded">Approval recorded</StateMark>;
  return <StatusLabel status="awaiting_approval" />;
}

export type RunReviewProps = {
  params: Promise<{ runId: string; actionId: string }>;
  searchParams: Promise<{ notice?: string | string[] }>;
};

export async function RunReview({ params, searchParams, mode = "approval" }: RunReviewProps & {
  mode?: "approval" | "investigation" | "activity";
}) {
  const { runId, actionId } = await params;
  const path = approvalPath(runId, actionId);
  if (!path) notFound();
  const query = await searchParams;
  const notice = typeof query.notice === "string" && Object.hasOwn(messages, query.notice) ? messages[query.notice] : null;
  const jar = await cookies();
  const token = jar.get(approvalCookie)?.value;
  const investigation = mode === "investigation";
  const [result, evidence, activity, release] = await Promise.all([
    readRunApproval(runId, actionId, token),
    mode === "activity" ? null :
      investigation ? readInvestigationDeploymentEvidence(runId, actionId, token) : readRunDeploymentEvidence(runId, token),
    mode === "approval" ? null : readInvestigationActivity(runId, actionId, token),
    investigation ? readProposalReleaseEvidence(runId, actionId, token) : null,
  ]);
  const timeline = result.ok && activity?.ok && activity.value.proposal_version === result.value.proposal.version
    ? activity.value : null;
  if (mode === "activity") {
    return result.ok ? <RunActivity view={result.value} activity={timeline} runId={runId} path={path} /> : (
      <div className="standard-page run-approval">
        <Link href="/runs">Agent Runs</Link>
        <h1 className="page-title">Run activity</h1>
        <section className="panel run-approval-access">
          <p role="status">{result.reason === "session" ? "Open the run from Agent Runs to start a new session." : messages[result.reason]}</p>
          <Link href="/runs" className="button secondary">View assigned runs</Link>
        </section>
      </div>
    );
  }
  if (investigation && result.ok) {
    const ledger = release?.ok ? release.value : null;
    const matchesProposal = ledger?.proposal_fingerprint === result.value.fingerprint;
    return <RunInvestigation view={result.value} evidence={evidence?.ok ? evidence.value : null}
      releaseEvidence={matchesProposal ? ledger.evidence : null}
      releaseUnavailable={(release?.ok === false && release.reason === "unavailable") || Boolean(ledger && !matchesProposal)}
      activity={timeline} unavailable={!evidence?.ok} path={path} notice={notice} runId={runId} actionId={actionId} />;
  }
  const canSignIn = !result.ok && result.reason === "session" && Boolean(reviewSignIn());
  const evidenceNoticeShownInPanel = result.ok && result.value.release_evidence_blocked && notice === messages.release_evidence;

  return (
    <div className="standard-page run-approval">
      <Link href="/approvals">Approvals</Link>
      <h1 className="page-title">{investigation ? "Run investigation" : "Run approval"}</h1>
      {notice && !evidenceNoticeShownInPanel && <p role={notice === messages.replacement_published ? "status" : "alert"}>{notice}</p>}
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
              <a className="button secondary" href={investigation ? `${path}/investigation` : path}>Refresh review</a>
            </>
          )}
          {token && (
            <form action={disconnectRunApproval.bind(null, runId, actionId)}>
              <button type="submit" className="button text">End review session</button>
            </form>
          )}
        </section>
      ) : (
        <>
          <ReviewPanel view={result.value} path={path} runId={runId} actionId={actionId} />
          {((evidence?.ok && evidence.value) || result.value.deployment_incident_id ||
            (evidence?.ok === false && evidence.reason === "unavailable")) && (
            <GitHubDeployments evidence={evidence?.ok ? evidence.value : null} unavailable={!evidence?.ok}
              incidentId={result.value.deployment_incident_id} runId={runId} actionId={actionId} />
          )}
        </>
      )}
    </div>
  );
}

function RunActivity({ view, activity, runId, path }: {
  view: ProposalView; activity: InvestigationActivity | null; runId: string; path: string;
}) {
  const { proposal, delivery } = view;
  const incident = view.incident_id ?? view.deployment_incident_id;
  return (
    <div className="standard-page">
      <nav className="breadcrumb" aria-label="Run navigation">
        <Link href="/runs">Agent Runs</Link><span aria-hidden="true">/</span><span>Run activity</span>
      </nav>
      <h1 className="page-title">{incident ? `Run activity for ${incident}` : "Run activity"}</h1>
      <p className="page-subtitle">{view.tenant_id} · {proposal.service_id}{view.environment !== "demo" && ` · ${view.environment}`}</p>
      <section className="panel run-summary run-approval-panel" aria-label="Run outcome">
        <div className="run-summary-heading">
          <div>
            <h2>Roll back {proposal.service_id}</h2>
            <p className="record-id">Run {runId}</p>
            <p className="record-id">Current proposal v{proposal.version}</p>
          </div>
          <RunStatus view={view} expired={Date.parse(proposal.expires_at) <= Date.now()} />
        </div>
        <VersionChange proposal={{ expectedRelease: proposal.expected_release, targetRelease: proposal.rollback_release }} />
        {delivery?.runbook_block && <p role="status">{delivery.runbook_block}</p>}
        {delivery?.outcome === "blocked" && delivery.reason_code &&
          <ReleaseEvidenceBlockDetails reason={delivery.reason_code} canReplace={view.can_replace} />}
        {delivery?.verification && <VerificationDetails verification={delivery.verification} />}
        <div className="inline-actions">
          <Link href={`${path}/investigation`} className="button primary">Open investigation</Link>
          {view.can_replace && <Link href={path} className="button secondary">Review rollback</Link>}
          <a href={`${path}/activity`} className="button secondary">Refresh activity</a>
        </div>
      </section>
      <div className="run-summary">
        <InvestigationTimeline activity={activity} />
      </div>
    </div>
  );
}

function RunInvestigation({ view, evidence, activity, unavailable, releaseEvidence, releaseUnavailable, path, notice, runId, actionId }: {
  view: ProposalView; evidence: RunDeploymentEvidence | null; activity: InvestigationActivity | null; unavailable: boolean;
  releaseEvidence: DeploymentEvidence | null; releaseUnavailable: boolean;
  path: string; notice: string | null; runId: string; actionId: string;
}) {
  const { proposal, delivery, deployment_incident_id: deploymentIncident } = view;
  const incidentId = view.incident_id ?? deploymentIncident;
  const expired = Date.parse(proposal.expires_at) <= Date.now();
  return (
    <div className="investigation-layout run-investigation">
      <div className="investigation-main">
        <nav className="breadcrumb" aria-label="Investigation navigation">
          <Link href="/incidents">Incidents</Link><span aria-hidden="true">/</span><span>{incidentId ?? "Run investigation"}</span>
        </nav>
        <header>
          <h1 className="page-title">{incidentId ? `Investigation ${incidentId}` : "Run investigation"}</h1>
          <p className="muted">{view.tenant_id} · {proposal.service_id}{view.environment !== "demo" && ` · ${view.environment}`}</p>
        </header>
        {notice && <p role="alert">{notice}</p>}
        <ReleaseLedger evidence={releaseEvidence} unavailable={releaseUnavailable} />
        <GitHubDeployments evidence={evidence?.incident_id === deploymentIncident ? evidence : null}
          unavailable={unavailable} incidentId={deploymentIncident}
          runId={runId} actionId={actionId} refreshPath={`${path}/investigation`} />
        <InvestigationTimeline activity={activity} />
      </div>
      <aside className="action-rail" aria-label="Proposed change and verification">
        <section className="action-panel">
          <h2>Proposed change</h2>
          <RunStatus view={view} expired={expired} />
          <h3>Roll back {proposal.service_id}</h3>
          <VersionChange proposal={{ expectedRelease: proposal.expected_release, targetRelease: proposal.rollback_release }} />
          <p className="muted">Isolated simulator · Proposal version {proposal.version}</p>
          <div className="inline-actions">
            <Link href={path} className="button primary">Review rollback</Link>
            <Link href={`${path}/runbook`} prefetch={false} className="button text">Open incident runbook</Link>
            <Link href={`${path}/search`} className="button text">Search incident history</Link>
            <Link href={`${path}/readiness`} className="button text">View saved readiness reports</Link>
            <Link href={`${path}/activity`} className="button text">View run activity</Link>
          </div>
        </section>
        <section className="verification">
          <h2>Verification</h2>
          {delivery?.runbook_block && <p role="status">{delivery.runbook_block}</p>}
          {delivery?.outcome === "blocked" && delivery.reason_code ?
            <ReleaseEvidenceBlockDetails reason={delivery.reason_code} canReplace={view.can_replace} /> :
            delivery?.verification ? <VerificationDetails verification={delivery.verification} /> : (
            <p className="muted">{delivery?.outcome === "blocked" || delivery?.outcome === "invalid_request"
              ? "Execution could not complete." : "Verification follows simulated execution."}</p>
          )}
          <form action={disconnectRunApproval.bind(null, runId, actionId)}>
            <button className="button text" type="submit">End review session</button>
          </form>
        </section>
      </aside>
    </div>
  );
}

function ReleaseLedger({ evidence, unavailable }: { evidence: DeploymentEvidence | null; unavailable: boolean }) {
  if (!evidence && !unavailable) return null;
  return (
    <section className="evidence-section release-ledger" aria-labelledby="release-ledger-heading">
      <h2 id="release-ledger-heading">Release evidence</h2>
      {evidence ? (
        <details>
          <summary className="evidence-row">
            <span className="evidence-item"><IconCode size={25} stroke={1.6} aria-hidden="true" />{evidence.title}</span>
            <span>{evidence.source}</span>
            <span className="evidence-detail">Release record</span>
            <IconChevronRight className="release-ledger-chevron" size={19} aria-hidden="true" />
          </summary>
          <div className="release-ledger-record">
            <p>{evidence.summary}</p>
            <p>{evidence.detail.change}</p>
            <dl className="detail-list">
              <div><dt>Previous release</dt><dd>{evidence.detail.previousRelease}</dd></div>
              <div><dt>Deployed release</dt><dd>{evidence.detail.deployedRelease}</dd></div>
              <div><dt>Recorded</dt><dd><time dateTime={evidence.observedAt}>
                {deadlineFormat.format(new Date(evidence.observedAt))} UTC
              </time></dd></div>
              <div><dt>Source record</dt><dd>{evidence.sourceRecordId}</dd></div>
            </dl>
            <p className="muted">{!/\b(synthetic|demo)\b/i.test(evidence.notice) && evidence.notice}</p>
          </div>
        </details>
      ) : <p className="muted" role="status">The linked release evidence is unavailable. Refresh evidence to try again.</p>}
    </section>
  );
}

const deploymentMessages = {
  queued: "Queued for collection.",
  processing: "Collecting deployment evidence.",
  not_found: "GitHub returned no deployments on this page.",
  rate_limited: "GitHub rate limited the evidence request.",
  source_unavailable: "The deployment source is unavailable.",
  invalid_request: "The deployment evidence request could not be processed.",
};

function GitHubDeployments({ evidence, unavailable, incidentId, runId, actionId, refreshPath }: {
  evidence: RunDeploymentEvidence | null; unavailable: boolean; incidentId?: string | null;
  runId: string; actionId: string; refreshPath?: string;
}) {
  const pending = evidence?.incident_id === incidentId && evidence?.page === 1 &&
    (evidence.outcome === "queued" || evidence.outcome === "processing");
  return (
    <section className="panel run-github-evidence" aria-labelledby="run-github-title">
      <h2 id="run-github-title">GitHub deployments</h2>
      {evidence ? <DeploymentPage evidence={evidence} /> : (
        <p role="status" className="muted">
          {unavailable ? "GitHub deployment evidence is unavailable." : incidentId
            ? "No GitHub deployments have been collected for this incident." : "This proposal has no configured GitHub deployment source."}
        </p>
      )}
      <div className="inline-actions">
        {incidentId && (
          <form action={collectRunDeployments.bind(null, runId, actionId, randomUUID(), Boolean(refreshPath))}>
            <button className="button secondary" type="submit" disabled={pending}>Collect GitHub deployments</button>
          </form>
        )}
        {refreshPath && <a href={refreshPath} className="button text">Refresh evidence</a>}
      </div>
    </section>
  );
}

function VerificationDetails({ verification }: {
  verification: NonNullable<NonNullable<ProposalView["delivery"]>["verification"]>;
}) {
  return (
    <dl className="detail-list">
      <div><dt>Observed release</dt><dd>{verification.observed_release}</dd></div>
      <div><dt>Observed revision</dt><dd>{verification.observed_revision}</dd></div>
      <div><dt>Simulated health</dt><dd>{verification.healthy ? "Healthy" : "Unhealthy"}</dd></div>
    </dl>
  );
}

function DeploymentPage({ evidence }: { evidence: RunDeploymentEvidence }) {
  const { incident_id, repository, github_environment, page, outcome, collected_at, records } = evidence;
  return (
    <>
      <p className="muted">{incident_id} · {repository} · {github_environment} · Page {page}</p>
      {(outcome === "found" || outcome === "not_found") && collected_at && (
        <p className="muted">Collected <time dateTime={collected_at}>{deadlineFormat.format(new Date(collected_at))} UTC</time></p>
      )}
      {outcome === "found" ? (
        <dl className="detail-list">
          {records.map(record => (
            <div key={record.id}>
              <dt>Deployment {record.id}</dt>
              <dd>
                <a href={`https://github.com/${repository}/commit/${record.sha}`} aria-label={`Commit ${record.sha}`}>
                  <code>{record.sha.slice(0, 12)}</code>
                </a>
                <br />
                <time dateTime={record.updated_at}>{deadlineFormat.format(new Date(record.updated_at))} UTC</time>
              </dd>
            </div>
          ))}
        </dl>
      ) : <p role="status">{deploymentMessages[outcome]}</p>}
    </>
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
        <p className="muted">{view.tenant_id}{view.environment !== "demo" && ` · ${view.environment}`} · Isolated simulator</p>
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
        {delivery?.runbook_block && <p role="status">{delivery.runbook_block}</p>}
        {delivery?.outcome === "blocked" && delivery.reason_code &&
          <ReleaseEvidenceBlockDetails reason={delivery.reason_code} canReplace={view.can_replace} />}
        {view.can_replace && (
          <form action={replaceRunProposal.bind(null, runId, actionId, proposal.version, view.fingerprint)}>
            <button className="button primary" type="submit">Publish replacement proposal</button>
          </form>
        )}
        {verification && (
          <>
            <h3>Verification</h3>
            <VerificationDetails verification={verification} />
          </>
        )}
        {!view.decision && (expired ? <p>This proposal has expired.</p> : (
          view.can_decide ? (
            <form action={decideRunApproval.bind(null, runId, actionId, proposal.version, view.fingerprint)}>
              {view.runbook_block ? <p role="status" id="release-approval-status">{view.runbook_block}</p> : view.release_evidence_blocked ? <p role="status" id="release-approval-status">{messages.release_evidence}</p> : (
                <label className="review-checkbox">
                  <input type="checkbox" name="reviewed" required />
                  <span>I reviewed the evidence and this simulated change.</span>
                </label>
              )}
              <div className="inline-actions">
                <button className="button primary" name="decision" value="approved" type="submit"
                  disabled={Boolean(view.runbook_block || view.release_evidence_blocked)}
                  aria-describedby={view.runbook_block || view.release_evidence_blocked ? "release-approval-status" : undefined}>
                  Approve simulated rollback
                </button>
                <button className="button secondary" name="decision" value="rejected" type="submit" formNoValidate>Reject change</button>
              </div>
            </form>
          ) : <p>{messages.forbidden}</p>
        ))}
        <div className="inline-actions">
          <Link className="button secondary" href={`${path}/investigation`}>Open investigation</Link>
          <a className="button secondary" href={path}>Refresh status</a>
          <form action={disconnectRunApproval.bind(null, runId, actionId)}>
            <button className="button text" type="submit">End review session</button>
          </form>
        </div>
      </div>
    </section>
  );
}
