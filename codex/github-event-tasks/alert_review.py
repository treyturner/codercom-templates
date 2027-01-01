"""Coordinate Codex reviews for the alert resolver's published lockfile PRs."""

import json
import re

import dependabot as dep
from alert_graph import NAME, NPM, PNPM, advisory, content, graph, improvements, vulnerable
from poll import GitHub, GitHubError, InvalidRequest, github_token, log, positive_id
from pr_gate import REVIEWER, codex_approved


CODEX_APP = 1144995
CODEX_BOT = 199175422
COMMAND = "@codex review"
SUMMARY = "<!-- codex-pull-request-review-summary -->"
REVIEW_STATE = re.compile(r"^<!-- codex-review-state:v1 (.+) -->$", re.MULTILINE)


def owner_identity(user, owner):
    return (user.get("type") == "User" and positive_id(owner.get("id")) and user.get("id") == owner["id"]
            and user.get("login") == owner.get("login"))


def codex_identity(item):
    user = item.get("user") or {}
    app = item.get("performed_via_github_app")
    return (user.get("id") == CODEX_BOT and user.get("type") == "Bot" and user.get("login") == REVIEWER
            and (app is None or (app.get("id") == CODEX_APP and app.get("slug") == "chatgpt-codex-connector")))


def eligible(pr, batch, validate):
    validate(pr)
    if (pr.get("state") != "open" or pr.get("draft") is not False or pr["base"].get("sha") != batch["base"]
            or not all(dep.full_sha(batch.get(key)) for key in ("base", "head"))):
        raise InvalidRequest("repair PR or default branch changed, or PR is a draft")


def verify_ci(api, batch):
    if batch["target"] != "main" or api.repo not in dep.WORKFLOWS:
        raise InvalidRequest("no configured pull-request CI policy for this repository")
    if dep.repository_actions_enabled(api) is False:
        raise InvalidRequest("repository Actions are disabled")
    head = batch["head"]
    for workflow in dep.WORKFLOWS[api.repo][0]:
        definition = api.get_object(f"actions/workflows/{workflow}")
        run = dep.latest_run(api, workflow, "pull_request", batch["branch"], sha=head)
        path = f".github/workflows/{workflow}"
        if (not dep.all_green({workflow: run}) or definition.get("state") != "active"
                or definition.get("path") != path or not positive_id(definition.get("id"))
                or run.get("path") != path or run.get("workflow_id") != definition["id"]):
            raise InvalidRequest(f"Required exact-head {workflow} has not passed")
    checks = list(api.collection(f"commits/{head}/check-runs", "check_runs"))
    if not checks or any(check.get("status") != "completed" or check.get("conclusion") not in dep.GREEN
                         for check in checks):
        raise InvalidRequest("exact-head check runs are missing, pending or unsuccessful")
    if api.repo == dep.LDP and (issues := dep.ldp_check_issues(checks)):
        raise InvalidRequest(issues[0])
    if any(status.get("state") != "success"
           for status in api.collection(f"commits/{head}/status", "statuses")):
        raise InvalidRequest("exact-head commit status is pending or unsuccessful")


def added_versions(before, after):
    return {name: versions - before.get(name, set()) for name, versions in after.items()
            if versions - before.get(name, set())}


def reviewed_advisories_for_versions(changed):
    if any(not NAME.fullmatch(name) for name in changed):
        raise InvalidRequest("unsupported changed npm package identity")
    pairs = sorted((name, str(version)) for name, versions in changed.items() for version in versions)
    if not pairs or len(pairs) > 100:
        raise InvalidRequest("changed npm version list is empty or exceeds the advisory lookup limit")
    query = dep.query("advisories", ecosystem="npm", type="reviewed",
                      affects=",".join(f"{name}@{version}" for name, version in pairs))
    for record in GitHub(None).collection(query):
        for item in record["vulnerabilities"]:
            package = item["package"]
            if package["ecosystem"] == "npm" and any(vulnerable(version, item["vulnerable_version_range"])
                    for version in changed.get(package["name"], ())):
                raise InvalidRequest(f"changed version matches reviewed advisory {record['ghsa_id']}")
    return pairs


def verify_dependencies(api, batch):
    path, base, head = (batch[key] for key in ("path", "base", "head"))
    files = list(api.collection(f"pulls/{batch['pr']}/files"))
    commit = api.get_object(f"commits/{head}")
    if (path not in {NPM, PNPM} or len(files) != 1 or files[0].get("filename") != path
            or files[0].get("status") != "modified" or commit.get("sha") != head
            or [parent.get("sha") for parent in commit.get("parents", [])] != [base]):
        raise InvalidRequest("repair is not a single lockfile-only commit on the frozen base")
    before, after = (graph(path, content(api, path, sha)) for sha in (base, head))
    intended = set(batch["improved"])
    records = [record for record in batch["alerts"] if record["number"] in intended]
    if not intended or set(improvements(records, before, after)) != intended:
        raise InvalidRequest("could not reproduce the intended alert improvements from the exact lockfiles")
    for record in records:
        current = api.get_object(f"dependabot/alerts/{record['number']}")
        if current.get("state") != "open" or advisory(current) != record:
            raise InvalidRequest(f"Dependabot alert {record['number']} changed since repair publication")
    changed = added_versions(before, after)
    # Check exact added versions even if the submitted graph is complete or unavailable.
    pairs = reviewed_advisories_for_versions(changed)
    coverage = "unavailable"
    try:
        diff = api.get(f"dependency-graph/compare/{base}...{head}")
        if isinstance(diff, list):
            seen = {(item.get("name"), item.get("version")) for item in diff if item.get("change_type") == "added"}
            coverage = "complete" if seen.issuperset(pairs) else "incomplete"
    except GitHubError as exc:
        if exc.status not in (403, 404, 422) or exc.retry_at is not None:
            raise
    return {"graph": coverage, "changed_versions": len(pairs), "improved": sorted(intended)}


def request_marker(head):
    return f"{COMMAND}\n\n<!-- alert-repair-review:{head} -->"


def owner_requests(comments, owner, head):
    return [comment for comment in comments if owner_identity(comment.get("user") or {}, owner)
            and comment.get("author_association") == "OWNER" and positive_id(comment.get("id"))
            and (comment.get("body") == request_marker(head) or (comment.get("body") or "").strip() == COMMAND)]


def review_result(api, head, request, comments, reviews):
    if request.get("created_at") != request.get("updated_at"):
        return "owner review request was edited and its trigger is unconfirmed"
    bot_comments = [item for item in comments if codex_identity(item)]
    bot_reviews = [item for item in reviews if codex_identity(item)]
    for item in bot_comments:
        if not item["body"].startswith(SUMMARY) or item["updated_at"] < request["created_at"]:
            continue
        fragment = REVIEW_STATE.search(item["body"])
        if fragment is None:
            return "Codex review summary is unrecognized"
        state = json.loads(fragment[1])["code_review"]
        if state["commit_sha"] != head:
            return "Codex review summary is for a different head"
        if state["status"] != "completed":
            return "Codex review for this head is still running"
        if state["has_any_findings"] is not False or state["has_unresolved_findings"] is not False:
            return "Codex review has findings on this head"

    def resolve(sha):
        if not head.startswith(sha):
            return None
        return sha if dep.full_sha(sha) else api.get_object(f"commits/{sha}").get("sha")

    if not codex_approved(head, request, bot_comments, bot_reviews, resolve_commit=resolve):
        return "waiting for clean Codex App review of this exact head"
    latest = {}
    for item in reviews:
        if item.get("commit_id") == head and item.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            login = item["user"]["id"]
            if login not in latest or item["submitted_at"] > latest[login]["submitted_at"]:
                latest[login] = item
    if any(item["state"] == "CHANGES_REQUESTED" for item in latest.values()):
        return "current head has outstanding requested changes"
    return None


def coordinate(db, api, batch, pr, validate, *, review_client):
    head = batch["head"]
    number = batch["pr"]
    endpoint = f"pulls/{number}"
    comments_endpoint = f"issues/{number}/comments"
    result = {"head": head, "pr": number, "url": dep.pr_link(api, number)}

    def report(state, reason=None):
        result.update(state=state, reason=reason)
        if batch.get("codex_review") != result:
            batch["codex_review"] = result
            log("alert_codex_review", repo=api.repo, **result)

    def refresh():
        eligible(api.get_object(endpoint), batch, validate)

    try:
        eligible(pr, batch, validate)
        try:
            api = review_client()
        except GitHubError as exc:
            if exc.status not in {403, 422} or exc.retry_at is not None:
                raise
            report("blocked", "alert review App access denied; verify the existing Commit statuses read grant")
            return
        verify_ci(api, batch)
        result["dependencies"] = verify_dependencies(api, batch)
        repo = api.get_object()
        if repo.get("default_branch") != batch["target"] or repo.get("id") != batch["repo_id"]:
            raise InvalidRequest("repair PR default branch or repository identity changed")
        owner = repo["owner"]
        comments = list(api.collection(comments_endpoint))
        if requests := owner_requests(comments, owner, head):
            request = max(requests, key=lambda item: (item["created_at"], item["id"]))
            result["request_id"] = request["id"]
            reviews = list(api.collection(f"{endpoint}/reviews"))
            reason = review_result(api, head, request, comments, reviews)
            if reason:
                report("waiting_review" if reason.startswith(("waiting", "Codex review for")) else "blocked", reason)
                return
            refresh()
            verify_ci(api, batch)
            refresh()
            report("reviewed_green")
            return
        attempts = batch.get("codex_review_requests", {})
        if (attempt := attempts.get(head)) is not None:
            report("blocked", attempt.get("reason", "review request delivery is unconfirmed; inspect PR comments"))
            return
        token = github_token()
        if not token or not owner_identity(GitHub(None, token).get_object("user"), owner):
            report("blocked", "the existing scheduler credential is not authenticated as the repository owner")
            return

        verify_ci(api, batch)
        refresh()

        def mark_attempt():
            batch.setdefault("codex_review_requests", {})[head] = {}
            dep.save(db, batch)

        try:
            posted = GitHub(api.repo, token).write("POST", comments_endpoint, {"body": request_marker(head)},
                                                 before_send=mark_attempt)
        except GitHubError as exc:
            attempt = batch.get("codex_review_requests", {}).get(head)
            if exc.status in {401, 403, 404, 422} and exc.retry_at is None and attempt is not None:
                reason = f"owner GitHub comment POST returned HTTP {exc.status}"
                reason += ("; check the comment and repository rules" if exc.status == 422 else
                           "; verify owner authentication and Pull requests or Issues write on the existing credential")
                attempt["reason"] = reason
                report("blocked", reason)
                return
            raise
        if not owner_requests([posted], owner, head) or posted.get("body") != request_marker(head):
            raise InvalidRequest("GitHub did not confirm the exact owner review request")
        result["request_id"] = posted["id"]
        report("waiting_review", "waiting for clean Codex App review of this exact head")
    except (GitHubError, InvalidRequest, AttributeError, KeyError, TypeError, ValueError) as exc:
        report("blocked", str(exc) if isinstance(exc, (GitHubError, InvalidRequest)) else "unexpected review evidence")
