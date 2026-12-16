"use client";

import Link from "next/link";
import { IconArrowRight, IconCircle, IconCircleCheckFilled, IconCircleMinus, IconCircleX } from "@tabler/icons-react";
import type { RunStatus } from "@/contracts/investigation";
import { ReviewAction } from "@/features/incidents/approval";
import { useWorkspace } from "@/components/workspace";
import { formatDate, StateMark, StatusLabel, VersionChange } from "@/components/workflow-ui";
import { isRunning } from "@/lib/simulation";
import reports from "./readiness/sample-reports.json";
import styles from "./overview.module.css";

function Progress({ status }: { status: RunStatus }) {
  const waiting = status === "awaiting_approval";
  const rejected = status === "rejected";
  const failed = status === "execution_failed" || status === "verification_failed";
  const approved = !waiting && !rejected;
  const verified = status === "verified";
  const Approval = waiting ? IconCircle : rejected ? IconCircleMinus : IconCircleCheckFilled;
  const Verification = failed ? IconCircleX : verified ? IconCircleCheckFilled : IconCircle;
  return <ol className={styles.progress} aria-label="Rollback progress">
    <li><IconCircleCheckFilled aria-hidden="true"/>Investigated</li>
    <li aria-current={waiting ? "step" : undefined} className={approved ? styles.approved : undefined}>
      <Approval aria-hidden="true"/>{waiting ? "Approval" : rejected ? "Rejected" : "Approved"}
    </li>
    <li aria-current={isRunning(status) ? "step" : undefined}
      className={failed ? styles.failed : verified ? styles.done : undefined}>
      <Verification aria-hidden="true"/>
      {verified ? "Verified" : rejected ? "Skipped" : failed ? "Failed" : "Verification"}
    </li>
  </ol>;
}

export default function Overview() {
  const { scenario, report: current } = useWorkspace();
  const { incident, customer, proposal, evidence } = scenario.fixture.investigation;
  const report = current ?? reports.find(item => item.tenant === customer.id)!;
  const counts = report.key_quality?.counts;
  const failures = report.checks.filter(check => !check.passed);
  const issues = failures.length + (counts ? counts.missing + counts.duplicates : 0);
  const table = "tableId" in report.table ? report.table.tableId : report.table.name;
  const pending = scenario.status === "awaiting_approval";
  const release = evidence.find(item => item.detail.kind === "deployment");
  const activity = [
    { title: "Readiness assessed", body: issues + " issues found in " + table + ".", date: report.observed_at },
    ...scenario.events.slice().reverse().map(event => ({
      title: event.kind === "proposal_ready" ? "Rollback proposed" :
        event.kind === "investigated" ? "Investigation completed" : event.message,
      body: event.kind === "proposal_ready" ? "Review requested for " + incident.service + "." :
        event.kind === "investigated" ? "Deployment and error records aligned." : incident.id,
      date: event.occurredAt,
    })),
    ...(release ? [{ title: "Release deployed", date: release.observedAt,
      body: incident.service + " updated to " + proposal.expectedRelease + "." }] : []),
  ].sort((a, b) => Date.parse(b.date) - Date.parse(a.date)).slice(0, 4);

  return <article className={styles.overview}>
    <div>
      <section aria-label="Incident">
        <StatusLabel status={scenario.status} live />
        <div className={styles.id}>
          <Link href="/incidents/investigation">{incident.id}</Link> / {incident.service}
        </div>
        <h1>{incident.title}</h1>
        <p className={styles.impact}>{scenario.status === "verified" ?
          "Checkout recovered after rollback to " + scenario.activeRelease + "." :
          incident.impact}</p>
        <Progress status={scenario.status} />
        <div className={styles.rollback}>
          <div>{pending ? <><strong>Proposed rollback</strong><VersionChange proposal={proposal} /></> :
            <strong>Current release · {scenario.activeRelease}</strong>}</div>
          <ReviewAction key={customer.id} />
        </div>
        {pending && <Link className={styles.link} href="/incidents/investigation">View investigation <IconArrowRight size={17}/></Link>}
      </section>

      <section className={styles.readiness}>
        <StateMark tone={issues ? "blocked" : "success"}>
          {failures.length ? `${failures.length} ${failures.length === 1 ? "check" : "checks"} failed` :
            issues ? `${issues} key issues` : "Checks passed"}
        </StateMark>
        <h2>{failures.length ? "Timestamp mapping needs repair" : issues ? "Customer keys need repair" : "Data ready"}</h2>
        <p>Dataset <code>{table}</code></p>
        <ul>
          {failures.map(check => <li key={check.check}>
            {check.check === "time_partition_column" ? "Partition column does not match the data contract." :
              check.check.startsWith("event_time") ? "Timestamp type does not match the data contract." : check.remediation}
          </li>)}
          {counts && counts.missing > 0 && <li>Missing customer keys · {counts.missing}</li>}
          {counts && counts.duplicates > 0 && <li>Duplicate customer keys · {counts.duplicates}</li>}
        </ul>
        <Link className={styles.link} href="/readiness">View assessment <IconArrowRight size={18}/></Link>
      </section>
    </div>

    <aside className={styles.desk} aria-label="Recent activity">
      <h2>Decision desk</h2>
      <ol>
        {activity.map(({ title, body, date }) => <li key={title + date}>
          <time dateTime={date}>{formatDate(date)} · {new Date(date).toISOString().slice(11, 16)} UTC</time>
          <strong>{title}</strong>
          <p>{body}</p>
        </li>)}
      </ol>
    </aside>
  </article>;
}
