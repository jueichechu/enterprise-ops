"use client";

import { useWorkspace } from "@/components/workspace";
import { ReadinessReport } from "@/components/readiness-report";
import reports from "./sample-reports.json";

export default function ReadinessPage() {
  const { scenario, demo, report: current, busy, error, check } = useWorkspace();
  const { customer } = scenario.fixture.investigation;
  const report = reports.find(item => item.tenant === customer.id);
  if (!report) return <div className="standard-page"><h1>Data Readiness</h1><p>No assessment is available for {customer.name}.</p></div>;

  return (
    <div className="standard-page">
      <h1 className="page-title">Data Readiness</h1>
      {demo && <>
        <p className="page-subtitle">Validate {customer.name}’s sample schema and check synthetic rows for freshness and key quality.</p>
        <button className="button primary" disabled={busy || !!error} onClick={check}>
          {current ? "Run checks again" : "Run readiness checks"}
        </button>
      </>}
      <div aria-live="polite">
        <p className="page-subtitle">{current ? "Live run · Synthetic customer data" :
          "Recorded run · Dec 10, 2026 · Synthetic schema"} · {customer.name}</p>
        <ReadinessReport report={current ?? report} />
      </div>
    </div>
  );
}
