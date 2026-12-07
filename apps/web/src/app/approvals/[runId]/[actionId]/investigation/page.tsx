import { RunReview, type RunReviewProps } from "../run-review";

export default function RunInvestigationPage(props: RunReviewProps) {
  return <RunReview {...props} mode="investigation" />;
}
