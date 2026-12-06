import Link from "next/link";
import { cookies } from "next/headers";
import { IncidentQueue } from "@/components/incident-views";
import { reviewSignIn } from "@/lib/review-sign-in";
import { investigationCookie, readAssignedInvestigations } from "@/lib/run-approvals";
import { openAssignedInvestigation, signInToInvestigations, signOutOfInvestigations } from "./actions";

const messages: Record<string, string> = {
  signin: "Sign-in could not be verified. Try signing in again.",
  session: "Sign in again to open your assigned investigations.",
  request: "This request could not be verified. Refresh and try again.",
  missing: "That investigation is no longer available to this account.",
  unavailable: "The investigation service is unavailable. Try again shortly.",
  signout: "The session could not be ended. Try signing out again.",
};

export default async function Page({ searchParams }: {
  searchParams: Promise<{ notice?: string; after_run?: string; after_action?: string }>;
}) {
  if (!reviewSignIn()) return <IncidentQueue />;
  const { notice, after_run, after_action } = await searchParams;
  const token = (await cookies()).get(investigationCookie)?.value;
  const result = token ? await readAssignedInvestigations(token, after_run, after_action) : null;
  const active = result && (result.ok || result.reason !== "session");
  const message = notice && Object.hasOwn(messages, notice) ? messages[notice] : null;

  return (
    <IncidentQueue>
      <section className="panel assigned-investigations" aria-labelledby="assigned-investigations">
        <h2 id="assigned-investigations">Assigned investigations</h2>
        {message && <p role="alert">{message}</p>}
        {!active ? (
          <form action={signInToInvestigations}>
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
                        <div className="muted">{assignment.tenant_id} · {assignment.environment}
                          {assignment.incident_id && ` · ${assignment.service_id}`}
                        </div>
                      </div>
                      <form action={openAssignedInvestigation.bind(null, assignment.run_id, assignment.action_id)}>
                        <button className="button secondary" type="submit"
                          aria-label={`Open investigation for ${assignment.incident_id ?? assignment.service_id} in ${assignment.tenant_id}`}>
                          Open investigation
                        </button>
                      </form>
                    </li>
                  ))}
                </ul>
              ) : <p className="muted">{after_run ? "No more assignments." : "No investigations are assigned to this account."}</p>
            ) : <p role="status">Assigned investigations are unavailable. <a href="/incidents">Refresh</a></p>}
            <div className="inline-actions">
              {after_run && <Link className="button text" href="/incidents">First page</Link>}
              {result.ok && result.value.next_after && (
                <Link className="button text" href={{
                  pathname: "/incidents",
                  query: { after_run: result.value.next_after.run_id, after_action: result.value.next_after.action_id },
                }}>Next page</Link>
              )}
              <form action={signOutOfInvestigations}>
                <button className="button text" type="submit">End assignment session</button>
              </form>
            </div>
          </>
        )}
      </section>
    </IncidentQueue>
  );
}
