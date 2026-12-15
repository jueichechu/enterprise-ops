#!/usr/bin/env bash
set -euo pipefail
service=enterpriseops-demo
origin=https://enterpriseops-demo-309016891239.us-west1.run.app
registry=us-west1-docker.pkg.dev
image="$registry/enterpriseops-dev/$service/web"
revision="web-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
candidate="$service-$revision"

cloud_run() {
  gcloud run services "$@" --region=us-west1 --project=enterpriseops-dev --quiet
}

check_web() {
  local url=$1
  curl -fsS --max-time 25 --retry 3 "$url/health" | jq -e '.status == "ok"' >/dev/null || return 1
  curl -fsS --max-time 25 --retry 3 "$url/runs" | grep -F 'Bounded ReAct investigation' >/dev/null || return 1
  curl -fsS --max-time 25 --retry 2 -H "Origin: $origin" -H 'Content-Type: application/json' \
    -d '{"type":"open"}' "$url/demo" | jq -e '.state.selectedCustomer | length > 0' >/dev/null
}

# Never let an old rerun replace a more recent web release.
git fetch --no-tags --depth=1 origin main
if ! git diff --quiet "$GITHUB_SHA" FETCH_HEAD -- apps/web .github/workflows/web.yml .github/scripts/web-release.sh; then
  echo "Superseded by a later web change"
  exit 0
fi
previous=$(cloud_run describe "$service" --format=json |
  jq -er '.status.traffic[] | select(.percent == 100) | .revisionName')
gcloud auth configure-docker "$registry" --quiet
docker tag "visitor:$GITHUB_SHA" "$image:$GITHUB_SHA"
docker push "$image:$GITHUB_SHA"
digest=$(docker inspect --format='{{index .RepoDigests 0}}' "$image:$GITHUB_SHA")
[[ "$digest" == "$image@sha256:"* ]]

cloud_run update "$service" --image="$digest" --no-traffic --revision-suffix="$revision" --tag=candidate
trap 'cloud_run update-traffic "$service" --remove-tags=candidate' EXIT
url=$(cloud_run describe "$service" --format=json |
  jq -er --arg rev "$candidate" '.status.traffic[] | select(.tag=="candidate" and .revisionName==$rev) | .url')
check_web "$url"
if ! cloud_run update-traffic "$service" --to-revisions="$candidate=100" || ! check_web "$origin"; then
  echo "Restoring $previous"
  cloud_run update-traffic "$service" --to-revisions="$previous=100"
  exit 1
fi
echo "Released $candidate"
