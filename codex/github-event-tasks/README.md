# GitHub event tasks

The [template](../github-event-tasks.tf) runs GitHub subscriptions through the workspace agent. Merge conflict polling runs at startup and every five minutes using the App Server and Codex identity set up by the [Codex module](../modules.tf). Workflow maintenance runs at startup and daily at 03:17 UTC.

## Configure a workspace

1. Put the GitHub token in `~/.config/github-event-tasks/github-token` with mode `0600`. Merge conflict discovery needs **Actions: Read**. Workflow maintenance needs **Actions: Read/Write** and **Metadata: Read** on the eligible repositories. The merge handler fetches Git commits from public GitHub URLs.
2. Set **GitHub event subscriptions** (`github_event_subscriptions`) in the workspace. Enter one `owner/repo` per line, followed by one or more space-separated event names. For workflow maintenance on all repositories owned by the token's account, use `@me KeepWorkflowsAlive`.

   ```text
   treyturner/O_C-Phazerville ResolveUpstreamMergeConflict KeepWorkflowsAlive
   @me KeepWorkflowsAlive
   ```

3. Turn on **GitHub event tasks** (`github_event_tasks`) and rebuild the workspace. It defaults off. To stop polling, clear the switch and rebuild.

Blank lines and `#` comments are allowed. Repeated repo lines combine their event lists. The poller logs and skips unknown events and continues with supported subscriptions. Configuration and ledgers are scoped to each workspace.

## ResolveUpstreamMergeConflict

Subscribe a GitHub fork whose workflow publishes this event. The [reusable merge action](../../.github/actions/resolve-upstream-merge-conflict/README.md) fetches and merges the selected upstream and uploads the conflict event. The poller uses the fork's GitHub parent as upstream and checks that the failed attempt came from `.github/workflows/upstream-merge.yml` on the fork's default branch.

For Phazerville, the poller expects `.github/workflows/firmware.yml` on `main` and also accepts the legacy `phazerville-merge-conflict-<run_attempt>` artifact with `phazerville-merge-conflict.json`. Its chat asks for the firmware and build-request checks specific to that repo.

The poller verifies both commits, recreates the merge in `~/dev/<repo>-conflict-<key>`, and starts a native Codex chat for that worktree. Each repo and event has a home-volume ledger under `~/.local/state/github-event-tasks/`, with the existing Phazerville ledger at `~/.local/state/phazerville-conflicts/`. Coder logs the outcome and task link. If a thread-creation reply is lost, the next poll reconciles by worktree. An unresolved create or turn stays pending for review.

### Pull request resolution

New tasks run with Full Access inside the Coder workspace. The live task stops for input if it cannot validate the resolution. Otherwise it pushes a resolution branch to the subscribed fork, opens a PR with the checks it ran, and waits for applicable CI. It requests `@codex review`, addresses findings, and repeats CI and review for each updated head.

The workspace needs an authenticated `gh` user that can push, open PRs, request [Codex GitHub reviews](https://learn.chatgpt.com/docs/third-party/github), and merge in the subscribed fork. The poller's token file supplies the separate discovery credential. The fork and target branch must allow merge commits. Connect the fork to Codex review before enabling the workspace. GitHub's required checks, approvals, and merge rules still apply.

The installed PR gate runs from the resolution worktree and verifies that the PR head contains both the original fork and upstream commits. It reuses the review request for a given head, waits for a Codex approval or clean review that identifies that commit, rechecks CI and the base, and asks GitHub to merge that exact head using a merge commit. A reaction alone leaves the task waiting for a commit-specific verdict. If the workspace stops during review, open the native task to resume the PR loop.

Keeping the upstream commit in the fork's history lets later scheduled runs recognize an already integrated tip. A later upstream update can use the integrated revision as its merge base. This also applies to resolutions that leave the fork's files unchanged.

## Replay a fixture

Pass the extracted JSON for a failed GitHub run attempt. Replay uses a separate ledger and creates a real Full Access native chat in a `~/dev/<repo>-replay-<key>` worktree with local-only resolution instructions. Omit `--repo` to replay Phazerville.

```sh
uv run --script github-event-tasks/poll.py --replay /path/to/conflict.json --repo treyturner/O_C-Phazerville --attempt 1
```

Running the same command again reconciles or updates the existing replay entry.

## KeepWorkflowsAlive

Subscribe individual repositories with `owner/repo KeepWorkflowsAlive`, or use `@me KeepWorkflowsAlive` to include repositories owned by the authenticated user, including future repositories accessible to that token. Organization and collaborator repositories require explicit subscriptions. Overlapping entries are scanned once. Remove the applicable entries and rebuild the workspace to opt out. When `@me` is present, it covers owned repositories even if their explicit entries are removed.

The handler skips archived repositories and only enables workflows that GitHub reports as `disabled_inactivity`. It checks state immediately before enabling and verifies `active` afterward. GitHub's enable API has no atomic state check, so a manual disable that occurs between the final read and enable could be overridden. Maintenance changes workflow state only. It uses no App Server connection, tasks, worktrees, workflow dispatches, or Contents write permission.

The daily script logs restored workflows and failures with the repository and operation. Failed operations remain eligible on the next startup or daily pass. A rate limit postpones maintenance until a later pass after GitHub's retry deadline. A stopped workspace scans again when it starts.

To preview a subscription from this repository's root, run the same handler in dry-run mode. The output includes `workflow_would_enable` for each eligible workflow.

```sh
export GITHUB_EVENT_SUBSCRIPTIONS_B64="$(printf '%s\n' 'owner/repo KeepWorkflowsAlive' | base64 -w0)"
uv run --script codex/github-event-tasks/poll.py --keep-workflows-alive --dry-run
```
