"use client";

import { useWorkspace } from "@/components/workspace";
import { ReadinessReport } from "@/components/readiness-report";
import reports from "./sample-reports.json";

export default function ReadinessPage() {
  const { scenario } = useWorkspace();
  const { customer } = scenario.fixture.investigation;
  const report = reports.find(item => item.tenant === customer.id);
  if (!report) return <div className="standard-page"><h1>Data Readiness</h1><p>No assessment is available for {customer.name}.</p></div>;

  return (
    <div className="standard-page">
      <h1 className="page-title">Data Readiness</h1>
      <p className="page-subtitle">Recorded synthetic schema assessment for {customer.name}.</p>
      <ReadinessReport report={report} />
    </div>
  );
}
