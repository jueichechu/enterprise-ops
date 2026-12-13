"use client";

import Link from "next/link";
import { IconLoader2, IconLock, IconShieldCheck } from "@tabler/icons-react";
import { useState } from "react";
import type { Approval } from "@/contracts/investigation";
import { hasProposalEvidence, isRunning } from "@/lib/simulation";
import { Dialog } from "./dialog";
import { useWorkspace } from "./workspace";
import { StatusLabel, statusLabels, VersionChange } from "./workflow-ui";

export function ReviewAction({ resetOnOutcome = false }: { resetOnOutcome?: boolean }) {
  const { scenario, recordDecision, resetScenario, demo, busy: saving, error } = useWorkspace();
  const [open, setOpen] = useState(false);
  const [reviewed, setReviewed] = useState(false);
  const { status, activeRelease } = scenario;
  const { customer, incident, proposal } = scenario.fixture.investigation;
  const ready = status === "awaiting_approval";
  const evidenceMissing = ready && !hasProposalEvidence(scenario.fixture);
  const busy = isRunning(status);
  const className = "button primary" + (resetOnOutcome ? " action-button" : "");

  function handleAction() {
    if (ready) {
      setReviewed(false);
      setOpen(true);
    } else {
      resetScenario();
    }
  }

  function decide(decision: Approval["decision"]) {
    recordDecision(decision, reviewed);
    setOpen(false);
  }

  if (!resetOnOutcome && !ready && !busy) return <Link className={className} href="/incidents/investigation">View outcome</Link>;
  return (
    <>
      <button type="button" className={className} disabled={busy || evidenceMissing || saving || !!error} onClick={handleAction}>
        {busy && <IconLoader2 className="spin" size={18} aria-hidden="true" />}
        {busy ? statusLabels[status] : ready ? "Review rollback" : "Reset scenario"}
      </button>
      {evidenceMissing && <p className="muted">Review requires the deployment evidence. Reload after the service is available.</p>}
      <Dialog open={open && ready && !evidenceMissing} title="Review proposed rollback" onDismiss={() => setOpen(false)}>
        <div className="dialog-body">
          <span className="pill approval-label">
            <IconLock size={12} stroke={1.8} aria-hidden="true" focusable="false" />
            Approval required
          </span>
          <h3 className="dialog-lead">Roll back {proposal.target.service} to {proposal.targetRelease}</h3>
          <p className="muted">This change runs in {demo ? "your isolated session" : "the browser simulator"}.</p>
          <dl className="detail-list">
            <div><dt>Customer</dt><dd>{customer.name}</dd></div>
            <div><dt>Incident</dt><dd>{incident.id}</dd></div>
            <div><dt>Current release</dt><dd>{activeRelease}</dd></div>
            <div><dt>Proposed release</dt><dd>{proposal.targetRelease}</dd></div>
          </dl>
          <div className="approval-rule">
            <IconShieldCheck size={23} aria-hidden="true" />
            <div>
              <strong>Before execution</strong>
              <p>The current release must still be {proposal.expectedRelease}. This approval applies only to this proposed rollback.</p>
            </div>
          </div>
          <h3>After execution</h3>
          <p>{proposal.verification}</p>
          <label className="review-checkbox">
            <input type="checkbox" name="reviewed" checked={reviewed} onChange={event => setReviewed(event.target.checked)} />
            <span>I reviewed the evidence and this simulated change.</span>
          </label>
          <div className="dialog-actions">
            <button type="button" className="button text danger-text" onClick={() => decide("rejected")}>Reject change</button>
            <button type="button" className="button secondary" onClick={() => setOpen(false)}>Cancel</button>
            <button type="button" className="button primary" disabled={!reviewed || !ready} onClick={() => decide("approved")}>
              Approve simulated rollback
            </button>
          </div>
        </div>
      </Dialog>
    </>
  );
}

export function ApprovalPage() {
  const { scenario } = useWorkspace();
  return <ApprovalSummary key={scenario.fixture.investigation.customer.id} />;
}

function ApprovalSummary() {
  const { scenario } = useWorkspace();
  const { incident, customer, proposal } = scenario.fixture.investigation;
  return (
    <div className="standard-page">
      <h1 className="page-title">Approvals</h1>
      <p className="page-subtitle">Review the exact change, its evidence, and its preconditions before execution.</p>
      <section className="approval-summary panel">
        <div>
          <StatusLabel status={scenario.status} live />
          <h2>Roll back {proposal.target.service}</h2>
          <p className="muted">{incident.id} · {customer.name} · Isolated simulator</p>
          <VersionChange proposal={proposal} />
        </div>
        <div>
          <p>{proposal.expectedEffect}</p>
          <p className="muted">Current release is {scenario.activeRelease}</p>
          <div className="inline-actions">
            <ReviewAction />
            <Link className="button secondary" href="/incidents/investigation">View investigation</Link>
          </div>
        </div>
      </section>
    </div>
  );
}
