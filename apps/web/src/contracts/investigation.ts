import type { components } from "./schema";

type Schemas = components["schemas"];

export type Investigation = Schemas["Investigation"];
export type Evidence = Schemas["Evidence"];
export type DeploymentEvidence = Schemas["DeploymentEvidence"];
export type ActionProposal = Schemas["ActionProposal"];
export type Approval = Schemas["Approval"];
export type RunEvent = Schemas["RunEvent"];
export type RunStatus = Schemas["RunStatus"];
