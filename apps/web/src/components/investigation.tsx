"use client";

import Link from "next/link";
import {
  IconBook, IconChevronRight, IconCircle, IconCircleCheckFilled, IconCircleDot,
  IconCode, IconFileText, IconLoader2, IconX,
} from "@tabler/icons-react";
import { useId, useState, type KeyboardEvent } from "react";
import type { Evidence } from "@/contracts/investigation";
import { isRunning, type ScenarioState } from "@/lib/simulation";
import { ReviewAction } from "./approval";
import { Dialog } from "./dialog";
import { useWorkspace } from "./workspace";
import { Activity, formatDate, StatusLabel, statusLabels, verificationLabels, VersionChange } from "./workflow-ui";

const evidenceIcons = { deployment: IconCode, logs: IconFileText, runbook: IconBook };

type Detail = { kind: "technical" } | { kind: "evidence"; evidence: Evidence };

function EvidenceLedger({ evidence, inspect }: { evidence: Evidence[]; inspect(item: Evidence): void }) {
  return (
    <section className="evidence-section" aria-labelledby="evidence-heading">
      <h2 id="evidence-heading">Evidence</h2>
      <div className="evidence-table">
        <div className="evidence-head" aria-hidden="true">
          <span>Item</span><span>Source</span><span className="evidence-detail">Details</span><span />
        </div>
        {evidence.map(item => {
          const Icon = evidenceIcons[item.detail.kind];
          return (
            <button key={item.id} type="button" className="evidence-row"
              aria-label={"Open " + item.title} aria-describedby={item.id + "-source"}
              onClick={() => inspect(item)}>
              <span className="evidence-item"><Icon size={25} stroke={1.6} aria-hidden="true" />{item.title}</span>
              <span id={item.id + "-source"}>{item.source}</span>
              <span className="evidence-detail">{item.summary}</span>
              <IconChevronRight size={19} aria-hidden="true" />
            </button>
          );
        })}
      </div>
    </section>
  );
}

function EvidenceDetail({ evidence, scenario, dismiss }: { evidence: Evidence; scenario: ScenarioState; dismiss(): void }) {
  const { customer, incident } = scenario.fixture.investigation;
  const { detail } = evidence;
  const Icon = evidenceIcons[detail.kind];
  return (
    <div className="dialog-body">
      <div className="source-line">
        <Icon size={23} aria-hidden="true" /><span>{evidence.source}</span>
        <span className="pill neutral">
          {detail.kind === "deployment" && scenario.fixture.deploymentEvidenceSource === "service"
            ? "Synthetic service record" : "Example evidence"}
        </span>
      </div>
      <p className="muted">Source record for {customer.name}, linked to this investigation.</p>
      <dl className="detail-list">
        <div><dt>Service</dt><dd>{incident.service}</dd></div>
        <div><dt>Environment</dt><dd>Isolated simulator</dd></div>
        <div><dt>Recorded</dt><dd><time dateTime={evidence.observedAt}>{formatDate(evidence.observedAt)}</time></dd></div>
        <div><dt>Source record</dt><dd>{evidence.sourceRecordId}</dd></div>
      </dl>
      {detail.kind === "deployment" && <>
        <h3>Relevant change</h3>
        <blockquote>{detail.change}</blockquote>
        <dl className="detail-list">
          <div><dt>Previous release</dt><dd>{detail.previousRelease}</dd></div>
          <div><dt>Deployed release</dt><dd>{detail.deployedRelease}</dd></div>
        </dl>
      </>}
      {detail.kind === "logs" && <>
        <h3>Observed error pattern</h3>
        <pre className="code-block">{detail.lines.join("\n")}</pre>
      </>}
      {detail.kind === "runbook" && <>
        <h3>Rollback procedure</h3>
        <ol className="procedure">{detail.steps.map(step => <li key={step}>{step}</li>)}</ol>
      </>}
      <p className="inline-note">{evidence.notice}</p>
      <div className="dialog-actions">
        <button type="button" className="button secondary" onClick={dismiss}>Back to investigation</button>
      </div>
    </div>
  );
}

const technicalViews = ["Timeline", "State", "Sources"] as const;

function TechnicalDetails({ scenario, inspect, dismiss }: {
  scenario: ScenarioState;
  inspect(evidence: Evidence): void;
  dismiss(): void;
}) {
  const { demo } = useWorkspace();
  const [tab, setTab] = useState<(typeof technicalViews)[number]>("Timeline");
  const prefix = useId();
  const { customer, incident, run, evidence, schemaVersion } = scenario.fixture.investigation;

  function handleArrows(event: KeyboardEvent<HTMLDivElement>) {
    const index = technicalViews.indexOf(tab);
    const count = technicalViews.length;
    const next = {
      ArrowLeft: (index + count - 1) % count,
      ArrowRight: (index + 1) % count,
      Home: 0,
      End: count - 1,
    }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    setTab(technicalViews[next]);
    event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]')[next].focus();
  }

  return (
    <div className="dialog-body">
      <div className="technical-intro">
        <span className="pill neutral">Synthetic run</span>
        <p className="muted">{run.id} · {customer.name}</p>
      </div>
      <div className="tabs" role="tablist" aria-label="Technical views" onKeyDown={handleArrows}>
        {technicalViews.map(view => (
          <button key={view} type="button" role="tab" id={prefix + "-tab-" + view}
            aria-controls={prefix + "-panel-" + view} aria-selected={tab === view} tabIndex={tab === view ? 0 : -1}
            className={tab === view ? "selected" : undefined} onClick={() => setTab(view)}>{view}</button>
        ))}
      </div>
      <div id={prefix + "-panel-Timeline"} role="tabpanel" aria-labelledby={prefix + "-tab-Timeline"}
        tabIndex={0} hidden={tab !== "Timeline"}>
        <Activity events={scenario.events} />
      </div>
      <div id={prefix + "-panel-State"} role="tabpanel" aria-labelledby={prefix + "-tab-State"}
        tabIndex={0} hidden={tab !== "State"}>
        <pre className="code-block">{JSON.stringify({
          schemaVersion,
          customerId: customer.id,
          incidentId: incident.id,
          runId: run.id,
          status: scenario.status,
          activeRelease: scenario.activeRelease,
          approval: scenario.approval,
        }, null, 2)}</pre>
        <p className="muted">{demo ? "Server simulation · 0 model tokens · $0 inference" : "Usage and latency · Not measured"}</p>
      </div>
      <div id={prefix + "-panel-Sources"} role="tabpanel" aria-labelledby={prefix + "-tab-Sources"} hidden={tab !== "Sources"}>
        <div className="technical-sources">
          {evidence.map(item => {
            const Icon = evidenceIcons[item.detail.kind];
            return (
              <button key={item.id} type="button" onClick={() => inspect(item)}>
                <Icon size={24} aria-hidden="true" />
                <span><strong>{item.title}</strong><small>{item.source} · Synthetic source record</small></span>
                <IconChevronRight size={18} aria-hidden="true" />
              </button>
            );
          })}
        </div>
      </div>
      <div className="dialog-actions">
        <Link className="button secondary" href="/runs" onNavigate={dismiss}>View Agent Runs</Link>
        <button type="button" className="button primary" onClick={dismiss}>Back to investigation</button>
      </div>
    </div>
  );
}

function WorkflowProgress({ scenario }: { scenario: ScenarioState }) {
  const { approval, status } = scenario;
  const approved = approval?.decision === "approved";
  const verified = status === "verified";
  const rejected = status === "rejected";
  const failed = status === "execution_failed" || status === "verification_failed";
  const ResultIcon = verified ? IconCircleCheckFilled : isRunning(status) ? IconLoader2 : failed ? IconX : IconCircle;
  return (
    <ol className="progress-steps" aria-label="Workflow progress">
      <li className="progress-line" aria-hidden="true"><span /><span className={verified ? "done" : undefined} /></li>
      <li className="progress-step complete">
        <IconCircleCheckFilled size={34} aria-hidden="true" /><span>Investigated</span>
      </li>
      <li className={"progress-step " + (approved ? "complete" : "current")} aria-current={status === "awaiting_approval" ? "step" : undefined}>
        {approved ? <IconCircleCheckFilled size={34} aria-hidden="true" /> : <IconCircleDot size={34} aria-hidden="true" />}
        <span>{approved ? "Change approved" : rejected ? "Change rejected" : "Awaiting approval"}</span>
      </li>
      <li className={"progress-step " + (verified ? "complete" : "pending")} aria-current={isRunning(status) ? "step" : undefined}>
        <ResultIcon className={isRunning(status) ? "spin" : failed ? "danger-text" : undefined}
          size={34} aria-hidden="true" />
        <span>{verified || failed ? statusLabels[status] : rejected ? "Verification skipped" : "Verify recovery"}</span>
      </li>
    </ol>
  );
}

function ChangeAndVerification({ scenario }: { scenario: ScenarioState }) {
  const { proposal } = scenario.fixture.investigation;
  const { status, activeRelease } = scenario;
  const awaiting = status === "awaiting_approval";
  const verified = status === "verified";
  const rejected = status === "rejected";
  const heading = verified ? "Completed change" : rejected ? "Rejected change" : awaiting ? "Proposed change" : "Approved change";

  return (
    <aside className="action-rail" aria-label="Change and verification">
      <div className="action-panel">
        <h2>{heading}</h2>
        <h3>Roll back {proposal.target.service}</h3>
        <VersionChange proposal={proposal} />
        <p className="environment">Environment: Isolated simulator</p>
        <p className="action-description">{proposal.expectedEffect}</p>
        <div className="action-bottom">
          <p>{awaiting ? "Requires current release " + proposal.expectedRelease : "Current release is " + activeRelease}</p>
          <ReviewAction resetOnOutcome />
          <p className="approval-hint">
            {awaiting ? "Approval required before execution" : verified ? "Executed in this simulator" :
              rejected ? "Release unchanged in the simulator" : "Approved for this simulator"}
          </p>
        </div>
      </div>
      <section className="verification">
        <h2>Verification</h2>
        <p className={verified ? "success-text" : undefined}>
          {verified && <IconCircleCheckFilled size={21} aria-hidden="true" />}
          {verificationLabels[status]}
        </p>
      </section>
    </aside>
  );
}

export function InvestigationPage() {
  const { scenario } = useWorkspace();
  return <Investigation key={scenario.fixture.investigation.customer.id} scenario={scenario} />;
}

function Investigation({ scenario }: { scenario: ScenarioState }) {
  const [detail, setDetail] = useState<Detail | null>(null);
  const { incident, evidence } = scenario.fixture.investigation;
  const verified = scenario.status === "verified";
  const technical = detail?.kind === "technical";
  const detailTitle = detail?.kind === "evidence" ? detail.evidence.title : "Investigation details";

  const inspect = (item: Evidence) => setDetail({ kind: "evidence", evidence: item });
  const dismiss = () => setDetail(null);

  return (
    <div className="investigation-layout">
      <article className="investigation-main">
        <nav className="breadcrumb" aria-label="Breadcrumb">
          <Link href="/incidents">Incidents</Link><span aria-hidden="true">/</span><span>{incident.id}</span>
        </nav>
        <div className="incident-title-row">
          <h1>{incident.title}</h1>
          <button type="button" className="button secondary technical-button" onClick={() => setDetail({ kind: "technical" })}>
            Technical details
          </button>
        </div>
        <div className="incident-meta">
          <StatusLabel status={scenario.status} live /><span className="meta-divider" aria-hidden="true" /><span>{incident.service}</span>
        </div>
        <p className="incident-impact">{incident.impact}</p>
        <section className="finding-section">
          <h2>Current finding</h2>
          <h3>{verified ? "The previous release restored checkout behavior." : incident.finding}</h3>
          <p>{verified ? "The isolated simulator is running " + scenario.activeRelease + ". Recovery checks passed." :
            scenario.fixture.deploymentEvidenceSource === "unavailable" ? "The sample finding awaits a deployment record." : incident.rationale}</p>
        </section>
        <EvidenceLedger evidence={evidence} inspect={inspect} />
        {scenario.fixture.deploymentEvidenceSource === "unavailable" && (
          <p className="inline-note" role="status">Deployment evidence unavailable. The other evidence rows are synthetic examples.</p>
        )}
        <WorkflowProgress scenario={scenario} />
        <section className="activity-section">
          <h2>Activity</h2>
          <Activity events={scenario.events} />
        </section>
      </article>
      <ChangeAndVerification scenario={scenario} />
      <Dialog open={detail !== null} title={detailTitle} onDismiss={dismiss} wide={technical}>
        {technical && <TechnicalDetails scenario={scenario} inspect={inspect} dismiss={dismiss} />}
        {detail?.kind === "evidence" && <EvidenceDetail evidence={detail.evidence} scenario={scenario} dismiss={dismiss} />}
      </Dialog>
    </div>
  );
}
