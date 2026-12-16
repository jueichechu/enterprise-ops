import { AssignedRuns, type AssignmentSearchParams } from "@/features/assignments/assigned-runs";
import { IncidentQueue } from "@/features/incidents/incident-views";
import { reviewSignIn } from "@/lib/review-sign-in";

export default function Page({ searchParams }: { searchParams: AssignmentSearchParams }) {
  return (
    <IncidentQueue>
      {reviewSignIn() && <AssignedRuns page="/incidents" searchParams={searchParams} />}
    </IncidentQueue>
  );
}
