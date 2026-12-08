import { IconCircleCheckFilled, IconClock, IconX } from "@tabler/icons-react";
import type { InvestigationActivity, ReleaseEvidenceFailure } from "@/lib/run-approvals";

const evidenceBlockMessages = {
  release_evidence_unavailable: {
    summary: "The linked release evidence was unavailable at execution.",
    recovery: "Restore the release ledger, then ask the proposer for a new rollback proposal to review.",
  },
  release_evidence_mismatch: {
    summary: "The linked release evidence differed from the proposal at execution.",
    recovery: "Reconcile the ledger with the deployed release, then ask the proposer for a new rollback proposal to review.",
  },
} satisfies Record<ReleaseEvidenceFailure, { summary: string; recovery: string }>;

export function ReleaseEvidenceBlockDetails({ reason, canReplace = false }: {
  reason: ReleaseEvidenceFailure; canReplace?: boolean;
}) {
  const { summary, recovery } = evidenceBlockMessages[reason];
  return (
    <>
      <p>{summary}</p>
      <p className="muted">{canReplace ? "Resolve the ledger issue, then publish a replacement for fresh approval." : recovery}</p>
    </>
  );
}

const titles = {
  collection_requested: "GitHub collection queued",
  deployments_collected: "GitHub deployments collected",
  no_deployments: "GitHub returned no deployments",
  collection_rate_limited: "GitHub collection rate limited",
  collection_unavailable: "GitHub deployment source unavailable",
  collection_invalid: "GitHub collection request invalid",
  approved: "Rollback approved",
  rejected: "Rollback rejected",
  approval_revoked: "Approval revoked",
  rollback_applied: "Simulated rollback applied",
  rollback_blocked: "Rollback delivery blocked",
  rollback_invalid: "Rollback delivery request invalid",
  recovery_verified: "Recovery verification passed",
  recovery_failed: "Recovery verification failed",
} satisfies Record<InvestigationActivity["events"][number]["kind"], string>;

const timestamp = new Intl.DateTimeFormat("en-US", { dateStyle: "medium", timeStyle: "medium", timeZone: "UTC" });

export function InvestigationTimeline({ activity }: { activity: InvestigationActivity | null }) {
  return (
    <section className="activity-section investigation-timeline" aria-labelledby="investigation-activity">
      <h2 id="investigation-activity">Activity</h2>
      {activity?.older_attempts_omitted && <p className="muted">Showing the 10 most recent rollback attempts.</p>}
      {!activity ? <p className="muted" role="status">Activity is unavailable. Refresh the investigation to try again.</p> :
        activity.events.length === 0 ? <p className="muted">No activity recorded yet.</p> : (
          <ol className="activity-list" role="list">
            {activity.events.map(event => {
              const verified = event.kind === "recovery_verified";
              const failed = ["recovery_failed", "rollback_blocked", "rollback_invalid", "collection_rate_limited",
                "collection_unavailable", "collection_invalid"].includes(event.kind);
              const Marker = verified ? IconCircleCheckFilled : failed || event.kind === "rejected" ? IconX : IconClock;
              const context = "page" in event ? `Page ${event.page}` :
                `${event.version < activity.proposal_version ? "Earlier proposal" : "Proposal"} v${event.version} · ${event.release}`;
              const evidenceBlock = event.kind === "rollback_blocked" && event.reason_code
                ? evidenceBlockMessages[event.reason_code] : null;
              return (
                <li key={event.id} className="activity-row">
                  <Marker className={verified ? "success-text" : failed ? "danger-text" : undefined}
                    size={22} stroke={1.55} aria-hidden="true" />
                  <span>
                    <strong>{titles[event.kind]}</strong>
                    <span className="muted activity-detail">
                      <time dateTime={event.occurred_at}>{timestamp.format(new Date(event.occurred_at))} UTC</time>
                      <span aria-hidden="true"> · </span>{context}
                    </span>
                    {evidenceBlock && <span className="activity-detail">{evidenceBlock.summary}</span>}
                  </span>
                </li>
              );
            })}
          </ol>
        )}
    </section>
  );
}
