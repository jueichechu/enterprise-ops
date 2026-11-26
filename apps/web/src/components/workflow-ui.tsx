import { IconArrowRight, IconCircleCheckFilled, IconClock, IconX } from "@tabler/icons-react";
import type { ActionProposal, RunEvent, RunStatus } from "@/contracts/investigation";

export const statusLabels: Record<RunStatus, string> = {
  awaiting_approval: "Awaiting approval",
  applying: "Applying rollback",
  verifying: "Verifying recovery",
  verified: "Recovery verified",
  rejected: "Change rejected",
  execution_failed: "Rollback blocked",
  verification_failed: "Verification failed",
};

export const verificationLabels: Record<RunStatus, string> = {
  awaiting_approval: "Not started — runs after approval",
  applying: "Waiting for the rollback to finish…",
  verifying: "Checking checkout behavior…",
  verified: "Recovery verified in the simulator",
  rejected: "Skipped because the change was rejected",
  execution_failed: "Skipped because the release did not change",
  verification_failed: "Checkout recovery did not pass",
};

const dateFormatter = new Intl.DateTimeFormat("en-US", {
  timeZone: "UTC", month: "short", day: "numeric", year: "numeric",
});

export function formatDate(value: string) {
  return dateFormatter.format(new Date(value));
}

export function StatusLabel({ status, live = false }: { status: RunStatus; live?: boolean }) {
  const awaiting = status === "awaiting_approval";
  const tone = awaiting ? "approval-label" : status === "verified" ? "success" :
    status === "rejected" ? "neutral" : status.endsWith("_failed") ? "danger" : "warning";
  return (
    <span className={"pill " + tone} role={live ? "status" : undefined}>
      {awaiting && <IconClock size={12} stroke={1.8} aria-hidden="true" focusable="false" />}
      {statusLabels[status]}
    </span>
  );
}

export function VersionChange({ proposal }: { proposal: Pick<ActionProposal, "expectedRelease" | "targetRelease"> }) {
  return (
    <div className="version-change">
      <span>{proposal.expectedRelease}</span>
      <IconArrowRight size={24} aria-label="to" />
      <span className="target-version">{proposal.targetRelease}</span>
    </div>
  );
}

export function Activity({ events }: { events: RunEvent[] }) {
  return (
    <ul className="activity-list">
      {events.map(event => {
        const verified = event.kind === "recovery_verified";
        const rejected = event.kind === "rejected";
        const failed = event.kind === "rollback_blocked" || event.kind === "recovery_failed";
        const Marker = verified ? IconCircleCheckFilled : rejected || failed ? IconX : IconClock;
        return (
          <li key={event.sequence} className={"activity-row" + (verified ? " success-text" : failed ? " danger-text" : "")}>
            <Marker size={25} stroke={1.55} aria-hidden="true" />
            <span>
              <time dateTime={event.occurredAt}>{formatDate(event.occurredAt)}</time>
              <span className="activity-dot" aria-hidden="true"> · </span>
              {event.message}
            </span>
          </li>
        );
      })}
    </ul>
  );
}
