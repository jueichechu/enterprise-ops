import type { Evidence, RunEvent } from "@/contracts/investigation";
import type { FixtureWorkspace, InvestigationFixture, InvestigationProvider } from "./investigation-provider";

interface ScenarioDefinition {
  customerId: string;
  customerName: string;
  incidentId: string;
  runId: string;
  service: string;
  title: string;
  impact: string;
  finding: string;
  rationale: string;
  currentRelease: string;
  previousRelease: string;
  releaseChange: string;
  errorPattern: string;
  logLines: string[];
}

function createScenario(definition: ScenarioDefinition): InvestigationFixture {
  const {
    customerId, customerName, incidentId, runId, service, title, impact, finding,
    rationale, currentRelease, previousRelease, releaseChange, errorPattern, logLines,
  } = definition;
  const scope = { customerId, incidentId };
  const recorded = "2026-11-21T18:30:00Z";
  const evidence: Evidence[] = [
    {
      ...scope,
      id: incidentId + "-release",
      title: "Release " + currentRelease,
      source: "GitHub",
      sourceRecordId: customerId + "/" + service + "@" + currentRelease,
      observedAt: "2026-11-21T17:55:00Z",
      summary: "Deployed before the failures",
      notice: "The deployment preceded the new error pattern. Timing alone does not prove the cause.",
      detail: { kind: "deployment", change: releaseChange, previousRelease, deployedRelease: currentRelease },
    },
    {
      ...scope,
      id: incidentId + "-logs",
      title: "Checkout error logs",
      source: "Simulator",
      sourceRecordId: customerId + "/" + service + "/checkout-errors",
      observedAt: recorded,
      summary: errorPattern,
      notice: "These records are synthetic. A recovery check follows the simulated rollback.",
      detail: { kind: "logs", lines: logLines },
    },
    {
      ...scope,
      id: incidentId + "-runbook",
      title: "Rollback procedure",
      source: "Runbook",
      sourceRecordId: customerId + "/" + service + "/rollback",
      observedAt: "2026-11-20T20:00:00Z",
      summary: "Last verified Nov 20",
      notice: "Approval is required before making a simulated change.",
      detail: {
        kind: "runbook",
        steps: [
          "Confirm the current release is " + currentRelease + ".",
          "Obtain approval for the specific rollback.",
          "Restore the previous release, " + previousRelease + ".",
          "Verify checkout behavior before resolving the incident.",
        ],
      },
    },
  ];
  const events: RunEvent[] = [
    {
      runId, customerId, sequence: 1, occurredAt: recorded, kind: "investigated",
      message: "Investigation completed: deployment and error logs aligned.",
    },
    {
      runId, customerId, sequence: 2, occurredAt: recorded, kind: "proposal_ready",
      message: "Rollback to " + previousRelease + " proposed and ready for approval.",
    },
  ];
  return {
    deploymentEvidenceSource: "fixture",
    investigation: {
      schemaVersion: 1,
      customer: { id: customerId, name: customerName },
      incident: { id: incidentId, customerId, service, title, impact, finding, rationale },
      evidence,
      proposal: {
        ...scope,
        id: incidentId + "-rollback",
        version: 1,
        action: "rollback",
        target: { environment: "isolated_simulator", service },
        expectedRelease: currentRelease,
        targetRelease: previousRelease,
        evidenceIds: evidence.map(item => item.id),
        expectedEffect: "Restore the previous release, then check checkout errors.",
        verification: "Verify the active release and checkout behavior before marking the incident resolved.",
      },
      run: { id: runId, events },
    },
    simulator: {
      activeRelease: currentRelease,
      releases: [
        { version: currentRelease, recovered: false },
        { version: previousRelease, recovered: true },
      ],
    },
  };
}

export const fixtureInvestigationProvider = {
  async loadWorkspace(): Promise<FixtureWorkspace> {
    return {
      source: "fixture",
      scenarios: [
        createScenario({
          customerId: "northstar-commerce",
          customerName: "Northstar Commerce",
          incidentId: "INC-1042",
          runId: "RUN-1042",
          service: "checkout-api",
          title: "Checkout failures after deployment",
          impact: "Checkout requests time out while reaching the payment service.",
          finding: "The latest checkout deployment is the likely cause.",
          rationale: "Deployment changes and error logs point to the same release.",
          currentRelease: "v2.8.1",
          previousRelease: "v2.8.0",
          releaseChange: "Updated checkout connection handling. New requests use the revised timeout policy.",
          errorPattern: "New timeout pattern",
          logLines: [
            "checkout-api  request_timeout",
            "release=v2.8.1  dependency=payments",
            "previous_release=v2.8.0  status=healthy",
          ],
        }),
        createScenario({
          customerId: "contoso-retail",
          customerName: "Contoso Retail",
          incidentId: "INC-2031",
          runId: "RUN-2031",
          service: "retail-checkout",
          title: "Checkout failures after inventory update",
          impact: "Checkout requests fail when an order needs a stock reservation.",
          finding: "The inventory connection change is the likely cause.",
          rationale: "The new release and the reservation errors began at the same time.",
          currentRelease: "v3.4.2",
          previousRelease: "v3.4.1",
          releaseChange: "Updated the inventory adapter's reservation connection settings.",
          errorPattern: "Stock reservations fail",
          logLines: [
            "retail-checkout  reservation_unavailable",
            "release=v3.4.2  dependency=inventory",
            "previous_release=v3.4.1  status=healthy",
          ],
        }),
      ],
    };
  },
} satisfies InvestigationProvider;
