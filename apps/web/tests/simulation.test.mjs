import assert from "node:assert/strict";
import { test } from "node:test";
import { fixtureInvestigationProvider } from "../src/lib/fixture-investigations.ts";
import { createWorkspaceState, workspaceReducer } from "../src/lib/simulation.ts";

const occurredAt = "2026-11-22T12:00:00Z";
const workspace = await fixtureInvestigationProvider.loadWorkspace();

function decision(state, value = "approved", reviewed = true) {
  const customerId = state.selectedCustomer;
  const scenario = state.scenarios[customerId];
  const { proposal } = scenario.fixture.investigation;
  return {
    type: "decide",
    customerId,
    generation: scenario.generation,
    reviewed,
    approval: {
      customerId,
      incidentId: proposal.incidentId,
      proposalId: proposal.id,
      proposalVersion: proposal.version,
      decision: value,
      decidedAt: occurredAt,
    },
  };
}

function advance(state) {
  const customerId = state.selectedCustomer;
  const { generation, status } = state.scenarios[customerId];
  return workspaceReducer(state, { type: "advance", customerId, generation, status, occurredAt });
}

test("approval is bound to the selected customer's proposal version and review", () => {
  const initial = createWorkspaceState(workspace);
  const action = decision(initial);
  assert.strictEqual(workspaceReducer(initial, { ...action, reviewed: false }), initial);
  assert.strictEqual(workspaceReducer(initial, {
    ...action,
    approval: { ...action.approval, proposalVersion: action.approval.proposalVersion + 1 },
  }), initial);
  assert.strictEqual(workspaceReducer(initial, {
    ...action,
    customerId: workspace.scenarios[1].investigation.customer.id,
  }), initial);

  const approved = workspaceReducer(initial, action);
  assert.equal(approved.scenarios[initial.selectedCustomer].status, "applying");
  assert.strictEqual(workspaceReducer(approved, action), approved);
});

test("applying a rollback and verifying recovery are separate transitions", () => {
  const initial = createWorkspaceState(workspace);
  const customer = initial.selectedCustomer;
  const other = workspace.scenarios[1].investigation.customer.id;
  const applying = workspaceReducer(initial, decision(initial));
  assert.equal(applying.scenarios[customer].activeRelease, "v2.8.1");
  assert.strictEqual(workspaceReducer(applying, { type: "select", customerId: other }), applying);

  const verifying = advance(applying);
  assert.equal(verifying.scenarios[customer].status, "verifying");
  assert.equal(verifying.scenarios[customer].activeRelease, "v2.8.0");

  const verified = advance(verifying);
  assert.equal(verified.scenarios[customer].status, "verified");
  assert.deepEqual(verified.scenarios[customer].events.slice(-3).map(event => event.kind),
    ["approved", "rollback_applied", "recovery_verified"]);
  assert.equal(verified.scenarios[other].status, "awaiting_approval");
  assert.equal(verified.scenarios[other].activeRelease, "v3.4.2");
});

test("rejection preserves the release and reset invalidates earlier decisions", () => {
  const initial = createWorkspaceState(workspace);
  const customerId = initial.selectedCustomer;
  const rejected = workspaceReducer(initial, decision(initial, "rejected", false));
  assert.equal(rejected.scenarios[customerId].status, "rejected");
  assert.equal(rejected.scenarios[customerId].activeRelease, "v2.8.1");

  const reset = workspaceReducer(rejected, { type: "reset", customerId });
  assert.equal(reset.scenarios[customerId].status, "awaiting_approval");
  assert.strictEqual(workspaceReducer(reset, decision(initial)), reset);
  assert.equal(reset.scenarios[customerId].events.length, initial.scenarios[customerId].events.length);
});

test("review cannot advance while a required evidence record is missing", () => {
  const incomplete = structuredClone(workspace);
  incomplete.scenarios[0].investigation.evidence.shift();
  const initial = createWorkspaceState(incomplete);
  assert.strictEqual(workspaceReducer(initial, decision(initial)), initial);
});

test("release drift blocks execution and an unhealthy target fails verification", () => {
  const changed = structuredClone(workspace);
  changed.scenarios[0].simulator.activeRelease = "v2.9.0";
  const initial = createWorkspaceState(changed);
  const customer = initial.selectedCustomer;
  const blocked = advance(workspaceReducer(initial, decision(initial)));
  assert.equal(blocked.scenarios[customer].status, "execution_failed");
  assert.equal(blocked.scenarios[customer].activeRelease, "v2.9.0");

  const unhealthy = structuredClone(workspace);
  unhealthy.scenarios[0].simulator.releases[1].recovered = false;
  const start = createWorkspaceState(unhealthy);
  const failed = advance(advance(workspaceReducer(start, decision(start))));
  assert.equal(failed.scenarios[start.selectedCustomer].status, "verification_failed");
  assert.equal(failed.scenarios[start.selectedCustomer].events.at(-1).kind, "recovery_failed");
});
