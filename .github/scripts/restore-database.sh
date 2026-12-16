#!/usr/bin/env bash
set -euo pipefail

mkdir -p data/database

latest_run_id="$(
  gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts?per_page=100" \
    --paginate \
    --jq '.artifacts[] | select(.name == "awesome-sqlite" and (.expired | not)) | [.created_at, .workflow_run.id] | @tsv' \
    | sort -r \
    | head -n 1 \
    | cut -f 2
)"

if [[ -n "$latest_run_id" ]]; then
  gh run download "$latest_run_id" \
    --repo "$GITHUB_REPOSITORY" \
    --name awesome-sqlite \
    --dir data/database
elif [[ -f data/database/awesome.sqlite ]]; then
  echo "No database artifact found; using the checked-in bootstrap database."
else
  echo "::error::No database artifact or checked-in bootstrap database is available."
  exit 1
fi

if [[ ! -f data/database/awesome.sqlite ]]; then
  echo "::error::Restored database artifact did not contain awesome.sqlite."
  exit 1
fi
