import type { SavedReadinessReport } from "@/lib/run-approvals";

function checkLabel(check: string) {
  const [logical, column] = check.split(" (");
  const label = logical.replaceAll("_", " ");
  return column ? `${label} (${column}` : label;
}

export function ReadinessReport({ report }: { report: Pick<SavedReadinessReport, "checks" | "schema_ready" | "table" | "etag" | "observed_at"> }) {
  const failed = report.checks.filter(check => !check.passed);
  return <>
      <h2>{failed.length ? "Schema changes needed" : "Schema ready for integration"}</h2>
      <p>{report.checks.length - failed.length} of {report.checks.length} schema checks passed.</p>
      {failed.length > 0 && <section>
        <h3>Required fixes</h3>
        <ul>{failed.map(check => <li key={check.check}>{check.remediation}</li>)}</ul>
      </section>}
      <section>
        <h3>Schema checks</h3>
        {report.checks.map(check => <details key={check.check} className="readiness-check">
          <summary>{check.passed ? "Passed" : "Needs attention"} · {checkLabel(check.check)}</summary>
          <p>Expected <code>{check.expected}</code>. Observed <code>{check.observed ?? "missing"}</code>.</p>
        </details>)}
      </section>
      <details className="readiness-check">
        <summary>Source evidence</summary>
        <p><code>{[report.table.projectId, report.table.datasetId, report.table.tableId].join(".")}</code></p>
        <p>Metadata version <code>{report.etag}</code> · Assessed <time dateTime={report.observed_at}>{new Date(report.observed_at).toISOString().slice(0, 19).replace("T", " ")}</time> UTC</p>
      </details>
  </>;
}
