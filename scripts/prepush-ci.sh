#!/usr/bin/env bash
set -euo pipefail

zero="0000000000000000000000000000000000000000"
local_ref="${PRE_COMMIT_TO_REF:-}"
remote_branch="${PRE_COMMIT_REMOTE_BRANCH:-}"

if [[ "$local_ref" == "$zero" ]]; then
  exit 0
fi

mode="pr"
case "$remote_branch" in
  refs/heads/main|refs/heads/develop|main|develop)
    mode="full"
    ;;
  "")
    current_branch="$(git symbolic-ref --short -q HEAD || true)"
    if [[ "$current_branch" == "main" || "$current_branch" == "develop" ]]; then
      mode="full"
    fi
    ;;
esac

exec bash scripts/ci-local.sh "--mode=$mode" --if-needed
