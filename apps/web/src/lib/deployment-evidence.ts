import { z } from "zod";
import type { DeploymentEvidence } from "@/contracts/investigation";

export const deploymentSchema: z.ZodType<DeploymentEvidence> = z.strictObject({
  id: z.string(),
  customerId: z.string(),
  incidentId: z.string(),
  title: z.string(),
  source: z.string(),
  sourceRecordId: z.string(),
  observedAt: z.iso.datetime({ offset: true }),
  summary: z.string(),
  notice: z.string(),
  detail: z.strictObject({
    kind: z.literal("deployment"),
    change: z.string(),
    previousRelease: z.string(),
    deployedRelease: z.string(),
  }),
});
