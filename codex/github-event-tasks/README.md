# GitHub event tasks

The [template](../github-event-tasks.tf) runs GitHub subscriptions through the workspace agent. Merge conflict and container build polling run at startup and every 15 minutes using the App Server and Codex identity set up by the [Codex module](../modules.tf). Workflow maintenance runs at startup and daily at 03:17 UTC.

## Configure a workspace

1. Configure the credentials for the subscriptions you use. Merge conflict discovery and workflow maintenance read `~/.config/github-event-tasks/github-token` with mode `0600`. Merge conflict discovery needs Actions read access and fetches Git commits from public GitHub URLs. Workflow maintenance needs Actions read and write access and Metadata read access. Container builds, dependency stacks, and security alerts use the GitHub App described below.
2. Set **GitHub event subscriptions** (`github_event_subscriptions`) in the workspace. Enter one `owner/repo` per line, followed by one or more space-separated event names. For workflow maintenance on all repositories owned by the token's account, use `@me KeepWorkflowsAlive`.

   ```text
   treyturner/O_C-Phazerville ResolveUpstreamMergeConflict KeepWorkflowsAlive
   treyturner/docker-xeRAbora RepairUpstreamContainerBuild
   @me KeepWorkflowsAlive
   ```

3. Turn on **GitHub event tasks** (`github_event_tasks`) and rebuild the workspace. It defaults off. To stop polling, clear the switch and rebuild.

Blank lines and `#` comments are allowed. Repeated repo lines combine their event lists. The poller logs and skips unknown events and continues with supported subscriptions. Configuration and ledgers are scoped to each workspace.

### WatchOwnedRepos

The optional `@me WatchOwnedRepos` subscription reports Watch candidates on the regular GitHub event schedule. It can share the `@me` row with `KeepWorkflowsAlive`. Each pass uses the existing workspace credential to enumerate owned repositories and read GraphQL Watch state. It verifies the same owner account with a dedicated classic PAT whose only scope is `notifications`. Save the PAT in the owner's password manager and place a copy in the owner-owned, mode-0600 regular file `~/.config/github-event-tasks/notifications-token`.

Candidates must be owned originals that are neither archived nor disabled. To preserve explicit choices, put one `OWNER/REPO` per line in the optional mode-0600 `~/.config/github-event-tasks/watch-owned-exclusions` file. Blank lines and comments are accepted. The worker preserves watched, ignored, and custom settings. A candidate needs GraphQL `UNSUBSCRIBED`, confirmed repository access with the notifications credential, and a missing REST subscription. An unavailable or conflicting state does not qualify.

Preview all visible owned repositories or supply `--repo OWNER/REPO` to check one. The scheduled subscription always previews. After separate approval for a specific repository, an explicit command applies Watch and reads it back.

```sh
github-event-tasks --watch-owned-repos --dry-run
github-event-tasks --watch-owned-repos --dry-run --repo treyturner/homelab
github-event-tasks --watch-owned-repos --apply-watch --repo treyturner/homelab
```

Before updating a running workspace, the same read-only preview is available through `uv run --script codex/github-event-tasks/poll.py` with the preview arguments. The single-target command takes a fresh reading before the PUT and confirms subscribed and unignored state afterward. GitHub does not document an atomic read-and-update endpoint for Watch. Avoid changing the same repository's settings concurrently. If readback is unavailable after a PUT, inspect the repository's current setting before another attempt.

### Completed task cleanup

Once the merge's required target-branch workflows pass and the Codex task is idle, the poller deletes the merged PR branches using their confirmed heads, removes the task-created checkout and its local merged branches, and archives the native task. Dependabot cleanup includes its merged source, integration, and tracked follow-up PRs. Upstream merge cleanup requires the subscribed workflow to pass on the exact merge commit using a push, schedule, or manual dispatch trigger. All observed push workflows on that commit must independently pass. Workflow maintenance and local fixture replays have no task cleanup.

The poller rechecks merge ancestry on the target branch and leaves a checkout with uncommitted changes, untracked files, or unmerged local refs available for review. Confirmed merged remote branches can still be removed in that case. Remote branches that have advanced since merge are preserved. Existing unrelated checkouts are outside this cleanup. Ignored build output and Codex's generated turn-diff refs inside a disposable checkout are removed with it. Recorded older completions are eligible after their target checks are reverified. Cleanup failures are logged and retried on subsequent polls, without blocking new Dependabot batches.

### Pause from the workspace CLI

Run the installed command inside the workspace to pause or resume without rebuilding.

```sh
github-event-tasks --pause
github-event-tasks --status
github-event-tasks --resume
```

The pause override persists on the workspace home volume across restarts. Each scheduled handler logs `github_event_poll_disabled_override` with its name when it wakes up and skips a pass. A pass already underway can finish. After resuming, handlers run on their next scheduled wake or at workspace startup.

The workers share a 240-second pass budget and give each repository up to 80 seconds inside it. Each schedule persists a rotating starting repository so a slow repository cannot always go first. Isolated lockfile resolution gets up to 60 seconds within that repository's budget. Rate-limit deadlines persist by credential and are shared across workers using that credential. Installation cooldowns survive token rotation.

`github-event-tasks --status --repo OWNER/REPO` reads the workspace pause flag, App Server socket, cooldowns, and matching ledgers. Pending entries show their phase age when the ledger has a timestamp and an available reason. Restore the socket or wait for an indicated cooldown, resume polling if paused, then allow the next scheduled pass to reconcile. If a start remains ambiguous, inspect the native task and Coder script logs from the reported ledger. Keep the ledger and checkout so the next pass can recover any accepted thread or turn by identity.

## RepairUpstreamContainerBuild

Install the reviewed policy below before enabling **GitHub event tasks** or adding a row to **GitHub event subscriptions**. The existing xeRAbora row is

```text
treyturner/docker-xeRAbora RepairUpstreamContainerBuild
```

Include each subscribed repository in the GitHub App installation. The discovery token has read access to Metadata, Actions, Pull requests and Contents. Verified branch cleanup uses a separate Contents write token. If the installation denies cleanup, the worker keeps the checkout and retries on a later pass. Preview with the installed CLI after updating the template, or run `uv run --script codex/github-event-tasks/poll.py` with the same arguments from a checkout. A preview reads GitHub without creating a ledger, worktree or chat.

```sh
github-event-tasks --preview-container-builds --repo treyturner/docker-xeRAbora
```

The poller checks open, non-draft PRs from a branch in the subscribed repository targeting its default branch. The legacy convention is `automation/<project>-vX.Y.Z` or `automation/vX.Y.Z`. The only PR change must advance the root Dockerfile's `ARG UPSTREAM_REF` to that stable tag in place. Moving the argument between stages does not qualify. It checks the latest `pull_request` run of `pull-request.yml` for that PR and commit. The run, **Build and test** job and **Run ./.github/actions/build-test** step must all have failed on the current attempt. GitHub reports the composite action as one step, so this also covers failures inside its setup. A separate checkout failure, canceled run, unrelated job or successful rerun does not qualify. The scheduled updater may exit successfully after leaving the PR open.

The handler starts one full-access Codex chat per repository, PR number and failed head. It checks out the exact commit under `~/dev`, links the failed job, and asks for a minimal local repair and validation on every configured platform. The repair worker leaves a local diff. Only the authorized coordinator can advance the existing PR after rechecking its original failed head. The poller persists request and chat IDs under `~/.local/state/github-event-tasks/OWNER/REPO/RepairUpstreamContainerBuild/`. It reconciles uncertain starts across restarts before looking up GitHub credentials, so installation or discovery outages leave native reconciliation available. Starting a new turn requires fresh evidence of the failure. A draft PR can qualify again on the same commit when marked ready. The handler uses the existing cleanup checks after a verified merge and green trunk CI.

If the App Server explicitly rejects a thread or turn start as overloaded (`-32001`), the poller logs `app_server_overloaded` and saves a retry deadline. The delay varies randomly between half and all of a 15-minute window. Consecutive rejections double the window up to one hour. On the first eligible poll after the deadline, the handler rechecks the PR and failed job and reuses any confirmed thread. A timeout or disconnect still requires confirmation of what the server accepted before the poller can proceed.

All chat handlers cap each App Server WebSocket message at 4 MiB and each RPC reply wait at 20 seconds, within the pass budget. The limit accommodates ordinary full thread reads on workspace versions that lack paginated history. A reply above the cap records the method and limit in the pending diagnostic and leaves the ledger in its current phase. Inspect the native task and its recent turns before taking manual action.

### Required v1 receipt policies

xeRAbora and OpenClaw refuse discovery if their policy is missing or incomplete. Save lowercase keys in the private, mode-0600 file `~/.config/github-event-tasks/container-builds.json`. The two entries below illustrate the combined file. Replace the placeholder with the full reviewed OpenClaw **main** SHA. Staging the file for preview adds no subscription.

```json
{
  "treyturner/docker-xerabora": {
    "result_contract": "container-result.v1",
    "result_role": "xerabora",
    "producer_id": "1878152",
    "caller_revision": "0c453df68ad0e8867ebbda79856c5b28e7f7b528"
  },
  "treyturner/openclaw": {
    "result_contract": "container-result.v1",
    "result_role": "openclaw",
    "producer_id": "1878152",
    "caller_revision": "<reviewed OpenClaw main SHA>",
    "branch_prefix": "ci/openclaw-",
    "workflow": ".github/workflows/build-push.yml"
  }
}
```

```sh
github-event-tasks --preview-container-builds --repo treyturner/openclaw --container-policy "$staged"
github-event-tasks --preview-container-builds --repo treyturner/docker-xeRAbora --container-policy "$staged"
```

The reader verifies the producer on the PR, PR run and updater attempt, the ordered test merge, reviewed workflow and executable inputs, and the current run's role artifacts. It requires an original `container-request-v1-pr-<number>-<head>` from a successful main updater prepare job, even if the later wait failed. Missing, stale, contradictory, expired or unclassified evidence cannot authorize a task. The handler rechecks the public stable release ID and peeled tag without sending installation credentials. Re-review changes to caller and producer inputs before advancing their policy SHA.

* xeRAbora requires the single increasing Dockerfile pin on `automation/xerabora-vX.Y.Z` and a classified build/source or test/assertion failure with ordered amd64 and arm64 results. The PR report proves a tag, not the historical source checkout. Reproduce on the requested commit before editing. The independent main delivery check still requires the actual commit.
* OpenClaw requires one increasing numeric line in `.github/openclaw-version` on `ci/openclaw-X.Y.Z`. The two native reports must match the requested release commit and gateway digest. Only a verified incompatible browser file or an explicit gateway or browser smoke assertion can qualify. Pull errors, generic build failures, separate sandbox and nested Compose failures cannot. Both matrix jobs must have current-attempt evidence. If a partial rerun leaves incomplete evidence, the reader defers. One chat covers all affected roles.

### Reviewed repair handoff

Keep the original request and pin commit. Use a normal fast-forward repair commit on the same branch. Reproduce against the original sources, review the exact delta independently and require current green PR checks, including sandbox and Compose for OpenClaw. From the reviewed `treyturner/gha` checkout, verify the owner-requested OpenAI App review before merge.

```sh
python3 actions/container-publish/check-review.py "$repo" "$number" "$head"
```

This is a read-only review check. Recheck the request, base, head, CI and reviewed delta separately. Keep ordinary pin-only updater merges unchanged. The coordinator handles repaired heads with the existing repository merge strategy, verifies the integrated tree and main qualification, and checks published digests before closeout. The handler grants no authority to push, merge or release. To disable enrollment remove the affected subscription first, preserve ledgers and check outstanding native work before restoring a compatible policy and reader.

### Other container repositories

Repositories following the same conventions need only a subscription. For different conventions, optionally override these defaults per lowercase repository in `~/.config/github-event-tasks/container-builds.json`. Use the exact job and step names from the Actions jobs API. `workflow` identifies the trunk workflow required for cleanup. Keep only the fields that differ.

```json
{
  "example/docker-widget": {
    "branch_prefix": "releases/widget-",
    "version_arg": "WIDGET_VERSION",
    "pr_workflow": "ci.yml",
    "job": "Container CI",
    "step": "Build and smoke test",
    "workflow": ".github/workflows/publish.yml"
  }
}
```

## ResolveUpstreamMergeConflict

Subscribe a GitHub fork whose workflow publishes this event. The [reusable merge action](../../.github/actions/resolve-upstream-merge-conflict/README.md) fetches and merges the selected upstream and uploads the conflict event. The poller uses the fork's GitHub parent as upstream and checks that the failed attempt came from `.github/workflows/upstream-merge.yml` on the fork's default branch.

For Phazerville, the poller expects `.github/workflows/firmware.yml` on `main` and also accepts the legacy `phazerville-merge-conflict-<run_attempt>` artifact with `phazerville-merge-conflict.json`. Its chat asks for the firmware and build-request checks specific to that repo.

The poller verifies both commits, recreates the merge in `~/dev/<repo>-conflict-<key>`, and starts a native Codex chat for that worktree. Each repo and event has a home-volume ledger under `~/.local/state/github-event-tasks/`, with the existing Phazerville ledger at `~/.local/state/phazerville-conflicts/`. Coder logs the outcome and task link. If a thread-creation reply is lost, the next poll reconciles by worktree. An unresolved create or turn stays pending for review.

### Pull request resolution

New tasks run with Full Access inside the Coder workspace. The live task stops for input if it cannot validate the resolution. Otherwise it pushes a resolution branch to the subscribed fork, opens a PR with the checks it ran, and waits for applicable CI. It requests `@codex review`, addresses findings, and repeats CI and review for each updated head.

Enabling merge or container repair authorizes a Full Access chat that can access the workspace's files and credentials. The poller's scoped App tokens constrain its own requests. Local-only instructions guide chat behavior.

The workspace needs an authenticated `gh` user that can push, open PRs, request [Codex GitHub reviews](https://learn.chatgpt.com/docs/third-party/github), and merge in the subscribed fork. The poller's token file supplies the separate discovery credential. The fork and target branch must allow merge commits. Connect the fork to Codex review before enabling the workspace. GitHub's required checks, approvals, and merge rules still apply.

The installed PR gate runs from the resolution worktree and verifies that the PR head contains both the original fork and upstream commits. It reuses the review request for a given head, waits for a Codex approval or clean review receipt that identifies that commit, rechecks CI and the base, and asks GitHub to merge that exact head using a merge commit. A newer finding blocks an earlier approval. If the workspace stops during review, open the native task to resume the PR loop.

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

## StackDependabotUpdates

This subscription is opt-in per repository. It runs at workspace startup and every 15 minutes. The initial policies cover the repositories below. Start with one line for a pilot.

```text
treyturner/beets-plugins StackDependabotUpdates
treyturner/treyturner.info-astro StackDependabotUpdates
treyturner/nurevolution.net StackDependabotUpdates
lowerduckpond-net/lowerduckpond.net StackDependabotUpdates
```

Use a dedicated GitHub App installed on the repositories you enroll. Put its numeric App ID and PEM private key in the workspace at `~/.config/github-event-tasks/dependabot-app-id` and `~/.config/github-event-tasks/dependabot-app.pem` with mode `0600`. Each minted token is scoped to a single enrolled repository and the operation's permission profile.

| Operation | Requested permissions in addition to Metadata read |
| --- | --- |
| Stack preview | Contents and Pull requests read |
| Stack discovery and CI | Contents, Pull requests, Actions, Checks, and Commit statuses read |
| Stack or follow-up publication | Contents, Pull requests, and Workflows write |
| Update an existing stack PR or mark a follow-up ready | Pull requests write |
| Merge a checked stack or clean up a verified branch | Contents write |
| Container discovery and preview | Contents, Pull requests, and Actions read |
| Alert preview | Contents, Pull requests, and Dependabot alerts read |
| Alert discovery and CI | Contents, Pull requests, Dependabot alerts, Actions, and Checks read |
| Alert publication | Contents and Pull requests write |

Workflow file pins and reviewed follow-up PRs can contain changes under `.github/workflows/`, so the stack publication token requests Workflows write. GitHub requires Contents write for the merge endpoint and Pull requests write to create a PR. [GitHub App permissions reference](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps), [pull request API](https://docs.github.com/en/rest/pulls/pulls)

The poller snapshots verified Dependabot commits after the open set and base have been stable for ten minutes. It starts one native Codex task per batch. With one eligible PR, it works directly on that PR. With multiple eligible PRs, it opens an integration PR. It merges once the required workflows and reported checks are green for the PR head and the base and source heads still match. Routine version bumps in the supported manifests, lockfiles, and existing GitHub Actions references need only the repository's normal CI and merge rules. Broader edits stay local for review.

The App Server task receives links and local excerpts for failed CI attempts and can commit a repair in its checkout. The poller retests routine repairs on the same PR. For a single PR, it can bring the checkout up to date with `main` and publishes only fast-forward updates of the Dependabot branch. If another actor changes the branch, the poller retires the checkout and leaves the original PR open. After merging, it watches workflows on the merge SHA, including Pages deployment for Astro and Verify plus the downstream deployment for nurevolution.net. Merge the nurevolution.net deploy run-name change before enrolling that repository. Its deploy run name provides the triggering Verify run ID, attempt, and source SHA.

For nurevolution.net, a later production deployment can release a monitoring batch after a post-merge failure. The poller verifies that the current `main` tip strictly descends from the original merge, preserves every changed batch path and the trusted workflow definitions, and passed exact-head Verify and CodeQL. It matches the publication and promotion jobs to their exact attempts, the latest successful production deployment and status, and the public health endpoint's running release. It rechecks those pointers and the idle task before recording `superseding_deployment` in the batch ledger. A confirmed merged repair keeps its ordinary monitoring path.

The same ledger commit marks the batch `superseded` and records any unsent obsolete notices as `suppressed_by_superseding_deployment`. An uncertain thread, repair, or notice holds the decision for a later poll. Retained informational notices can reach only the existing idle task with a read-only turn. The old repair PR, checkout, and task are retained. On the next poll, ordinary settlement and security-alert precedence apply to the next batch. Deployment evidence uses the existing read token and public read-only endpoints.

If GitHub accepted a repair PR but its creation reply was lost, the poller can recover the number from a unique branch match after verifying the full PR record. It saves the number and waits for a fresh poll to check for a repair merge. Stale local repair notices record the batch, original merge, and local repair head. A notice that returned to pending after an explicit overload can be suppressed when that provenance matches. A notice with unconfirmed delivery or provenance keeps the batch on hold.

For a root pnpm dependency pinned to an exact release, a routine repair can carry an existing `allowBuilds` denial forward to the new version. The old and new pins must agree with `package.json` and their respective root lockfile importers. The retired version must disappear from the new lockfile. The only edit allowed in `pnpm-workspace.yaml` is the version in an existing exact key whose value stays `false`. Broader policy edits require review.

Disabled or unreadable workflows, missing exact-head runs, canceled runs and unavailable checks place the batch on an operational CI hold. The workspace logs an actionable `dependabot_ci_paused` notice once for an unchanged hold and reconciles it on subsequent polls. The poller retains the PR and task and defers new task turns until CI is available. Successful exact-head checks are still required to merge or complete the batch. GitHub requires Administration read to inspect repository-wide Actions enablement. The worker uses workflow states and exact-head run evidence when that endpoint is unavailable. [GitHub Actions permissions](https://docs.github.com/en/rest/actions/permissions#get-github-actions-permissions-for-a-repository)

For a post-merge failure, the task commits a repair on a local branch based on `main` and leaves the branch checked out. The poller publishes the repair as a ready-for-review PR, including repairs to GitHub configuration. Follow-up PRs are merged by a maintainer. Once a tracked follow-up is merged and both merges are confirmed on `main`, the poller monitors the follow-up merge's workflows. The batch releases when those checks pass, including any required deployment, or when an operator acknowledges the outcome after resolving it separately. A batch without a merged follow-up continues monitoring its original merge. The poller skips final notifications to archived tasks. Remove the subscription line and rebuild the workspace to stop new polling.

From the repository root, preview the verified source PRs without creating branches, PRs, or tasks.

```sh
export GITHUB_EVENT_SUBSCRIPTIONS_B64="$(printf '%s\n' 'treyturner/beets-plugins StackDependabotUpdates' | base64 -w0)"
uv run --script codex/github-event-tasks/dependabot.py --dry-run
```

### Lower Duck Pond maintenance

Add `lowerduckpond-net/lowerduckpond.net StackDependabotUpdates` to the workspace subscriptions and rebuild after the template ships. Install the existing GitHub App on the `lowerduckpond-net` organization with access to this repository. Lower Duck Pond uses the stack permission profiles above and retains its own CI and supported update policy.

LDP requires its CI (Gate) and CodeQL (Analyze Python) workflows on the PR head and its merge on `main`, along with the repository's configured branch rules. Missing or failing checks block automatic merge. The handler never dispatches workflows or requires production infrastructure. Retired infrastructure, qualification and credential-cleanup workflows are outside the dependency gates.

Automatic updates cover root uv lock changes using the existing PyPI and workspace sources, including increases in the integer lockfile revision, version constraints in the surviving uv workspace manifests, pinned GitHub Actions and pre-commit revisions, and provider constraints and lock metadata in the configured OpenTofu directories. The retired qualification manifests and Docker update path are outside the policy. Python and OpenTofu constraints must preserve their operator shape and wildcard or compatible-release precision. Minimum versions may increase and upper limits may be raised. Lowering a minimum, changing a minimum with ambiguous nonnumeric ordering, dropping existing pins, changing dependency sources, or changing hook commands, workflow logic, infrastructure topology or security policy requires review. The task is limited to dormant dependency maintenance and focused local checks, using the existing CI results. It opens follow-up repairs for human review when appropriate.

```sh
export GITHUB_EVENT_SUBSCRIPTIONS_B64="$(printf '%s\n' 'lowerduckpond-net/lowerduckpond.net StackDependabotUpdates' | base64 -w0)"
uv run --script codex/github-event-tasks/dependabot.py --dry-run
```

To release a post-merge batch after separate remediation, use the same subscription configuration and pass the repository and batch ID from the Coder log.

```sh
uv run --script codex/github-event-tasks/dependabot.py --acknowledge treyturner/beets-plugins BATCH_ID
```

## ResolveDependabotAlerts

Subscribe a repository to propose compatible lockfile repairs for open GitHub Dependabot security alerts. The handler groups fixes in one **human-reviewed PR** per repository. It runs at startup and every 15 minutes with the Dependabot worker and respects the CLI pause override.

```text
treyturner/nurevolution.net StackDependabotUpdates ResolveDependabotAlerts
treyturner/supertest-examples ResolveDependabotAlerts
```

Add the event to existing subscription lines, keeping any other events. Remove just `ResolveDependabotAlerts` and update the workspace to stop it. Preserve the home volume and its `~/.local/state/github-event-tasks/OWNER/REPO/ResolveDependabotAlerts/alerts.sqlite3` ledger across updates.

Use the same GitHub App ID and PEM as the stacker. The App needs repository **Dependabot alerts read**, **Contents and Pull requests read/write**, and **Actions and Checks read**. Discovery uses a repository-scoped read token. Publication uses a separate short-lived token scoped to Contents and Pull requests. The handler leaves alert dismissal, PR approval and merge to maintainers.

The alert coordinator requests Codex review for a tracked lockfile-only PR once its configured workflows and exact-head checks pass. The separate review reader also requests the App's existing Commit statuses read grant, which GitHub requires for private repositories. If the installation denies that grant, review reports a blocker and ordinary alert observation continues. The coordinator verifies the intended alert improvements from the two lockfiles and checks added package versions against GitHub's reviewed advisories. A missing or incomplete submitted dependency graph is reported alongside the exact version evidence. Existing alerts outside the repair and changed versions are outside this decision.

The request uses the existing `~/.config/github-event-tasks/github-token` credential only when GitHub identifies it as the repository owner. Posting an issue comment on a PR requires Pull requests write or Issues write in that repository. A missing owner identity or GitHub write denial appears in `github-event-tasks --status --repo OWNER/REPO` as a blocker. The existing connected owner can request review in that case. The coordinator recognizes an existing owner request and reconciles an uncertain POST against GitHub comments before any further action. Review readiness requires a clean exact-head result from the authenticated Codex App. The status entry includes the PR number, head, and either the review result or the blocking evidence. Human maintainers still decide whether to merge.

The Codex template CI job checks the 96 KiB budget and runs the three Terraform-rendered startup scripts with representative subscriptions in a disposable home. It exercises pause, unavailable socket or credentials, and the installed CLI status command. Testing the final script layout also catches packaging failures that worker unit tests cannot see.

### Preview before enrollment

From the template repository root, run the following on the workspace. `--dry-run` reads current alerts, default-branch locks and competing PRs. Adding `--resolve` also contacts the package registry from a temporary directory and reports the candidate graph. Both modes leave GitHub, task state and checkouts untouched.

```sh
export GITHUB_EVENT_SUBSCRIPTIONS_B64="$(printf '%s\n' \
  'treyturner/nurevolution.net ResolveDependabotAlerts' \
  'treyturner/supertest-examples ResolveDependabotAlerts' | base64 -w0)"
uv run --script codex/github-event-tasks/dependabot.py --dry-run --resolve
```

- The resolver supports root npm `package-lock.json` versions 1–3 and single-root pnpm v9 locks, including multi-document locks. It queries mise outside the checkout for an exact `engines.node` pin or the workspace's globally configured Node when the engine is missing or a range. It uses the Corepack-cached pnpm version pinned in `packageManager`. Check the preview before enabling a new toolchain. Custom registries, workspaces, unsupported ranges and other ecosystems require manual review.
- An active dependency stack has priority. On dual subscriptions, open Dependabot PRs defer new alert work and an open security repair holds new stacks. On standalone subscriptions the handler compares same-repository Dependabot PRs based on the current tip against each vulnerable range. A newer fix can supersede a partial update. Review those overlaps together. Stale PRs require reconciliation.
- The resolver targets packages with uncovered, patched advisories. It runs lock-only updates with lifecycle scripts disabled in a clean environment. The published diff is restricted to the existing lockfile. Every installed version is checked against the supported advisory ranges. A candidate must clear at least one uncovered alert without introducing another known affected range. Major or parent upgrades, missing fixes and residual alerts remain review decisions.
- An offline Codex chat examines project checks and the proposed repair. The worker reports observed CI for the PR head and merged commit and sends failures to the same chat. Review the project's actual checks before merging. For NuRevolution check Verify and CodeQL. For supertest-examples inspect the Mocha tests and their external API requirements, since the repository has no Actions CI.
- The worker rechecks the merged graph and GitHub's individual alert states independently. Only `fixed` confirms closure. Missing, open or dismissed alerts remain unconfirmed. Automated cleanup also requires a known trunk CI policy and its deployment evidence, including NuRevolution's downstream deploy. Repositories without that evidence retain the checkout and chat for review.

### Plan a related dependency group

Use `alert_plan.py` from the template repository when a lock-only update cannot clear a group. The planner uses the existing read-only App profile and the repository's current default-branch commit. `--trace` shows each vulnerable lock occurrence, its immediate parents, and a shortest trace from each reachable direct dependency. The exact package identities account for npm's nested installs and pnpm's peer snapshots and separate package-manager document.

```sh
uv run --script codex/github-event-tasks/alert_plan.py --repo treyturner/nurevolution.net \
  --trace --alert 16 --alert 17

uv run --script codex/github-event-tasks/alert_plan.py --repo treyturner/nurevolution.net \
  --alert 16 --alert 17 --bump vitest=4.1.12 --bump @vitest/coverage-v8=4.1.12 \
  --patch /tmp/nurevolution-vitest-review.patch
```

Numbers and versions above illustrate the group verified against the merge of nurevolution.net PR #119. Choose current open alerts and registry releases for a new repair.

- The planner compares the lock-only attempt with the proposed direct or ancestor upgrades. It checks compatible peers, published stable releases, current alert ranges and official reviewed advisories for all newly introduced package versions. It reports partial coverage and remaining occurrences by path.
- A patch is a review artifact for `package.json` and the existing lockfile. Before writing it, the planner checks that the default branch, advisory set and overlapping Dependabot PRs still match the discovery snapshot. Apply the patch to a clean disposable checkout of the reported base, run the pinned frozen install and project checks, and obtain independent review of the exact proposed head.
- Supply `--rationale` for a major upgrade or a minor upgrade across a pre-1.0 compatibility boundary. Use its published engine requirements, peer constraints and focused compatibility tests to justify the change. Overrides, package replacements and removals require explicit review of their actual dependency paths and runtime or build behavior.
- Scheduled PR publication continues through the lockfile-only resolver. The planner produces proposals for a human-reviewed workflow with the repository's existing CI and merge authority.

Inspect `alert_discovery`, `alert_preview`, `alert_repair_published`, `alert_ci_observed` and `alert_merge_verification` in the script log. If `alert_repair_blocked` reports an ambiguous write, inspect the recorded `deps/security-<batch>` branch and all PR states. The poller reconciles existing PRs on later passes and refuses to repeat an unconfirmed creation. A verified closure without merge releases the reservation for new stacks even if a maintainer changed the PR head. Inspect the preserved checkout at the path logged in `alert_repair_closed`. A closed repair stays suppressed for the same dependency and advisory snapshot.
