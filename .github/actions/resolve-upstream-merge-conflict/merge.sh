#!/usr/bin/env bash
set -euo pipefail

if [[ ! "$UPSTREAM_REPOSITORY" =~ ^[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}$ ||
      "${UPSTREAM_REPOSITORY#*/}" == . || "${UPSTREAM_REPOSITORY#*/}" == .. ]]; then
  echo '::error::upstream-repository must be a GitHub owner/repo'
  exit 1
fi
if [[ "$UPSTREAM_REF" == -* ]] || ! git check-ref-format --allow-onelevel "$UPSTREAM_REF"; then
  echo '::error::upstream-ref must be a branch, tag, or commit'
  exit 1
fi
if [[ "$UPDATE_SUBMODULES" != true && "$UPDATE_SUBMODULES" != false ]]; then
  echo '::error::update-submodules must be true or false'
  exit 1
fi

fork_sha=$(git rev-parse --verify 'HEAD^{commit}')
existing_conflicts=$(git ls-files -u)
if [[ -n "$existing_conflicts" ]]; then
  echo '::error::The checkout already has unresolved merge entries'
  exit 1
fi

git fetch --tags -- "https://github.com/${UPSTREAM_REPOSITORY}.git" "$UPSTREAM_REF"
upstream_sha=$(git rev-parse --verify 'FETCH_HEAD^{commit}')
printf 'fork-sha=%s\nupstream-sha=%s\n' "$fork_sha" "$upstream_sha" >> "$GITHUB_OUTPUT"

if git -c 'user.name=github-actions[bot]' \
       -c 'user.email=41898282+github-actions[bot]@users.noreply.github.com' \
       merge --no-commit --no-ff FETCH_HEAD; then
  if [[ "$UPDATE_SUBMODULES" == true ]]; then
    git submodule update --init --recursive
  fi
  printf 'source-short-sha=%s\n' "$(git rev-parse --short FETCH_HEAD)" >> "$GITHUB_OUTPUT"
else
  merge_status=$?
  if unmerged=$(git ls-files -u) && [[ -n "$unmerged" && "$fork_sha" == "$GITHUB_SHA" ]]; then
    if [[ "$GITHUB_RUN_ID" =~ ^[1-9][0-9]*$ ]] &&
       event_dir=$(mktemp -d "$RUNNER_TEMP/upstream-merge-conflict.XXXXXX") &&
       printf '{"fork_sha":"%s","upstream_sha":"%s","run_id":%s}\n' \
         "$fork_sha" "$upstream_sha" "$GITHUB_RUN_ID" > "$event_dir/codex-event.json" &&
       printf 'event-path=%s\n' "$event_dir/codex-event.json" >> "$GITHUB_OUTPUT"; then
      echo 'Recorded unresolved merge for Codex event upload'
    else
      echo '::error::Could not write the merge conflict event'
    fi
  fi
  exit "$merge_status"
fi
