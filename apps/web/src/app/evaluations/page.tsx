"use client";

import { IconCircleCheck, IconCoins, IconSearch } from "@tabler/icons-react";
import { StateMark } from "@/components/workflow-ui";
import { Metrics } from "@/components/metrics";
import { Records } from "@/components/records";

const records = [
  { name: "Incident resolution", sample: "120 tasks", result: "9 missed historical citations",
    detail: "Both workflow variants completed 111 of 120 tasks. The same nine cases lacked a required historical citation. The completion measure includes the evidence checks." },
  { name: "Evidence retrieval", sample: "200 queries", result: "Keyword and vector rankings reproduced",
    detail: "For each query, Recall@5 measures the fraction of relevant records present in its first five results. Both methods used the same labeled queries. Mean recall rose from 0.6875 to 0.9525." },
  { name: "Release summaries", sample: "15 requests", result: "15 traces matched · All 15 summaries passed checks",
    detail: "Each variant handled five requests for two releases. Baseline used 319 input and 163 output tokens. Compact prompts used 259 and 174. With two Redis hits, usage fell to 156 and 105. All summaries included both versions and required keywords. These estimates exclude hosting." },
];

function Bar({ name, value, ratio, baseline = false }: { name: string; value: string; ratio: number; baseline?: boolean }) {
  return <div className="comparison">
    <div className="row">{name}<strong>{value}</strong></div>
    <div className="track"><div style={{width: ratio * 100 + "%", background: baseline ? "#a1b5d4" : "var(--blue)"}} /></div>
  </div>;
}

export default function Evaluations() {
  return <article className="desk evaluations">
    <div className="hero row"><div><h1>Evaluations</h1><p>Incident resolution, evidence retrieval, and inference cost across recorded workloads.</p></div>
      <StateMark tone="recorded">Recorded results</StateMark></div>
    <Metrics items={[
      [IconCircleCheck, "Task completion", "92.5%", "111 of 120 incident tasks"],
      [IconSearch, "Mean Recall@5", "0.9525", "200 labeled retrieval queries"],
      [IconCoins, "Estimated cost reduction", "39.4%", "Two cache hits in five requests"],
    ]}/>
    <div className="charts">
      <section className="panel"><h2>Retrieval quality</h2><p>Mean Recall@5 · Same 200 queries</p>
        <Bar name="Keyword search" value="0.6875" ratio={0.6875} baseline />
        <Bar name="Vector search" value="0.9525" ratio={0.9525} />
        <p className="divider">Mean Recall@5 increased by <strong>0.2650</strong> with vector search.</p>
      </section>
      <section className="panel"><h2>Inference cost</h2><p>Estimated USD per five requests · Gemini 3.1 Flash-Lite</p>
        <Bar name="Baseline" value="$0.00032425" ratio={1} baseline />
        <Bar name="Compact prompts + Redis" value="$0.00019650" ratio={19650/32425} />
        <p className="divider">Compaction alone raised estimated cost by <strong>0.46%</strong>.</p>
      </section>
    </div>
    <h2>Benchmark records</h2>
    <Records headers={["Workload", "Sample", "Result"]} rows={records.map(r => ({
      ...r, cells: [<strong key="name">{r.name}</strong>, r.sample, r.result],
    }))}/>
    <p className="note">Cost estimates use measured tokens and published rates on Dec 13, 2026. The run used the free tier.</p>
  </article>;
}
