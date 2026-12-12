# Merge upstream and report conflicts

Use this composite action after checking out a fork. It fetches the selected upstream ref, runs `git merge --no-commit --no-ff`, and leaves the merged checkout ready for the caller's build. Set `update-submodules: 'true'` if the merge can change submodule revisions.

On a failed merge with unresolved index entries, the action preserves the merge failure and uploads a `ResolveUpstreamMergeConflict` event on the repository's default branch. The checkout must match the run's head SHA. Checkout errors, fetch errors, and later build failures produce no event. [Configure a Coder subscription](../../../codex/github-event-tasks/README.md).

## Usage

This Phazerville example checks out the fork, resolves upstream `T32` to a commit, and passes the selected repository and commit from that step to the action. The following build step can read `source-short-sha`. Use `.github/workflows/firmware.yml` for Phazerville. For another fork, use `.github/workflows/upstream-merge.yml` and select that fork's GitHub parent.

```yaml
name: Build against upstream
on:
  workflow_dispatch:
  schedule:
    - cron: '17 9 * * *'

permissions:
  contents: read

jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with:
          fetch-depth: 0
          persist-credentials: false

      - name: Select upstream commit
        id: source
        shell: bash
        run: |
          repository=djphazer/O_C-Phazerville
          ref=$(git ls-remote --exit-code "https://github.com/$repository.git" refs/heads/T32 | cut -f1)
          printf 'repository=%s\nref=%s\n' "$repository" "$ref" >> "$GITHUB_OUTPUT"

      - name: Merge upstream
        id: merge
        uses: treyturner/codercom-templates/.github/actions/resolve-upstream-merge-conflict@main
        with:
          upstream-repository: ${{ steps.source.outputs.repository }}
          upstream-ref: ${{ steps.source.outputs.ref }}
          update-submodules: 'true'

      - name: Build merged source
        env:
          SOURCE_SHORT_SHA: ${{ steps.merge.outputs.source-short-sha }}
        run: |
          echo "Building merged source at upstream $SOURCE_SHORT_SHA"
          # Run your build here.
```

The action also outputs `fork-sha` and `upstream-sha` after fetching. When the action publishes an event, the artifact is named `codex-event-ResolveUpstreamMergeConflict-<run_attempt>` and contains one `codex-event.json` file with `fork_sha`, `upstream_sha`, and numeric `run_id`.
