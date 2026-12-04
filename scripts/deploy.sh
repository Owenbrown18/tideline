#!/bin/bash
# Deploy from the laptop: build the image, push it, point both functions at it.
# The same steps .github/workflows/deploy.yml runs.
#
#   aws sso login --profile sitewatch
#   scripts/deploy.sh
set -euo pipefail

export AWS_PROFILE=${AWS_PROFILE:-sitewatch}
export AWS_REGION=${AWS_REGION:-ca-central-1}
REGISTRY=053578820490.dkr.ecr.${AWS_REGION}.amazonaws.com
REPO=${REGISTRY}/sitewatch
TAG=$(git rev-parse --short HEAD)
if [ -n "$(git status --porcelain)" ]; then
  echo "uncommitted changes: commit first, so the tag names exactly this code" >&2
  exit 1
fi

log() { echo "{\"event\":\"deploy\",\"step\":\"$1\",\"tag\":\"$TAG\"}"; }

log build
aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
# --provenance=false: Lambda accepts a plain image, not a multi-part image index.
docker buildx build --quiet --platform linux/arm64 --provenance=false -t "$REPO:$TAG" --push . >/dev/null

for fn in tideline-run tideline-web tideline-demo; do
  if ! aws lambda get-function --function-name "$fn" >/dev/null 2>&1; then
    log "skip_$fn (not created yet: terraform apply creates it)"
    continue
  fi
  log "update_$fn"
  aws lambda update-function-code --function-name "$fn" --image-uri "$REPO:$TAG" >/dev/null
  aws lambda wait function-updated-v2 --function-name "$fn"
done

# New code may bring a new migration: apply it now, not at the next run, so the
# dashboard never reads a database older than its code expects.
log migrate
out=$(mktemp)
aws lambda invoke --function-name tideline-run --cli-binary-format raw-in-base64-out \
  --payload '{"task":"migrate"}' "$out" --query FunctionError --output text | grep -qv Unhandled
cat "$out"; echo

# The demo keeps its own database (showcase.db), which the migrate above never
# touches. Rebuild it with the new code now: otherwise a change to the
# database's shape breaks the demo until the 6:00 rebuild (Dec 4 2026: every
# page answered 500 until it was rebuilt by hand). It takes about a minute.
if aws lambda get-function --function-name tideline-demo >/dev/null 2>&1; then
  log rebuild_demo
  aws lambda invoke --function-name tideline-demo --cli-binary-format raw-in-base64-out \
    --cli-read-timeout 300 --payload '{"task":"showcase"}' "$out" \
    --query FunctionError --output text | grep -qv Unhandled
  cat "$out"; echo
fi

log health
# Fixed addresses rather than `terraform output`, so a deploy works from any
# checkout, including a fresh worktree where Terraform was never initialised.
demo="${DEMO_URL:-https://tideline.obwebdesign.ca/}"
for url in "${DASHBOARD_URL:-https://status.obwebdesign.ca/}healthz" "${demo}healthz" "$demo"; do
  # /healthz never reads the database; the demo's front page, which needs no
  # sign-in, does, so a deploy that breaks the pages can't pass (Dec 4 2026).
  code=$(curl -s -o /dev/null -w '%{http_code}' "$url")
  [ "$code" = 200 ] || { echo "$url answered $code" >&2; exit 1; }
done
log done
