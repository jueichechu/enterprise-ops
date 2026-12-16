import { AssignedRuns, type AssignmentSearchParams } from "@/features/assignments/assigned-runs";
import { RunHistory } from "@/features/incidents/incident-views";
import { reviewSignIn } from "@/lib/review-sign-in";

export default function Page({ searchParams }: { searchParams: AssignmentSearchParams }) {
  return (
    <RunHistory>
      {reviewSignIn() && <AssignedRuns page="/runs" searchParams={searchParams} />}
    </RunHistory>
  );
}
