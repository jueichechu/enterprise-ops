"use client";

import { createContext, useContext, useEffect, useReducer, useCallback, useRef, useState, type ReactNode } from "react";
import type { Approval } from "@/contracts/investigation";
import type { FixtureWorkspace } from "@/lib/investigation-provider";
import { createWorkspaceState, isRunning, workspaceReducer, type ScenarioState } from "@/lib/simulation";
import type { Visit, Command } from "@/lib/demo";

interface WorkspaceContext {
  demo: boolean;
  busy: boolean;
  error: string;
  report?: Visit["reports"][string];
  check(): void;
  reconnect(): void;
  workspace: FixtureWorkspace;
  scenario: ScenarioState;
  selectCustomer(customerId: string): void;
  recordDecision(decision: Approval["decision"], reviewed: boolean): void;
  resetScenario(): void;
}

const Workspace = createContext<WorkspaceContext | null>(null);

export function WorkspaceProvider({ workspace, children, demo = false }: { demo?: boolean; workspace: FixtureWorkspace; children: ReactNode }) {
  const [local, dispatch] = useReducer(workspaceReducer, workspace, createWorkspaceState);
  const [visit, setVisit] = useState<Visit>();
  const [busy, setBusy] = useState(demo);
  const [error, setError] = useState("");
  const pending = useRef(false);
  const send = useCallback(async (command: Command, version?: string) => {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setError("");
    try {
      const response = await fetch("/demo", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...command, version }), signal: AbortSignal.timeout(8000) });
      if (response.ok) setVisit(await response.json());
      else if (response.status === 409) setError("The scenario changed. Refresh before reviewing again.");
      else if (response.status === 401) setError("Session expired. Reconnect to start a new simulation.");
      else if (response.status === 429) setError("Session limit reached. Try again later or view a recorded run.");
      else setError("The simulator is paused. Recorded runs are available.");
    } catch {
      setError("Unable to confirm the outcome. Reconnect to check the saved state.");
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }, []);
  useEffect(() => { if (demo) void send({ type: "open" }); }, [demo, send]);
  const state = visit?.state ?? local;
  const { selectedCustomer } = state;
  const scenario = state.scenarios[selectedCustomer];
  const { generation, status } = scenario;

  useEffect(() => {
    if (demo || !isRunning(status)) return;
    const timer = window.setTimeout(() => dispatch({
      type: "advance",
      customerId: selectedCustomer,
      generation,
      status,
      occurredAt: new Date().toISOString(),
    }), status === "applying" ? 700 : 1000);
    return () => window.clearTimeout(timer);
  }, [demo, generation, selectedCustomer, status]);

  function recordDecision(decision: Approval["decision"], reviewed: boolean) {
    const { proposal } = scenario.fixture.investigation;
    if (demo) {
      if (visit) void send({ type: "decide", customerId: selectedCustomer, reviewed, decision,
        proposalId: proposal.id, proposalVersion: proposal.version }, visit.version);
      return;
    }
    dispatch({
      type: "decide",
      customerId: selectedCustomer,
      generation,
      reviewed,
      approval: {
        customerId: proposal.customerId,
        incidentId: proposal.incidentId,
        proposalId: proposal.id,
        proposalVersion: proposal.version,
        decision,
        decidedAt: new Date().toISOString(),
      },
    });
  }

  return (
    <Workspace.Provider value={{
      workspace, scenario, demo, busy, error,
      report: visit?.reports[selectedCustomer],
      check: () => void send({ type: "check", customerId: selectedCustomer }, visit?.version),
      reconnect: () => void send({ type: "open" }),
      selectCustomer: customerId => demo ? void send({ type: "select", customerId }, visit?.version) : dispatch({ type: "select", customerId }),
      recordDecision,
      resetScenario: () => demo ? void send({ type: "reset", customerId: selectedCustomer }, visit?.version) : dispatch({ type: "reset", customerId: selectedCustomer }),
    }}>
      {children}
    </Workspace.Provider>
  );
}

export function useWorkspace() {
  const context = useContext(Workspace);
  if (!context) throw new Error("The incident workflow requires a workspace.");
  return context;
}
