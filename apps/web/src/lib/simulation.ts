import type { Approval, RunEvent, RunStatus } from "@/contracts/investigation";
import type { FixtureWorkspace, InvestigationFixture } from "./investigation-provider";

export interface ScenarioState {
  fixture: InvestigationFixture;
  generation: number;
  status: RunStatus;
  activeRelease: string;
  approval: Approval | null;
  events: RunEvent[];
}

interface WorkspaceState {
  selectedCustomer: string;
  scenarios: Record<string, ScenarioState>;
}

type Action =
  | { type: "select"; customerId: string }
  | { type: "reset"; customerId: string }
  | { type: "decide"; customerId: string; generation: number; approval: Approval; reviewed: boolean }
  | { type: "advance"; customerId: string; generation: number; status: "applying" | "verifying"; occurredAt: string };

export function createScenarioState(fixture: InvestigationFixture, generation = 0): ScenarioState {
  return {
    fixture,
    generation,
    status: "awaiting_approval",
    activeRelease: fixture.simulator.activeRelease,
    approval: null,
    events: fixture.investigation.run.events,
  };
}

export function createWorkspaceState(workspace: FixtureWorkspace): WorkspaceState {
  return {
    selectedCustomer: workspace.scenarios[0].investigation.customer.id,
    scenarios: Object.fromEntries(workspace.scenarios.map(fixture => [
      fixture.investigation.customer.id, createScenarioState(fixture),
    ])),
  };
}

export function isRunning(status: RunStatus): status is "applying" | "verifying" {
  return status === "applying" || status === "verifying";
}

export function hasProposalEvidence({ investigation }: InvestigationFixture): boolean {
  const available = new Set(investigation.evidence.map(item => item.id));
  return investigation.proposal.evidenceIds.every(id => available.has(id));
}

function record(
  state: ScenarioState,
  kind: RunEvent["kind"],
  message: string,
  occurredAt: string,
): RunEvent[] {
  const { run, customer } = state.fixture.investigation;
  return [...state.events, {
    runId: run.id,
    customerId: customer.id,
    sequence: (state.events.at(-1)?.sequence ?? 0) + 1,
    occurredAt, kind, message,
  }];
}

function decide(state: ScenarioState, approval: Approval, reviewed: boolean): ScenarioState {
  const { proposal } = state.fixture.investigation;
  if (
    state.status !== "awaiting_approval" ||
    !hasProposalEvidence(state.fixture) ||
    approval.customerId !== proposal.customerId ||
    approval.incidentId !== proposal.incidentId ||
    approval.proposalId !== proposal.id ||
    approval.proposalVersion !== proposal.version ||
    (approval.decision === "approved" && !reviewed)
  ) return state;

  const rejected = approval.decision === "rejected";
  return {
    ...state,
    status: rejected ? "rejected" : "applying",
    approval,
    events: record(
      state,
      approval.decision,
      rejected ? "Change rejected. The simulated release was left unchanged." : "Rollback approved for this simulator.",
      approval.decidedAt,
    ),
  };
}

function advance(state: ScenarioState, occurredAt: string): ScenarioState {
  const { proposal } = state.fixture.investigation;
  const releases = state.fixture.simulator.releases;
  if (state.status === "applying") {
    const target = releases.find(release => release.version === proposal.targetRelease);
    if (state.activeRelease !== proposal.expectedRelease || !target) {
      return {
        ...state,
        status: "execution_failed",
        events: record(state, "rollback_blocked", "Rollback blocked by a simulator precondition.", occurredAt),
      };
    }
    return {
      ...state,
      status: "verifying",
      activeRelease: target.version,
      events: record(state, "rollback_applied", "Simulated rollback applied to " + target.version + ".", occurredAt),
    };
  }
  const observed = releases.find(release => release.version === state.activeRelease);
  const verified = observed?.version === proposal.targetRelease && observed.recovered;
  return {
    ...state,
    status: verified ? "verified" : "verification_failed",
    events: record(
      state,
      verified ? "recovery_verified" : "recovery_failed",
      verified ? "Recovery checks passed in the simulator." : "The simulator still reports checkout errors.",
      occurredAt,
    ),
  };
}

export function workspaceReducer(state: WorkspaceState, action: Action): WorkspaceState {
  if (!Object.hasOwn(state.scenarios, action.customerId)) return state;
  if (action.type === "select") {
    return isRunning(state.scenarios[state.selectedCustomer].status)
      ? state
      : { ...state, selectedCustomer: action.customerId };
  }
  if (state.selectedCustomer !== action.customerId) return state;
  const scenario = state.scenarios[action.customerId];

  let next: ScenarioState;
  if (action.type === "reset") {
    if (isRunning(scenario.status)) return state;
    next = createScenarioState(scenario.fixture, scenario.generation + 1);
  } else {
    if (scenario.generation !== action.generation) return state;
    if (action.type === "decide") {
      next = decide(scenario, action.approval, action.reviewed);
    } else {
      if (scenario.status !== action.status) return state;
      next = advance(scenario, action.occurredAt);
    }
  }
  return next === scenario ? state : {
    ...state,
    scenarios: { ...state.scenarios, [action.customerId]: next },
  };
}
