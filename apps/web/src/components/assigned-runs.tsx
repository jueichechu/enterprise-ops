import Link from "next/link";
import { cookies } from "next/headers";
import { openAssignedRun, signInToAssignments, signOutOfAssignments } from "@/app/assignment-actions";
import type { AssignmentPage } from "@/lib/review-sign-in";
import { investigationCookie, readAssignedInvestigations } from "@/lib/run-approvals";

const messages: Record<string, string> = {
  signin: "Sign-in could not be verified. Try signing in again.",
  session: "Sign in again to open your assignments.",
  request: "This request could not be verified. Refresh and try again.",
  missing: "That assignment is no longer available to this account.",
  unavailable: "The assignment service is unavailable. Try again shortly.",
  signout: "The session could not be ended. Try signing out again.",
};

export type AssignmentSearchParams = Promise<Record<string, string | string[] | undefined>>;

export async function AssignedRuns({ page, searchParams }: { page: AssignmentPage; searchParams: AssignmentSearchParams }) {
  const { notice, after_run, after_action } = await searchParams;
  const afterRun = typeof after_run === "string" ? after_run : undefined;
  const afterAction = typeof after_action === "string" ? after_action : undefined;
  const token = (await cookies()).get(investigationCookie)?.value;
  const result = token ? await readAssignedInvestigations(token, afterRun, afterAction) : null;
  const active = result && (result.ok || result.reason !== "session");
  const message = typeof notice === "string" && Object.hasOwn(messages, notice) ? messages[notice] : null;
  const showHistory = page === "/runs";
  const title = showHistory ? "Assigned runs" : "Assigned investigations";
  const action = showHistory ? "View run activity" : "Open investigation";

  return (
    <section className="panel assigned-investigations" aria-labelledby="assigned-investigations">
      <h2 id="assigned-investigations">{title}</h2>
      {message && <p role="alert">{message}</p>}
      {!active ? (
        <form action={signInToAssignments.bind(null, page)}>
          <button className="button primary" type="submit">Sign in to view assignments</button>
        </form>
      ) : (
        <>
          {result.ok ? (
            result.value.assignments.length > 0 ? (
              <ul className="assignment-list">
                {result.value.assignments.map(assignment => (
                  <li key={`${assignment.run_id}/${assignment.action_id}`}>
                    <div>
                      <strong>{assignment.incident_id ?? assignment.service_id}</strong>
                      <div className="muted">{assignment.tenant_id}{assignment.environment !== "demo" && ` · ${assignment.environment}`}
                        {assignment.incident_id && ` · ${assignment.service_id}`}
                      </div>
                      {showHistory && <small className="record-id">Run {assignment.run_id.slice(0, 8)}</small>}
                    </div>
                    <form action={openAssignedRun.bind(null, page, assignment.run_id, assignment.action_id)}>
                      <button className="button secondary" type="submit"
                        aria-label={`${action} for ${assignment.incident_id ?? assignment.service_id} in ${assignment.tenant_id}`
                          + (showHistory ? `, run ${assignment.run_id.slice(0, 8)}` : "")}>
                        {action}
                      </button>
                    </form>
                  </li>
                ))}
              </ul>
            ) : <p className="muted">{afterRun ? "No more assignments." : "No assignments for this account."}</p>
          ) : <p role="status">Assignments are unavailable. <a href={page}>Refresh</a></p>}
          <div className="inline-actions">
            {afterRun && <Link className="button text" href={page}>First page</Link>}
            {result.ok && result.value.next_after && (
              <Link className="button text" href={{
                pathname: page,
                query: { after_run: result.value.next_after.run_id, after_action: result.value.next_after.action_id },
              }}>Next page</Link>
            )}
            <form action={signOutOfAssignments.bind(null, page)}>
              <button className="button text" type="submit">End assignment session</button>
            </form>
          </div>
        </>
      )}
    </section>
  );
}
