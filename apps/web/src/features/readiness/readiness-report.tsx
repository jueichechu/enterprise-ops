import { StateMark } from "@/components/workflow-ui";
import type { SavedReadinessReport } from "@/lib/run-approvals";

function checkLabel(check: string) {
  const [logical, column] = check.split(" (");
  const label = logical.replaceAll("_", " ");
  return column ? `${label} (${column}` : label;
}

const freshnessLabels: Record<string, string> = {
  current: "Current", stale: "Stale", future: "Timestamp is in the future",
  no_recent_rows: "No timestamp in the lookback window", incompatible: "Timestamp mapping needs repair",
  unchecked: "Not measured",
};

export function ReadinessReport({ report }: { report: Pick<SavedReadinessReport, "checks" | "schema_ready" | "table" | "etag" | "observed_at" | "freshness" | "key_quality" | "review"> }) {
  const failed = report.checks.filter(check => !check.passed);
  return <>
      {report.review && <section>
        <h2>{{ ready: "Ready for integration", blocked: "Integration blocked", incomplete: "Assessment incomplete" }[report.review.status]}</h2>
        {report.review.actions.length > 0 && <ul>{report.review.actions.map(item =>
          <li key={item.check}><strong>{checkLabel(item.check)}</strong> · {item.action}</li>)}</ul>}
      </section>}
      <h2>{failed.length ? "Schema changes needed" : "Schema contract passed"}</h2>
      <p>{report.checks.length - failed.length} of {report.checks.length} schema checks passed.</p>
      {!report.review && failed.length > 0 && <section>
        <h3>Required fixes</h3>
        <ul>{failed.map(check => <li key={check.check}>{check.remediation}</li>)}</ul>
      </section>}
      <section>
        <h3>Schema checks</h3>
        {[...failed, ...report.checks.filter(c => c.passed)].map(check => <details key={check.check} className="readiness-check">
          <summary><StateMark tone={check.passed ? "success" : "blocked"}>{check.passed ? "Passed" : "Failed"}</StateMark> · {checkLabel(check.check)}</summary>
          <p>Expected <code>{check.expected}</code>. Observed <code>{check.observed ?? "missing"}</code>.</p>
        </details>)}
      </section>
      {report.freshness && <section>
        <h3>Row freshness</h3>
        <p><strong>{freshnessLabels[report.freshness.status] ?? "Unknown"}</strong> · <code>{report.freshness.column}</code></p>
        {report.freshness.status === "stale" && <p>Check the latest ingestion run for a delay.</p>}
        {report.freshness.status === "future" && <p>Verify the source clock and timestamp conversion.</p>}
        {report.freshness.status === "no_recent_rows" && <p>Check ingestion and timestamp coverage for the assessed window.</p>}
        <p>Maximum age {report.freshness.max_age_minutes} minutes.</p>
        {report.freshness.latest_at && <p>Latest row <time>{report.freshness.latest_at}</time></p>}
        {report.freshness.query_job && <p>Query <code>{report.freshness.query_job}</code> · {report.freshness.bytes_processed} bytes processed</p>}
        {report.freshness.checked_at && <p>Checked <time>{report.freshness.checked_at}</time></p>}
      </section>}
      {report.key_quality && <section>
        <h3>Key quality · <code>{report.key_quality.column}</code></h3>
        {report.key_quality.counts ? <>
          <p>Rows in window: {report.key_quality.counts.rows} · Missing keys: {report.key_quality.counts.missing} · Duplicate rows: {report.key_quality.counts.duplicates}</p>
          {report.key_quality.status === "defects" && <p>Repair missing keys and reconcile repeated keys before importing these rows.</p>}
          {report.key_quality.status === "empty_window" && <p>Key quality is unknown until rows arrive.</p>}
        </> : <p>{report.key_quality.status === "incompatible" ? "Repair the column mappings to measure key quality." : "Key quality has not been measured."}</p>}
      </section>}
      <details className="readiness-check">
        <summary>Source evidence</summary>
        <p><code>{"database" in report.table ? [report.table.database, report.table.owner, report.table.name].join(".")
          : [report.table.projectId, report.table.datasetId, report.table.tableId].join(".")}</code></p>
        <p>Metadata version <code>{report.etag}</code> · Assessed <time dateTime={report.observed_at}>{new Date(report.observed_at).toISOString().slice(0, 19).replace("T", " ")}</time> UTC</p>
      </details>
  </>;
}
