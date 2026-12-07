import { RunReview, type RunReviewProps } from "../run-review";

export default function RunActivityPage(props: RunReviewProps) {
  return <RunReview {...props} mode="activity" />;
}
