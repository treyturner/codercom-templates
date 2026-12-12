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

Subscribe a GitHub fork whose workflow publishes this event. The poller uses the fork's GitHub parent as upstream and checks that the failed attempt came from `.github/workflows/upstream-merge.yml` on the fork's default branch. The producer should upload `codex-event-ResolveUpstreamMergeConflict-<run_attempt>` containing one `codex-event.json` with `fork_sha`, `upstream_sha`, and numeric `run_id`. Upload only if `git merge` fails with unresolved index entries. Gate the upload on the producing fork and the exact default branch ref, and let the merge step retain its failure status.

Phazerville already uses `.github/workflows/firmware.yml` on `main` and can keep emitting `phazerville-merge-conflict-<run_attempt>` with `phazerville-merge-conflict.json`. Its chat also asks for the firmware and build-request checks specific to that repo.

The poller verifies both commits, recreates the merge in `~/dev/<repo>-conflict-<key>`, and starts a native Codex chat for that worktree. Each repo and event has a home-volume ledger under `~/.local/state/github-event-tasks/`, with the existing Phazerville ledger at `~/.local/state/phazerville-conflicts/`. Coder logs the outcome and task link. If a thread-creation reply is lost, the next poll reconciles by worktree. An unresolved create or turn stays pending for review.

## Replay a fixture

Pass the extracted JSON for a failed GitHub run attempt. Replay uses a separate ledger and creates a real native chat in a `~/dev/<repo>-replay-<key>` worktree. Omit `--repo` to replay Phazerville.

```sh
uv run --script github-event-tasks/poll.py --replay /path/to/conflict.json --repo treyturner/O_C-Phazerville --attempt 1
```

Running the same command again reconciles or updates the existing replay entry.
