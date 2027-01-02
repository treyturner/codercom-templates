"""Preview Watch on owned originals and reconcile one explicitly selected repository."""

import os
import re
import stat

from poll import (
    HOME, GitHub, GitHubError, InvalidRequest, PollDeadline, github_token, log,
    owned_repository_records, positive_id, read_json, time_budget, valid_repo,
)

SUBSCRIPTION_QUERY = """
query WatchOwnedRepos($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Repository { id nameWithOwner viewerSubscription }
  }
}
"""


def private_file(name, limit, *, optional=False):
    path = HOME / ".config/github-event-tasks" / name
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if optional:
            return ""
        raise InvalidRequest(f"missing {name}") from None
    except OSError:
        raise InvalidRequest(f"cannot open {name}") from None
    try:
        with os.fdopen(fd, encoding="ascii") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
                raise InvalidRequest(f"{name} must be an owner-owned regular file with mode 0600")
            text = stream.read(limit + 1)
            if len(text) > limit:
                raise InvalidRequest(f"{name} exceeds its size limit")
            return text
    except (OSError, UnicodeError):
        raise InvalidRequest(f"cannot read {name}") from None


def exclusions():
    blocked = set()
    for line in private_file("watch-owned-exclusions", 65536, optional=True).splitlines():
        repo = line.partition("#")[0].strip()
        if repo:
            if not valid_repo(repo):
                raise InvalidRequest("invalid repository in watch-owned-exclusions")
            blocked.add(repo.lower())
    return blocked


def identity(profile):
    login = profile.get("login")
    user_id = profile.get("id")
    if not isinstance(login, str) or not valid_repo(f"{login}/_") or not positive_id(user_id):
        raise InvalidRequest("invalid GitHub account identity")
    return login.lower(), user_id


def authenticated_clients():
    notifications = private_file("notifications-token", 256).strip()
    if not re.fullmatch(r"ghp_[A-Za-z0-9]{36}", notifications):
        raise InvalidRequest("notifications-token must be a classic GitHub PAT")
    workspace = github_token()
    if not workspace:
        raise InvalidRequest("workspace GitHub credential unavailable")
    if workspace == notifications:
        raise InvalidRequest("use a dedicated notifications token")
    reader, watcher = GitHub(None, workspace), GitHub(None, notifications)
    owner = identity(reader.get_object("user"))
    headers = {}
    body, status, _ = watcher.request("user", headers_out=headers)
    if status != 200 or {scope.strip() for scope in headers.get("x-oauth-scopes", "").split(",")} != {"notifications"}:
        raise InvalidRequest("dedicated PAT must have exactly the notifications scope")
    profile = read_json(body)
    if not isinstance(profile, dict) or identity(profile) != owner:
        raise InvalidRequest("workspace and notifications credentials must identify the same owner")
    return reader, watcher, owner


def eligibility(repo, owner, name):
    if (not valid_repo(repo.get("full_name")) or repo["full_name"].lower() != name
            or not positive_id(repo.get("id")) or not isinstance(repo.get("node_id"), str)
            or not repo["node_id"] or not isinstance(repo.get("owner"), dict)):
        raise InvalidRequest("repository identity is unavailable")
    if identity(repo["owner"]) != owner or name.split("/")[0] != owner[0]:
        return "foreign repository"
    if any(type(repo.get(flag)) is not bool for flag in ("fork", "archived", "disabled")) or "mirror_url" not in repo:
        raise InvalidRequest("repository eligibility is unavailable")
    if repo["fork"] or repo["archived"] or repo["disabled"] or repo["mirror_url"] is not None:
        return "fork, archive, disabled repository or mirror"
    return None


def viewer_states(reader, candidates):
    result = reader.write("POST", "graphql", {"query": SUBSCRIPTION_QUERY,
                                               "variables": {"ids": [repo["node_id"] for _, repo in candidates]}})
    data = result.get("data") if isinstance(result, dict) else None
    nodes = data.get("nodes") if isinstance(data, dict) else None
    if not isinstance(nodes, list) or len(nodes) != len(candidates) or result.get("errors"):
        raise InvalidRequest("GitHub Watch state query did not return a complete result")
    for (name, repo), node in zip(candidates, nodes):
        if (not isinstance(node, dict) or node.get("id") != repo["node_id"]
                or not isinstance(node.get("nameWithOwner"), str) or node["nameWithOwner"].lower() != name):
            yield "UNKNOWN"
        else:
            yield node.get("viewerSubscription")


def subscription(watcher, name):
    try:
        data = watcher.get_object(f"repos/{name}/subscription")
    except GitHubError as exc:
        if exc.status == 404 and exc.retry_at is None:
            return None
        raise
    if any(type(data.get(key)) is not bool for key in ("subscribed", "ignored")):
        raise InvalidRequest("GitHub returned an unrecognized subscription")
    return data["subscribed"], data["ignored"]


def candidate(watcher, owner, name, repo):
    visible = watcher.get_object(f"repos/{name}")
    if eligibility(visible, owner, name) or visible["id"] != repo["id"] or visible["node_id"] != repo["node_id"]:
        raise InvalidRequest("notifications credential could not verify the same eligible repository")
    # A 404 is only evidence of a missing subscription after the same token proved repo access
    # and GraphQL independently reported UNSUBSCRIBED. Preserve every existing subscription object.
    return subscription(watcher, name) is None


def ensure_watch(watcher, name):
    path = f"repos/{name}/subscription"
    sent = False

    def mark_send():
        nonlocal sent
        sent = True

    try:
        # Leave the ignored flag alone. The API has no documented conditional update for Watch.
        watcher.request(path, method="PUT", payload={"subscribed": True}, before_send=mark_send)
    except GitHubError as exc:
        if not sent or (exc.status is not None and exc.status < 500):
            raise
    except PollDeadline:
        if not sent:
            raise
    # A lost reply can still mean GitHub applied the write. Read once and never retry the PUT.
    try:
        confirmed = subscription(watcher, name) == (True, False)
    except (GitHubError, InvalidRequest, PollDeadline):
        raise InvalidRequest("Watch write outcome is unconfirmed; inspect the repository") from None
    if not confirmed:
        raise InvalidRequest("Watch was not confirmed on readback; inspect the repository")
    log("watch_owned_subscribed", repo=name)


def reconcile(reader, watcher, owner, blocked, target, apply):
    records = [reader.get_object(f"repos/{target}")] if target else owned_repository_records(reader, owner[0])
    candidates = {}
    for repo in records:
        name = target or repo["full_name"].lower()
        reason = "explicitly excluded" if name in blocked else eligibility(repo, owner, name)
        if reason:
            log("watch_owned_skipped", repo=name, reason=reason)
            if apply:
                raise InvalidRequest("repository is outside the Watch policy")
        elif name in candidates:
            raise InvalidRequest("GitHub returned duplicate repository identity")
        else:
            candidates[name] = repo
    ordered = sorted(candidates.items())
    for index in range(0, len(ordered), 50):
        group = ordered[index:index + 50]
        for (name, repo), state in zip(group, viewer_states(reader, group)):
            if state in ("SUBSCRIBED", "IGNORED"):
                log("watch_owned_preserved", repo=name, state=state)
                continue
            if state != "UNSUBSCRIBED":
                log("watch_owned_unconfirmed", repo=name, reason="GraphQL Watch state unavailable")
                if target:
                    raise InvalidRequest("GraphQL Watch state unavailable")
                continue
            try:
                eligible = candidate(watcher, owner, name, repo)
            except GitHubError as exc:
                if target or exc.status not in {403, 404} or exc.retry_at is not None:
                    raise
                log("watch_owned_unconfirmed", repo=name, reason="notifications credential cannot verify repository")
                continue
            if not eligible:
                log("watch_owned_preserved", repo=name, state="existing subscription settings")
            elif apply:
                ensure_watch(watcher, name)
            else:
                log("watch_owned_candidate", repo=name)
    log("watch_owned_complete", repositories=len(ordered))


def run(target=None, *, apply=False, seconds=24):
    try:
        with time_budget(seconds):
            if (target is not None and not valid_repo(target)) or (apply and target is None):
                raise InvalidRequest("an explicit owner/repo is required for a Watch write")
            blocked = exclusions()
            reader, watcher, owner = authenticated_clients()
            reconcile(reader, watcher, owner, blocked, target, apply)
    except (GitHubError, InvalidRequest) as exc:
        log("watch_owned_failed", repo=target, reason=str(exc))
        return False
    except PollDeadline:
        log("watch_owned_failed", repo=target, reason="Watch pass deadline reached")
        return False
    return True
