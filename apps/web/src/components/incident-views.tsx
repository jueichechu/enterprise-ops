"use client";

import Link from "next/link";
import { IconChevronRight, IconSearch } from "@tabler/icons-react";
import { useState, type ReactNode } from "react";
import { useWorkspace } from "./workspace";
import { Activity, formatDate, StatusLabel, statusLabels } from "./workflow-ui";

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
      {children && <h2>Sample incident</h2>}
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
          <Link className="incident-list-row" href="/">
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
      <p className="subtle-note">Showing the synthetic incident for {customer.name}.</p>
    </div>
  );
}

export function RunHistory({ children }: { children?: ReactNode }) {
  const { scenario } = useWorkspace();
  const { incident, run, customer } = scenario.fixture.investigation;

  return (
    <div className="standard-page">
      <h1 className="page-title">Agent Runs</h1>
      <p className="page-subtitle">Follow investigations from evidence through approval and verification.</p>
      {children}
      {children && <h2>Sample run</h2>}
      <section className="panel run-summary">
        <div className="run-summary-heading">
          <div>
            <p className="record-id">{run.id} · {customer.name}</p>
            <h2>{incident.title}</h2>
          </div>
          <StatusLabel status={scenario.status} live />
        </div>
        <p className="muted">Synthetic run · Usage and latency not measured</p>
        <Activity events={scenario.events} />
        <div className="inline-actions">
          <Link className="button secondary" href="/">View investigation</Link>
        </div>
      </section>
    </div>
  );
}
