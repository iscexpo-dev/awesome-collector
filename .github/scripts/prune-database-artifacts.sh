#!/usr/bin/env bash
set -euo pipefail

artifact_ids="$(
  gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts?per_page=100" \
    --paginate \
    --jq ".artifacts[] | select(.name == \"awesome-sqlite\" and .workflow_run.id != ${GITHUB_RUN_ID}) | .id"
)"

if [[ -z "$artifact_ids" ]]; then
  exit 0
fi

while IFS= read -r artifact_id; do
  [[ -z "$artifact_id" ]] && continue
  gh api --method DELETE \
    "repos/${GITHUB_REPOSITORY}/actions/artifacts/${artifact_id}"
done <<< "$artifact_ids"
