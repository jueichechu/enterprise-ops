"use client";

import Link from "next/link";
import { IconChevronRight, IconSearch } from "@tabler/icons-react";
import { useState, type ReactNode } from "react";
import recordings from "@/app/runs/recorded-decisions.json";
import { useWorkspace } from "@/components/workspace";
import { Activity, formatDate, StatusLabel, statusLabels } from "@/components/workflow-ui";

export function IncidentQueue({ children }: { children?: ReactNode }) {
  const { scenario } = useWorkspace();
  const { incident, run, customer } = scenario.fixture.investigation;
  const investigationDate = run.events[0]?.occurredAt;
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("all");
  const matchesText = [incident.id, incident.title, incident.service].join(" ").toLowerCase().includes(query.trim().toLowerCase());
  const matchesStatus = status === "all" || status === scenario.status;

  return (
    <div className="standard-page">
      <h1 className="page-title">Incidents</h1>
      <p className="page-subtitle">Investigate service issues and follow each decision through to verification.</p>
      {children}
      {children && <h2>Workspace incident</h2>}
      <div className="toolbar">
        <label className="search-input">
          <IconSearch size={20} aria-hidden="true" />
          <input type="search" name="incident-search" placeholder="Search incidents" aria-label="Search incidents"
            value={query} onChange={event => setQuery(event.target.value)} />
        </label>
        <select name="incident-status" aria-label="Filter incidents by status" value={status}
          onChange={event => setStatus(event.target.value)}>
          <option value="all">All statuses</option>
          {Object.entries(statusLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </div>
      {matchesText && matchesStatus ? (
        <div className="incident-list">
          <div className="list-head" aria-hidden="true"><span>Incident</span><span>Service</span><span>Status</span></div>
          <Link className="incident-list-row" href="/incidents/investigation">
            <span>
              <span className="record-id">{incident.id}</span>
              <strong>{incident.title}</strong>
              {investigationDate && <small>Release investigation · {formatDate(investigationDate)}</small>}
            </span>
            <span>{incident.service}</span>
            <StatusLabel status={scenario.status} />
            <IconChevronRight size={20} aria-hidden="true" />
          </Link>
        </div>
      ) : (
        <div className="empty-state">
          <IconSearch size={32} aria-hidden="true" />
          <h2>No matching incidents</h2>
          <p>Try a different search or status.</p>
          <button type="button" className="button secondary" onClick={() => { setQuery(""); setStatus("all"); }}>
            Clear filters
          </button>
        </div>
      )}
      <p className="subtle-note">Showing incidents for {customer.name}.</p>
    </div>
  );
}

export function RunHistory({ children }: { children?: ReactNode }) {
  const { scenario, demo } = useWorkspace();
  const { incident, run, customer } = scenario.fixture.investigation;

  return (
    <div className="standard-page">
      <h1 className="page-title">Agent Runs</h1>
      <p className="page-subtitle">Follow investigations from evidence through approval and verification.</p>
      {demo && <RecordedRun key={`recording-${customer.id}`} resolved={customer.id === "northstar-commerce"} customer={customer.name} />}
      <DecisionReplay key={`decisions-${customer.id}`} tenant={customer.id} />
      {children}
      {(children || demo) && <h2>{demo ? "Your simulation" : "Workspace run"}</h2>}
      <section className="panel run-summary">
        <div className="run-summary-heading">
          <div>
            <p className="record-id">{run.id} · {customer.name}</p>
            <h2>{incident.title}</h2>
          </div>
          <StatusLabel status={scenario.status} live />
        </div>
        <p className="muted">{demo ? "Deterministic simulator · No model calls" : "Incident run · Usage and latency not measured"}</p>
        <Activity events={scenario.events} />
        <div className="inline-actions">
          <Link className="button secondary" href="/incidents/investigation">View investigation</Link>
        </div>
      </section>
    </div>
  );
}

// Public projection of the December 12 private rehearsal, revision 4582991.
function RecordedRun({ resolved, customer }: { resolved: boolean; customer: string }) {
  const [step, setStep] = useState(0);
  const steps = [
    "Vertex AI selected read_release. The specialist checked the assigned deployment through MCP.",
    resolved ? "The reviewer approved a simulated rollback from v2.8.1 to v2.8.0." :
      "The assigned runbook was missing or had changed. The workflow stopped before approval.",
    resolved ? "Recovery checks passed. A restart preserved the verified result." :
      "The incident was escalated for manual review.",
  ];
  return <section className="panel demo-replay" aria-label="Recorded incident">
    <p className="record-id">Recorded run · Dec 12, 2026 · Private Cloud Run</p>
    <h2>{customer} · {resolved ? "Verified recovery" : "Safe escalation"}</h2>
    <ol aria-live="polite">{steps.slice(0, step + 1).map(text => <li key={text}>{text}</li>)}</ol>
    <button type="button" className="button secondary" onClick={() => setStep((step + 1) % steps.length)}>
      {step === 2 ? "Replay from start" : "Next step"}
    </button>
    <details className="readiness-check">
      <summary>Technical details</summary>
      <p>LangGraph specialist · Gemini 3.1 Flash-Lite</p>
      <p>Across both recorded incidents, two tool selections used 179 input and 22 output tokens.
        Per-incident timing and cost were not recorded.</p>
      <p>Separate summary benchmark · Dec 13, 2026</p>
      <p>Five requests used 482 tokens at baseline and 261 with compact prompts and two Redis hits.
        Estimated inference cost fell from $0.00032425 to $0.00019650.
        Median request time rose from 831 ms to 978 ms.</p>
    </details>
  </section>;
}

function DecisionReplay({ tenant }: { tenant: string }) {
  const run = recordings.find(item => item.tenant === tenant);
  if (!run) return null;
  return <details className="panel decision-replay">
    <summary>Bounded ReAct investigation · {run.steps.length} {run.steps.length === 1 ? "decision" : "decisions"}</summary>
    <p className="muted">Recorded local run · {run.provider} · Dec 15, 2026<br />
      {run.model} · {run.tokens_by_step.reduce((sum, count) => sum + count, 0)} tokens</p>
    <ol>
      {run.steps.map((step, index) => <li key={step.action}>
        <code>{step.action}</code>
        <span>{step.action === "escalate" ? "Manual review requested." :
          step.action === "request_review" ? "Evidence checks passed. A human decision was required." :
          !step.verified ? "The runbook version changed. The investigation stopped before approval." :
          step.action === "read_history" ? `Found ${step.matches} matching records for the next decision.` :
          step.action === "read_release" ? "The deployment matched the proposed change." :
          "The assigned runbook version was verified."}</span>
        <small className="muted">{run.tokens_by_step[index]} tokens</small>
      </li>)}
    </ol>
    <strong>{run.outcome === "resolved" ? "Recovery verified after approval" : "Escalated for manual review"}</strong>
  </details>;
}
