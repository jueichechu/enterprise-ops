import type { createWorkspaceState } from "./simulation";
import type { SavedReadinessReport } from "./run-approvals";

export type Visit = {
  version: string;
  state: ReturnType<typeof createWorkspaceState>;
  reports: Record<string, SavedReadinessReport>;
};
export type Command =
  | { type: "open" }
  | { type: "select" | "reset" | "check"; customerId: string }
  | { type: "decide"; customerId: string; decision: "approved" | "rejected"; reviewed: boolean;
      proposalId: string; proposalVersion: number };
