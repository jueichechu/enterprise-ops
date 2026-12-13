"use client";

import Link from "next/link";
import { IconAlertTriangle, IconArrowRight, IconCheckbox, IconCircleCheck, IconClock, IconDatabase,
  IconFileText, IconGitBranch, IconZoomCheck } from "@tabler/icons-react";
import { useWorkspace } from "@/components/workspace";
import { formatDate, StatusLabel, VersionChange } from "@/components/workflow-ui";
import { Metrics } from "@/components/metrics";
import reports from "./readiness/sample-reports.json";

function timestamp(value: string) {
  return formatDate(value) + " · " + new Date(value).toISOString().slice(11, 16) + " UTC";
}

export default function Overview() {
  const { scenario, report: current } = useWorkspace();
  const { incident, customer, proposal, evidence } = scenario.fixture.investigation;
  const report = current ?? reports.find(item => item.tenant === customer.id)!;
  const counts = report.key_quality?.counts;
  const passed = report.checks.filter(c => c.passed).length;
  const issues = report.checks.length - passed + (counts ? counts.missing + counts.duplicates : 0);
  const table = "tableId" in report.table ? report.table.tableId : report.table.name;
  const pending = scenario.status === "awaiting_approval";
  const resolved = scenario.status === "verified";
  const release = evidence.find(item => item.detail.kind === "deployment");
  const activity = [
    { icon: IconDatabase, title: "Readiness assessed", body: issues + " issues found in " + table + ".",
      date: report.observed_at },
    ...scenario.events.slice().reverse().map(event => ({
      icon: event.kind === "investigated" ? IconZoomCheck : IconCheckbox,
      title: event.kind === "proposal_ready" ? "Rollback proposed" :
        event.kind === "investigated" ? "Investigation completed" : event.message,
      body: event.kind === "proposal_ready" ? "Review requested for " + incident.service + "." :
        event.kind === "investigated" ? "Deployment and error records aligned." : incident.id,
      date: event.occurredAt,
    })),
    ...(release ? [{ icon: IconGitBranch, title: "Release deployed", date: release.observedAt,
      body: incident.service + " updated to " + proposal.expectedRelease + "." }] : []),
  ].sort((a, b) => Date.parse(b.date) - Date.parse(a.date)).slice(0, 4);

  return <article className="desk">
    <div className="hero">
      <h1>Overview</h1>
      <p>Investigate incidents, review changes, and check whether customer data is ready to use.</p>
    </div>
    <Metrics items={[
      [IconAlertTriangle, "Open incidents", resolved ? 0 : 1, resolved ? "Recovery verified" : "Checkout service affected"],
      [IconCheckbox, "Pending approvals", pending ? 1 : 0, pending ? "Rollback awaiting review" : "No outstanding decisions"],
      [IconDatabase, "Data quality issues", issues, counts ? "Missing and duplicate keys" : "Schema and partition checks"],
    ]} />
    <div className="overview-grid">
      <section>
        <h2>{resolved ? "Customer workflows" : "Needs attention"}</h2>
        <div className="panel">
          <div className="row">
            <div className="line eyebrow"><IconAlertTriangle size={17} />{incident.id} &nbsp; / &nbsp; {incident.service}</div>
            <StatusLabel status={scenario.status} />
          </div>
          <h3>{incident.title}</h3>
          <p>{resolved ? "Checkout recovered after rollback to " + scenario.activeRelease + "." : incident.impact}</p>
          <div className="row metadata">
            <span className="line"><IconFileText size={16}/>{evidence.length} evidence records</span>
            <span className="line"><IconClock size={16}/>{timestamp(scenario.events.at(-1)!.occurredAt)}</span>
          </div>
          <div className="row divider">
            <div className="line">{pending ? <><strong>Proposed rollback</strong><VersionChange proposal={proposal} /></> :
              <strong>Current release · {scenario.activeRelease}</strong>}</div>
            <Link className="button primary" href="/incidents/investigation">
              {pending ? "Review incident" : "View incident"} <IconArrowRight size={16} />
            </Link>
          </div>
        </div>
        <div className="panel">
          <div className="row"><div className="line eyebrow"><IconDatabase size={17}/>Data Readiness &nbsp; / &nbsp; {table}</div>
            <span className="chip amber">Needs attention</span></div>
          <h3>{counts ? "Customer keys need repair" : "Timestamp mapping needs repair"}</h3>
          <p>{counts ? "One row has a missing key and one repeats an existing key." :
            "The timestamp type and partition column do not match the data contract."}</p>
          <div className="row divider">
            <span className="line">{report.schema_ready ? <IconCircleCheck size={17} color="#187346"/> : <IconAlertTriangle size={17}/>}
              {passed} of {report.checks.length} schema checks passed</span>
            <Link className="button secondary" href="/readiness">View assessment <IconArrowRight size={16}/></Link>
          </div>
        </div>
      </section>
      <section>
        <h2>Recent activity</h2>
        <div className="panel">
          {activity.map(({ icon: Icon, title, body, date }) => <div className="event" key={title + date}>
            <span className="bubble"><Icon size={16}/></span>
            <div><strong>{title}</strong><p>{body}</p><time dateTime={date}>{timestamp(date)}</time></div>
          </div>)}
          <div className="divider"><Link className="line" href="/runs">View agent runs <IconArrowRight size={16}/></Link></div>
        </div>
      </section>
    </div>
  </article>;
}
