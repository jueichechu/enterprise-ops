import Link from "next/link";
import { cookies } from "next/headers";
import { notFound } from "next/navigation";
import { approvalCookie, approvalPath, searchInvestigation } from "@/lib/run-approvals";

export default async function IncidentSearch({ params, searchParams }: {
  params: Promise<{ runId: string; actionId: string }>;
  searchParams: Promise<{ q?: string | string[]; method?: string | string[] }>;
}) {
  const { runId, actionId } = await params;
  const path = approvalPath(runId, actionId);
  if (!path) notFound();
  const { q, method } = await searchParams;
  const vectorEnabled = process.env.ENTERPRISEOPS_VECTOR_SEARCH === "1";
  const selected = method === "answer" ? "answer" : vectorEnabled && method === "vector" ? "vector" : "lexical";
  const query = typeof q === "string" ? q.trim() : "";
  const token = (await cookies()).get(approvalCookie)?.value;
  const result = token && query && query.length <= 300 ? await searchInvestigation(runId, actionId, query, token, selected) : null;
  return <main className="standard-page">
    <Link href={`${path}/investigation`}>Run investigation</Link>
    <h1 className="page-title">Search incident history</h1>
    {!token ? <p role="status">Open the assigned investigation to start a review session.</p> : <>
      <form method="get">
        <label htmlFor="source-query">Search incident records and runbooks</label>
        <div><input id="source-query" name="q" type="search" maxLength={300} required defaultValue={query} />{" "}
          <label>Match by{" "}
            <select name="method" defaultValue={selected}>
              <option value="lexical">Keywords</option>{vectorEnabled && <option value="vector">Meaning</option>}
              <option value="answer">Cited answer</option>
            </select>{" "}
          </label>
          <button className="button" type="submit">Search</button></div>
      </form>
      {query.length > 300 && <p role="status">Use a query of 300 characters or fewer.</p>}
      {result && (!result.ok ? <p role="status">Search is unavailable for this investigation.</p>
        : result.value.length === 0 ? <p role="status">No matching sources.</p>
        : <ol>{result.value.map(hit => <li key={hit.source_ref}>
          <h2>{selected === "answer" && (hit.source_kind === "incident" ? "Past incident · " : "Runbook guidance · ")}{hit.title}</h2><p>{hit.excerpt}</p>
          <details><summary>{hit.source_kind === "incident" ? "Incident record" : "Runbook"} source</summary>
            <p>{{ synthetic: "Synthetic fixture", bigquery: "BigQuery table", gcs: "Cloud Storage object" }[hit.origin]}
              {hit.source_updated_at && <> · Updated <time dateTime={hit.source_updated_at}>{hit.source_updated_at}</time></>}
            </p>
            <p style={{ overflowWrap: "anywhere" }}>{hit.source_ref}<br />SHA-256 {hit.source_version}</p>
          </details>
        </li>)}</ol>)}
    </>}
  </main>;
}
