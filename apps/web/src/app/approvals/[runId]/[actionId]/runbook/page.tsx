import Link from "next/link";
import { cookies } from "next/headers";
import { notFound } from "next/navigation";
import { approvalCookie, approvalPath, readInvestigationRunbook } from "@/lib/run-approvals";

export default async function RunbookPage({ params }: { params: Promise<{ runId: string; actionId: string }> }) {
  const { runId, actionId } = await params;
  const path = approvalPath(runId, actionId);
  if (!path) notFound();
  const result = await readInvestigationRunbook(runId, actionId, (await cookies()).get(approvalCookie)?.value);
  const book = result.ok ? result.value : null;
  const reasons = {
    session: "Open the assigned investigation to start a review session.",
    stale: "The source changed during retrieval. Refresh to read the current version.",
    missing: "The investigation or its configured runbook is unavailable.",
  };
  return <div className="standard-page">
    <Link href={`${path}/investigation`}>Run investigation</Link>
    <h1 className="page-title">Incident runbook</h1>
    {book ? <>
      <p>{book.incident_id} · {book.origin === "synthetic" ? "Synthetic runbook" : "Cloud Storage runbook"}</p>
      <pre className="runbook-content">{book.evidence.text}</pre>
      <details className="readiness-check">
        <summary>Source evidence</summary>
        <p><code>{book.evidence.version.bucket}/{book.evidence.version.name}</code></p>
        <p>Generation {book.evidence.version.generation} · Metadata version {book.evidence.version.metageneration}</p>
        <p>Updated <time>{book.evidence.version.updated}</time></p>
        <p>SHA-256 <code>{book.evidence.sha256}</code></p>
      </details>
    </> : <p role="status">{result.ok ? "No runbook is configured for this investigation."
      : reasons[result.reason as keyof typeof reasons] ?? "The runbook could not be retrieved."}</p>}
  </div>;
}
