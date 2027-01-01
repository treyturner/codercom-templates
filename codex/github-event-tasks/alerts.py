"""Shared, opt-in security lockfile repairs. Publication always requires human merge."""

import hashlib
import json
import time
from contextlib import closing
from urllib.parse import quote


import dependabot as dep
from alert_graph import NPM, PNPM, advisory, affected, alerts, content, graph, improvements
from alert_repair import ResolverUnavailable, candidate
from alert_review import coordinate
from poll import ALERT_EVENT as EVENT
from poll import (
    ALERT_OBSERVE, ALERT_PUBLISH, ALERT_READ, ALERT_REVIEW_READ, CONTENTS_WRITE, AppTransportError,
    GitHubError, InvalidRequest, app_server, log, positive_id,
)

BRANCH = "deps/security-"
ACTIVE = {"preparing", "publishing", "review"}


def client(repo, permissions):
    return dep.scoped_client(repo, permissions)


def default_head(api, branch):
    head = api.get_object("git/ref/heads/" + quote(branch, safe="/"))["object"]["sha"]
    if not dep.full_sha(head):
        raise InvalidRequest("invalid default branch head")
    return head


def open_sources(api, repo_id, branch, *, include_dependency_prs=False):
    sources = {}
    for pr in api.collection(dep.query("pulls", state="open", base=branch)):
        head = pr["head"]
        same_repo = (head.get("repo") or {}).get("id") == repo_id
        if same_repo and head["ref"].startswith(BRANCH):
            raise InvalidRequest("existing security PR requires reconciliation")
        number = pr["number"]
        dependabot = same_repo and pr["user"]["login"] == dep.BOT and pr["user"]["type"] == "Bot"
        if not dependabot:
            if not include_dependency_prs:
                continue
            if not positive_id(number):
                raise InvalidRequest("invalid dependency PR source")
            roots = {NPM, PNPM, "package.json", "pnpm-workspace.yaml"}
            files = {path for file in api.collection(f"pulls/{number}/files")
                     for path in (file["filename"], file.get("previous_filename"))}
            if not roots.intersection(files):
                continue
            if not same_repo:
                raise InvalidRequest("review open fork PR touching root dependencies before planning")
            if "pnpm-workspace.yaml" in files:
                raise InvalidRequest("review open PR changing pnpm workspace policy before planning")
        if not dep.full_sha(head["sha"]) or not positive_id(number):
            raise InvalidRequest("invalid dependency PR source")
        sources[str(number)] = head["sha"]
    return sources


def discover(api, stacked, *, include_unpatched=False):
    repo = api.get_object()
    if repo.get("archived") is not False or repo.get("disabled") is True:
        return
    branch = repo["default_branch"]
    sources = open_sources(api, repo["id"], branch, include_dependency_prs=include_unpatched)
    if stacked and sources:
        log("alert_repair_deferred", repo=api.repo, reason="pending Dependabot PRs")
        return
    records, unsupported = [], []
    for item in alerts(api):
        try:
            records.append(advisory(item))
        except (KeyError, TypeError, AttributeError, ValueError):
            unsupported.append(item.get("number"))
    if unsupported:
        log("alert_review_required", repo=api.repo, alerts=unsupported, reason="unsupported manifest or advisory")
    if not records:
        return
    records.sort(key=lambda item: item["number"])
    paths = {item["path"] for item in records}
    if len(paths) != 1:
        raise InvalidRequest("multiple package managers require review")
    path = paths.pop()
    base = default_head(api, branch)
    lock = content(api, path, base)
    versions = graph(path, lock)
    active = affected(records, versions)
    covered = set()
    competing = set()
    for sha in sources.values():
        if not dep.github_ancestor(api, base, sha):
            raise InvalidRequest("review stale Dependabot PR overlap before resolving alerts")
        proposed = graph(path, content(api, path, sha))
        covered.update(active - affected(records, proposed))
        if include_unpatched:
            competing.update(name for name in versions.keys() | proposed.keys()
                             if versions.get(name) != proposed.get(name))
    targets = sorted({item["name"] for item in records
                      if item["number"] in active - covered and item["patched"]})
    reserved = {item["name"] for item in records if item["number"] in covered} - set(targets)
    log("alert_discovery", repo=api.repo, branch=branch, base=base, lockfile=path, alerts=len(records),
        affected=len(active), targets=targets, covered=sorted(covered), prs=sorted(sources),
        no_patch=[item["number"] for item in records if not item["patched"]])
    if not targets and not include_unpatched:
        return
    manifest = content(api, "package.json", base)
    workspace = None
    if path == PNPM:
        try:
            workspace = content(api, "pnpm-workspace.yaml", base)
        except GitHubError as exc:
            if exc.status != 404:
                raise
    actionable = [item for item in records if item["number"] in active]
    digest = hashlib.sha256(json.dumps([branch, lock, manifest, workspace, actionable, sorted(covered)],
                                       sort_keys=True).encode()).hexdigest()
    plan = dict(id=dep.batch_id(api.repo, digest, []), base=base, target=branch, path=path,
                lock=lock, manifest=manifest, workspace=workspace, alerts=records, reserved=sorted(reserved),
                targets=targets, covered=sorted(covered), sources=sources, repo_id=repo["id"])
    if include_unpatched:
        plan["competing"] = sorted(competing)
    return plan


def preview(repo, stacked, resolve):
    plan = discover(client(repo, ALERT_READ), stacked)
    if plan and resolve:
        _, fixed = candidate(plan)
        log("alert_preview", repo=repo, batch=plan["id"], improved=fixed, remaining=residual(plan, fixed))


def residual(batch, fixed):
    return [item["number"] for item in batch["alerts"] if item["number"] not in fixed]


def prepare(api, batch, plan, worktree):
    text, fixed = candidate(plan)
    if not dep.checkout(api, dict(batch, sources=[]), worktree) or dep.git_head(worktree) != batch["base"]:
        raise InvalidRequest("unexpected repair checkout, inspect before continuing")
    path = worktree / batch["path"]
    if path.is_symlink() or not path.is_file() or path.read_text() != plan["lock"]:
        raise InvalidRequest("unexpected repair lockfile")
    path.write_text(text)
    dep.git(worktree, "add", "--", path.name)
    dep.git(worktree, "commit", "-m", "Update locked dependencies for security advisories")
    head = dep.git_head(worktree)
    if (dep.git(worktree, "rev-list", "--parents", "-1", head).stdout.split() != [head, batch["base"]]
            or dep.git(worktree, "diff", "--name-status", batch["base"], head).stdout.strip() != f"M\t{path.name}"
            or dep.git(worktree, "show", f"{head}:{path.name}").stdout != text):
        raise InvalidRequest("unexpected security repair commit")
    batch.update(head=head, improved=fixed, phase="publishing")


def check_identity(api, batch, pr, *, require_head=True):
    if (not positive_id(pr.get("number")) or pr["number"] != batch.get("pr", pr["number"])
            or pr["head"]["ref"] != batch["branch"] or (require_head and pr["head"]["sha"] != batch["head"])
            or pr["base"]["ref"] != batch["target"]
            or any((pr[side].get("repo") or {}).get("id") != batch["repo_id"] for side in ("head", "base"))
            or f"<!-- alert-repair:{batch['id']} -->" not in (pr.get("body") or "")):
        raise InvalidRequest("repair PR identity or head changed, inspect before continuing")


def observe_unmerged_closure(api, batch, pr, worktree):
    if pr.get("state") != "closed" or pr.get("merged") is not False:
        return False
    check_identity(api, batch, pr, require_head=False)
    batch.update(pr=pr["number"], phase="closed")
    log("alert_repair_closed", repo=api.repo, pr=batch["pr"], checkout=str(worktree),
        head_changed=pr["head"].get("sha") != batch["head"])
    return True


def publish(db, api, batch, worktree, stacked):
    selector = dep.query("pulls", head=f"{api.repo.split('/')[0]}:{batch['branch']}", state="all")
    existing = list(api.collection(selector))
    if len(existing) > 1:
        raise InvalidRequest("multiple repair PRs require reconciliation")
    if existing:
        number = existing[0].get("number")
        if not positive_id(number):
            raise InvalidRequest("unexpected repair PR number during reconciliation")
        pr = api.get_object(f"pulls/{number}")
        if pr.get("number") != number:
            raise InvalidRequest("unexpected repair PR detail during reconciliation")
        if observe_unmerged_closure(api, batch, pr, worktree):
            return
    elif batch.get("creating_pr"):
        raise InvalidRequest("unconfirmed PR creation, inspect GitHub before retrying")
    else:
        current = discover(api, stacked)
        if not current or any(current[key] != batch[key] for key in ("id", "base", "repo_id", "sources", "alerts")):
            batch["phase"] = "manual"
            dep.notice(batch, "race", "Default branch, sources or alerts changed before publication. Review the local candidate.")
            log("alert_repair_superseded", repo=api.repo, batch=batch["id"])
            return
        writer = client(api.repo, ALERT_PUBLISH)
        ref = "refs/heads/" + batch["branch"]
        remote = f"https://github.com/{api.repo}.git"
        actual = dep.git(worktree, "ls-remote", "--refs", remote, ref, token=writer.token).stdout.strip()
        if not actual:
            dep.git(worktree, "push", f"--force-with-lease={ref}:", remote, f"{batch['head']}:{ref}", token=writer.token)
        elif actual != f"{batch['head']}\t{ref}":
            raise InvalidRequest("security branch has unexpected commits")
        if default_head(api, batch["target"]) != batch["base"]:
            raise InvalidRequest("default branch moved after push, inspect security branch")

        def mark_creating():
            batch["creating_pr"] = True
            dep.save(db, batch)

        body = (f"Compatible updates to `{batch['path']}` only. The lockfile no longer matches the vulnerable "
                f"ranges of alerts {batch['improved']}.\n\nOther alerts requiring separate verification or repair "
                f"{residual(batch, batch['improved'])}. Existing Dependabot PRs {sorted(batch['sources'])}.\n\n"
                "Human review required. Check the resolved graph, CI and project tests before merging. "
                "The resolver disabled lifecycle scripts. GitHub alert closure is checked after merge.\n\n"
                f"<!-- alert-repair:{batch['id']} -->")
        pr = writer.write("POST", "pulls", {"head": batch["branch"], "base": batch["target"],
                          "title": "Update locked dependencies for security advisories", "body": body},
                          before_send=mark_creating)
    check_identity(api, batch, pr)
    batch.update(pr=pr["number"], phase="review")
    dep.notice(batch, "review", f"Review {dep.pr_link(api, batch['pr'])}. Check the lock-only diff and report "
               f"safe local checks, CI requirements and outstanding alert numbers {residual(batch, batch['improved'])}.")
    log("alert_repair_published", repo=api.repo, pr=batch["pr"], head=batch["head"], improved=batch["improved"])


def observe_ci(api, batch, event, branch, sha):
    # Observe the actual runs, including repositories with no Actions definitions.
    # Only existing explicit deployment policies can authorize automatic cleanup.
    runs = {}
    selector = dep.query("actions/runs", event=event, branch=branch, head_sha=sha)
    for run in api.collection(selector, "workflow_runs"):
        if (run.get("head_sha") != sha or run.get("event") != event or run.get("head_branch") != branch
                or ((run.get("head_repository") or {}).get("full_name") or "").lower() != api.repo):
            continue
        key = run["workflow_id"]
        if key not in runs or run["id"] > runs[key]["id"]:
            runs[key] = run
    evidence = {str(key): [run["id"], run["run_attempt"], run["conclusion"] or run["status"]]
                for key, run in runs.items()}
    if batch.get("observed_ci") != [sha, evidence]:
        batch["observed_ci"] = [sha, evidence]
        log("alert_ci_observed", repo=api.repo, sha=sha, runs=evidence, review_required=True)
    for run in runs.values():
        if run["conclusion"] in dep.CI_FAILURE:
            dep.notice(batch, f"ci-{run['id']}-{run['run_attempt']}",
                       f"Investigate {event} CI failure on {sha}, run {run['id']}. Report the smallest repair.")
    return bool(runs) and all(run["conclusion"] == "success" for run in runs.values())


def observe(api, batch, worktree, *, db=None):
    pr = api.get_object(f"pulls/{batch['pr']}")
    if observe_unmerged_closure(api, batch, pr, worktree):
        return
    check_identity(api, batch, pr)
    if pr["state"] == "open":
        observe_ci(api, batch, "pull_request", batch["branch"], batch["head"])
        if db is not None and batch["phase"] == "review":
            coordinate(db, api, batch, pr, lambda current: check_identity(api, batch, current),
                       review_client=lambda: client(api.repo, ALERT_REVIEW_READ))
        return
    if not dep.merged_pr_identity(api, pr, batch["target"]):
        raise InvalidRequest("cannot verify merged security PR")
    sha = pr["merge_commit_sha"]
    batch.update(phase="verifying", merge_sha=sha, merged_at=pr["merged_at"])
    ci = observe_ci(api, batch, "push", batch["target"], sha)
    before = graph(batch["path"], content(api, batch["path"], batch["base"]))
    after = graph(batch["path"], content(api, batch["path"], sha))
    verified = improvements(batch["alerts"], before, after)
    pending = {}
    for item in alerts(api):
        if item["number"] in batch["improved"]:
            pending[str(item["number"])] = "open"
    for record in batch["alerts"]:
        number = record["number"]
        if number not in batch["improved"] or str(number) in pending:
            continue
        item = api.get_object(f"dependabot/alerts/{number}")
        if item.get("state") != "fixed":
            pending[str(number)] = item.get("state", "unknown")
        elif advisory(dict(item, state="open")) != record:
            pending[str(number)] = "advisory changed"
    evidence = [verified, pending]
    if batch.get("verification") != evidence:
        batch["verification"] = evidence
        log("alert_merge_verification", repo=api.repo, sha=sha, graph_improved=verified, unconfirmed=pending)
    known_policy = api.repo in dep.WORKFLOWS and batch["target"] == "main"
    confirmed = known_policy and dep.monitor(api, batch, worktree, int(time.time()))
    if not set(batch["improved"]).issubset(verified) or pending:
        return
    if not known_policy:
        batch["phase"] = "manual"
        log("alert_cleanup_requires_review", repo=api.repo, pr=batch["pr"], reason="unverified trunk CI policy")
    elif ci and confirmed:
        batch["phase"] = "complete"


def pending(state):
    path = state / "alerts.sqlite3"
    if not path.exists():
        return False
    with closing(dep.ledger(path)) as db:
        return any(json.loads(row[0])["phase"] in ACTIVE for row in db.execute("SELECT record FROM batches"))


def service(repo, socket, state, stacked, stack_active):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(dep.ledger(state / "alerts.sqlite3")) as db:
        batches = [json.loads(row[0]) for row in db.execute("SELECT record FROM batches ORDER BY rowid DESC")]
        current = next((item for item in batches if item["phase"] in ACTIVE), None)
        api = client(repo, ALERT_OBSERVE)
        plan = None
        if not current and not stack_active:
            try:
                plan = discover(api, stacked)
            except InvalidRequest as exc:
                log("alert_review_required", repo=repo, reason=str(exc))
            if plan and not any(item["id"] == plan["id"] and item["phase"] != "superseded" for item in batches):
                current = {key: value for key, value in plan.items() if key not in ("lock", "manifest", "workspace")}
                current.update(branch=BRANCH + plan["id"], phase="preparing", notices={}, security=True)
                dep.save(db, current)
                batches.insert(0, current)
        for batch in batches:
            if batch["phase"] in ("closed", "superseded") or batch.get("cleanup_done"):
                continue
            if batch["phase"] == "manual" and all(entry["state"] == "sent" for entry in batch["notices"].values()):
                continue
            worktree = dep.batch_checkout(repo, batch)
            try:
                if batch["phase"] == "preparing":
                    plan = plan or discover(api, stacked)
                    if not plan or plan["id"] != batch["id"] or plan["base"] != batch["base"]:
                        batch["phase"] = "superseded"
                        continue
                    try:
                        prepare(api, batch, plan, worktree)
                    except ResolverUnavailable:
                        raise
                    except InvalidRequest as exc:
                        if not worktree.exists():
                            dep.checkout(api, dict(batch, sources=[]), worktree)
                        batch["phase"] = "manual"
                        dep.notice(batch, "decision", f"Review alerts {residual(batch, [])}. {exc}.")
                        log("alert_review_required", repo=repo, batch=batch["id"], reason=str(exc))
                    dep.save(db, batch)
                if batch["phase"] == "publishing":
                    publish(db, api, batch, worktree, stacked)
                elif batch["phase"] in ("review", "verifying"):
                    observe(api, batch, worktree, db=db)
                batch.pop("blocked", None)
                dep.save(db, batch)
                unsent = any(entry["state"] != "sent" for entry in batch["notices"].values())
                if batch["phase"] == "closed" or (not unsent and batch["phase"] != "complete"):
                    continue
                with app_server(socket) as app:
                    if unsent:
                        dep.deliver_notice(db, app, api, batch, worktree)
                    elif batch.get("thread"):
                        # Re-evaluate CI and alert state after a delayed turn or cleanup retry.
                        observe(api, batch, worktree)
                        if batch["phase"] != "complete":
                            continue
                        pr = api.get_object(f"pulls/{batch['pr']}")
                        check_identity(api, batch, pr)
                        if pr.get("merge_commit_sha") != batch["merge_sha"]:
                            raise InvalidRequest("unexpected merge commit")
                        writer = client(repo, CONTENTS_WRITE)
                        batch["cleanup_done"] = dep.cleanup_task(
                            writer, app, batch["thread"], worktree, batch["target"], [pr],
                            staging=state / f"cleanup-{batch['id']}")
            except (GitHubError, InvalidRequest, AppTransportError) as exc:
                if batch["phase"] == "review" and isinstance(exc, (GitHubError, InvalidRequest)):
                    batch["codex_review"] = {"head": batch["head"], "pr": batch["pr"],
                                             "url": dep.pr_link(api, batch["pr"]), "state": "blocked", "reason": str(exc)}
                if batch.get("blocked") != str(exc):
                    batch["blocked"] = str(exc)
                    log("alert_repair_blocked", repo=repo, batch=batch["id"], reason=str(exc))
                if isinstance(exc, GitHubError) and exc.retry_at:
                    raise
            finally:
                dep.save(db, batch)
