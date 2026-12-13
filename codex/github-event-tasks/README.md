# GitHub event tasks

The [template](../github-event-tasks.tf) uses the existing workspace agent to poll GitHub at startup and every five minutes. It uses the App Server and Codex identity set up by the [Codex module](../modules.tf).

## Configure a workspace

1. Put a GitHub token with **Actions: Read-only** access to the subscribed repositories in `~/.config/github-event-tasks/github-token` with mode `0600`. The merge handler fetches Git commits from public GitHub URLs.
2. Set **GitHub event subscriptions** (`github_event_subscriptions`) in the workspace. Enter one `owner/repo` per line, followed by one or more space-separated event names.

   ```text
   treyturner/O_C-Phazerville ResolveUpstreamMergeConflict
   treyturner/SomeOtherRepo ResolveUpstreamMergeConflict SomeOtherEventWeDontYetHandle
   ```

3. Turn on **GitHub event tasks** (`github_event_tasks`) and rebuild the workspace. It defaults off. To stop polling, clear the switch and rebuild.

Blank lines and `#` comments are allowed. Repeated repo lines combine their event lists. The poller logs and skips unknown events and continues with supported subscriptions. Configuration and ledgers are scoped to each workspace.

## ResolveUpstreamMergeConflict

Subscribe a GitHub fork whose workflow publishes this event. The [reusable merge action](../../.github/actions/resolve-upstream-merge-conflict/README.md) fetches and merges the selected upstream and uploads the conflict event. The poller uses the fork's GitHub parent as upstream and checks that the failed attempt came from `.github/workflows/upstream-merge.yml` on the fork's default branch.

For Phazerville, the poller expects `.github/workflows/firmware.yml` on `main` and also accepts the legacy `phazerville-merge-conflict-<run_attempt>` artifact with `phazerville-merge-conflict.json`. Its chat asks for the firmware and build-request checks specific to that repo.

The poller verifies both commits, recreates the merge in `~/dev/<repo>-conflict-<key>`, and starts a native Codex chat for that worktree. Each repo and event has a home-volume ledger under `~/.local/state/github-event-tasks/`, with the existing Phazerville ledger at `~/.local/state/phazerville-conflicts/`. Coder logs the outcome and task link. If a thread-creation reply is lost, the next poll reconciles by worktree. An unresolved create or turn stays pending for review.

### Pull request resolution

New tasks run with Full Access inside the Coder workspace. The live task stops for input if it cannot validate the resolution. Otherwise it pushes a resolution branch to the subscribed fork, opens a PR with the checks it ran, and waits for applicable CI. It requests `@codex review`, addresses findings, and repeats CI and review for each updated head.

The workspace needs an authenticated `gh` user that can push, open PRs, request [Codex GitHub reviews](https://learn.chatgpt.com/docs/third-party/github), and merge in the subscribed fork. The Actions read-only token remains the poller's discovery credential. The fork and target branch must allow merge commits. Connect the fork to Codex review before enabling the workspace. GitHub's required checks, approvals, and merge rules still apply.

The installed PR gate runs from the resolution worktree and verifies that the PR head contains both the original fork and upstream commits. It reuses the review request for a given head, waits for a Codex approval or clean review that identifies that commit, rechecks CI and the base, and asks GitHub to merge that exact head using a merge commit. A reaction alone leaves the task waiting for a commit-specific verdict. If the workspace stops during review, open the native task to resume the PR loop.

Keeping the upstream commit in the fork's history lets later scheduled runs recognize an already integrated tip. A later upstream update can use the integrated revision as its merge base. This also applies to resolutions that leave the fork's files unchanged.

## Replay a fixture

Pass the extracted JSON for a failed GitHub run attempt. Replay uses a separate ledger and creates a real Full Access native chat in a `~/dev/<repo>-replay-<key>` worktree with local-only resolution instructions. Omit `--repo` to replay Phazerville.

```sh
uv run --script github-event-tasks/poll.py --replay /path/to/conflict.json --repo treyturner/O_C-Phazerville --attempt 1
```

Running the same command again reconciles or updates the existing replay entry.
