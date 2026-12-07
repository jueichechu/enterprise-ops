import type { paths } from "@/contracts/schema";
import { deploymentSchema } from "./deployment-evidence";
import { fixtureInvestigationProvider } from "./fixture-investigations";
import type { FixtureWorkspace, InvestigationFixture } from "./investigation-provider";

const deploymentRoute = "/v1/customers/{customerId}/incidents/{incidentId}/deployment" satisfies keyof paths;

async function loadDeployment(baseUrl: string, fixture: InvestigationFixture): Promise<InvestigationFixture> {
  const { investigation } = fixture;
  const { customer, incident, proposal } = investigation;
  const withoutDeployment = investigation.evidence.filter(item => item.detail.kind !== "deployment");
  try {
    const path = deploymentRoute
      .replace("{customerId}", encodeURIComponent(customer.id))
      .replace("{incidentId}", encodeURIComponent(incident.id));
    const response = await fetch(new URL(path, baseUrl), {
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(2000),
    });
    if (!response.ok) throw new Error("Evidence service read failed.");

    const deployment = deploymentSchema.parse(await response.json());
    const expected = investigation.evidence.find(item => item.detail.kind === "deployment");
    if (
      deployment.customerId !== customer.id || deployment.incidentId !== incident.id ||
      deployment.id !== expected?.id || deployment.detail.deployedRelease !== proposal.expectedRelease ||
      deployment.detail.previousRelease !== proposal.targetRelease
    ) throw new Error("Deployment does not match this investigation and proposal.");

    return {
      ...fixture,
      deploymentEvidenceSource: "service",
      investigation: { ...investigation, evidence: investigation.evidence.map(item =>
        item.detail.kind === "deployment" ? deployment : item) },
    };
  } catch {
    return {
      ...fixture,
      deploymentEvidenceSource: "unavailable",
      investigation: { ...investigation, evidence: withoutDeployment },
    };
  }
}

export async function loadWorkspace(): Promise<FixtureWorkspace> {
  const workspace = await fixtureInvestigationProvider.loadWorkspace();
  const baseUrl = process.env.ENTERPRISEOPS_API_URL;
  if (!baseUrl) return workspace;

  const [first, ...rest] = workspace.scenarios;
  const [firstScenario, remainingScenarios] = await Promise.all([
    loadDeployment(baseUrl, first),
    Promise.all(rest.map(fixture => loadDeployment(baseUrl, fixture))),
  ]);
  return { ...workspace, scenarios: [firstScenario, ...remainingScenarios] };
}
