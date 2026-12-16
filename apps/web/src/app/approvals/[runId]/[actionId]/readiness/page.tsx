import Link from "next/link";
import { cookies } from "next/headers";
import { notFound } from "next/navigation";
import { ReadinessReport } from "@/features/readiness/readiness-report";
import { approvalCookie, approvalPath, readRunReadiness } from "@/lib/run-approvals";

export default async function SavedReadiness({ params }: { params: Promise<{ runId: string; actionId: string }> }) {
  const { runId, actionId } = await params;
  const path = approvalPath(runId, actionId);
  if (!path) notFound();
  const token = (await cookies()).get(approvalCookie)?.value;
  const result = await readRunReadiness(runId, actionId, token);
  return <div className="standard-page">
    <Link href={`${path}/investigation`}>Run investigation</Link>
    <h1 className="page-title">Saved readiness reports</h1>
    {!result.ok ? <p role="status">{result.reason === "session" ? "Open the assigned investigation to start a review session."
      : "The readiness reports are unavailable for this investigation."}</p>
      : result.value.length === 0 ? <p>No readiness assessment has been saved for this investigation.</p>
      : result.value.map((report, index) => {
        const content = <>
        <p>{{ live: "Live metadata", synthetic: "Recorded metadata", sqlserver: "SQL Server assessment" }[report.source]} · {report.tenant}{report.environment !== "demo" && ` · ${report.environment}`}</p>
        <ReadinessReport report={report} />
        </>;
        return index === 0 ? <section key={index}>{content}</section> : <details key={index} className="readiness-check">
          <summary>Previous assessment · {report.observed_at.slice(0, 19).replace("T", " ")} UTC</summary>
          {content}
        </details>;
      })}
  </div>;
}
