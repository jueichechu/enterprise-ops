"use client";

import { createContext, useContext, useEffect, useReducer, type ReactNode } from "react";
import type { Approval } from "@/contracts/investigation";
import type { FixtureWorkspace } from "@/lib/investigation-provider";
import { createWorkspaceState, isRunning, workspaceReducer, type ScenarioState } from "@/lib/simulation";

interface WorkspaceContext {
  workspace: FixtureWorkspace;
  scenario: ScenarioState;
  selectCustomer(customerId: string): void;
  recordDecision(decision: Approval["decision"], reviewed: boolean): void;
  resetScenario(): void;
}

const Workspace = createContext<WorkspaceContext | null>(null);

export function WorkspaceProvider({ workspace, children }: { workspace: FixtureWorkspace; children: ReactNode }) {
  const [state, dispatch] = useReducer(workspaceReducer, workspace, createWorkspaceState);
  const { selectedCustomer } = state;
  const scenario = state.scenarios[selectedCustomer];
  const { generation, status } = scenario;

  useEffect(() => {
    if (!isRunning(status)) return;
    const timer = window.setTimeout(() => dispatch({
      type: "advance",
      customerId: selectedCustomer,
      generation,
      status,
      occurredAt: new Date().toISOString(),
    }), status === "applying" ? 700 : 1000);
    return () => window.clearTimeout(timer);
  }, [generation, selectedCustomer, status]);

  function recordDecision(decision: Approval["decision"], reviewed: boolean) {
    const { proposal } = scenario.fixture.investigation;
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
      workspace,
      scenario,
      selectCustomer: customerId => dispatch({ type: "select", customerId }),
      recordDecision,
      resetScenario: () => dispatch({ type: "reset", customerId: selectedCustomer }),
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
