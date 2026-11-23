import type { Investigation } from "@/contracts/investigation";

export interface SimulatedRelease {
  version: string;
  recovered: boolean;
}

export interface InvestigationFixture {
  investigation: Investigation;
  deploymentEvidenceSource: "fixture" | "service" | "unavailable";
  simulator: {
    activeRelease: string;
    releases: SimulatedRelease[];
  };
}

export interface InvestigationWorkspace {
  source: "fixture" | "service";
  scenarios: [{ investigation: Investigation }, ...{ investigation: Investigation }[]];
}

export interface FixtureWorkspace extends InvestigationWorkspace {
  source: "fixture";
  scenarios: [InvestigationFixture, ...InvestigationFixture[]];
}

export interface InvestigationProvider {
  loadWorkspace(): Promise<InvestigationWorkspace>;
}
