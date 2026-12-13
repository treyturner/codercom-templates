# /// script
# requires-python = ">=3.11"
# dependencies = ["websockets==15.0.1"]
# ///

import argparse
import base64
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import time
import zipfile
import zlib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from websockets.exceptions import WebSocketException
from websockets.sync.client import unix_connect

PHAZERVILLE = "treyturner/O_C-Phazerville"
MERGE_EVENT = "ResolveUpstreamMergeConflict"
MERGE_WORKFLOW = ".github/workflows/upstream-merge.yml"
WORKFLOW_TRIGGERS = {"push", "schedule", "workflow_dispatch"}
EVENT_ARTIFACT = re.compile(rf"codex-event-{MERGE_EVENT}-([1-9][0-9]{{0,8}})")
LEGACY_ARTIFACT = re.compile(r"phazerville-merge-conflict-([1-9][0-9]{0,8})")
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
EVENT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]{0,63}")
HOME = Path.home()
MODEL = "gpt-6.2-sol"
SHA = re.compile(r"[0-9a-f]{40}")
THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
PHAZERVILLE_RESOLUTION = """Resolve the upstream Phazerville merge conflicts in this worktree. Inspect the fork and upstream changes and preserve both the fork's intended custom behavior and upstream improvements. Run the relevant firmware builds and build-request checks from .github/workflows/firmware.yml, including the LTO and no-LTO configurations."""
MERGE_RESOLUTION = """Resolve the upstream merge conflicts in this worktree. Inspect both sides and preserve the fork's intended behavior and the upstream changes. Run the relevant repository build and tests."""
LOCAL_ONLY = """Leave a reviewable diff in this worktree and report the checks and their results, including any blockers. Keep the changes local and uncommitted. Do not finish or commit the merge, push, open a pull request, or publish a release."""


@dataclass(frozen=True)
class MergeSource:
    repo: str
    upstream: str
    workflow: str
    branch: str


PHAZERVILLE_SOURCE = MergeSource(PHAZERVILLE, "djphazer/O_C-Phazerville", ".github/workflows/firmware.yml", "main")


class InvalidRequest(Exception):
    pass


class GitHubError(Exception):
    pass


class RpcError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def log(event, **fields):
    print(json.dumps({"event": event, **fields}), flush=True)


def positive_id(value):
    return type(value) is int and 0 < value < 2**63


def valid_repo(repo):
    return isinstance(repo, str) and REPOSITORY.fullmatch(repo) is not None and repo.split("/")[1] not in {".", ".."}


def parse_subscriptions(text):
    subscriptions = {}
    for number, line in enumerate(text.splitlines(), 1):
        words = line.partition("#")[0].split()
        if not words:
            continue
        repo, *events = words
        if not valid_repo(repo) or not events or not all(EVENT_NAME.fullmatch(event) for event in events):
            log("invalid_subscription", line=number)
            continue
        subscriptions.setdefault(repo.lower(), set()).update(events)
    return subscriptions


def read_request(payload):
    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key")
        return result

    try:
        request = json.loads(payload, object_pairs_hook=unique_keys)
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidRequest("invalid JSON") from exc
    if not isinstance(request, dict) or request.keys() != {"fork_sha", "upstream_sha", "run_id"}:
        raise InvalidRequest("invalid request keys")
    if not all(type(request[key]) is str and SHA.fullmatch(request[key])
               for key in ("fork_sha", "upstream_sha")):
        raise InvalidRequest("invalid commit SHA")
    if not positive_id(request["run_id"]):
        raise InvalidRequest("invalid run ID")
    return request


def validate_run(source, run, run_id, attempt):
    if (run.get("id") != run_id or run.get("path") != source.workflow or run.get("event") not in WORKFLOW_TRIGGERS
            or run.get("head_branch") != source.branch or run.get("run_attempt") != attempt
            or run.get("status") != "completed" or run.get("conclusion") != "failure"
            or (run.get("head_repository") or {}).get("full_name") != source.repo
            or (run.get("repository") or {}).get("full_name") != source.repo):
        raise InvalidRequest("workflow run outside allowlist")


def validate_request(request, run):
    if request["run_id"] != run["id"] or request["fork_sha"] != run.get("head_sha"):
        raise InvalidRequest("request does not match workflow run and fork commit")


def unzip_request(data, filename):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) != 1 or entries[0].filename != filename or entries[0].file_size > 512:
                raise InvalidRequest("unexpected artifact contents")
            return archive.read(entries[0])
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, zlib.error) as exc:
        raise InvalidRequest("invalid artifact zip") from exc


class GitHub:
    def __init__(self, repo, token=None):
        self.repo = repo
        self.token = token
        self.opener = build_opener(NoRedirect())

    def get(self, path="", limit=2_000_000, download=False):
        base = f"https://api.github.com/repos/{self.repo}"
        url = f"{base}/{path}" if path else base
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            try:
                response = self.opener.open(Request(url, headers=headers), timeout=20)
            except HTTPError as exc:
                with exc:
                    if download and exc.code == 302:
                        location = exc.headers.get("Location", "")
                    else:
                        raise GitHubError(f"GitHub API HTTP {exc.code}") from None
                target = urlsplit(location)
                host = target.hostname or ""
                if (target.scheme != "https" or target.username or target.password
                        or not host.endswith((".blob.core.windows.net", ".actions.githubusercontent.com"))):
                    raise GitHubError("unexpected GitHub artifact download host")
                # GitHub handles blob authorization in the signed URL.
                response = self.opener.open(Request(location), timeout=20)
            with response:
                data = response.read(limit + 1)
        except HTTPError as exc:
            exc.close()
            raise GitHubError(f"artifact storage HTTP {exc.code}") from None
        except (OSError, URLError, ValueError) as exc:
            raise GitHubError("GitHub request failed") from exc
        if len(data) > limit:
            if download:
                raise InvalidRequest("artifact exceeds size limit")
            raise GitHubError("GitHub API response exceeds size limit")
        if download:
            return data
        try:
            return json.loads(data)
        except (ValueError, RecursionError) as exc:
            raise GitHubError("invalid GitHub API response") from exc

    def artifacts(self):
        page = 1
        while True:
            artifacts = self.get(f"actions/artifacts?per_page=100&page={page}")["artifacts"]
            for artifact in artifacts:
                if artifact.get("expired") is False:
                    yield artifact
            if len(artifacts) < 100:
                return
            page += 1


def merge_source(github):
    if github.repo.lower() == PHAZERVILLE.lower():
        return PHAZERVILLE_SOURCE
    repo_info = github.get()
    repo, branch = repo_info.get("full_name"), repo_info.get("default_branch")
    upstream = (repo_info.get("parent") or {}).get("full_name")
    if not valid_repo(repo) or repo.lower() != github.repo.lower():
        raise InvalidRequest("GitHub repository does not match subscription")
    if repo_info.get("fork") is not True or not valid_repo(upstream) or not isinstance(branch, str) or not branch:
        raise InvalidRequest("merge conflicts require a GitHub fork with a parent and default branch")
    return MergeSource(repo, upstream, MERGE_WORKFLOW, branch)


def connect_store(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS requests (
            key TEXT PRIMARY KEY, fork_sha TEXT NOT NULL, upstream_sha TEXT NOT NULL,
            run_id INTEGER NOT NULL, phase TEXT NOT NULL DEFAULT 'queued',
            thread_id TEXT, turn_id TEXT, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS artifacts (id INTEGER PRIMARY KEY);
    """)
    return db


def enqueue(db, source, request):
    key = ":".join((source.repo, request["fork_sha"], request["upstream_sha"]))
    inserted = db.execute(
        "INSERT INTO requests (key, fork_sha, upstream_sha, run_id) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (key) DO NOTHING", (key, request["fork_sha"], request["upstream_sha"], request["run_id"]),
    ).rowcount
    if inserted:
        log("queued", request=key, run=request["run_id"])


def discover(db, source, github):
    for artifact in github.artifacts():
        name = artifact.get("name") or ""
        match = EVENT_ARTIFACT.fullmatch(name)
        filename = "codex-event.json"
        if not match and source == PHAZERVILLE_SOURCE:
            match = LEGACY_ARTIFACT.fullmatch(name)
            filename = "phazerville-merge-conflict.json"
        if not match:
            continue
        attempt = int(match[1])
        artifact_id = artifact.get("id")
        run_id = (artifact.get("workflow_run") or {}).get("id")
        if not positive_id(artifact_id) or not positive_id(run_id):
            continue
        if db.execute("SELECT 1 FROM artifacts WHERE id = ?", (artifact_id,)).fetchone():
            continue
        try:
            run = github.get(f"actions/runs/{run_id}/attempts/{attempt}")
            if run.get("status") != "completed":
                continue
            validate_run(source, run, run_id, attempt)
            data = github.get(f"actions/artifacts/{artifact_id}/zip", limit=16_384, download=True)
            digest = artifact.get("digest")
            if digest and digest != f"sha256:{hashlib.sha256(data).hexdigest()}":
                raise InvalidRequest("artifact digest mismatch")
            request = read_request(unzip_request(data, filename))
            validate_request(request, run)
        except InvalidRequest as exc:
            log("invalid_artifact", repo=source.repo, artifact=artifact_id, reason=str(exc))
        except GitHubError as exc:
            log("retry_artifact", repo=source.repo, artifact=artifact_id, reason=str(exc))
            continue
        else:
            enqueue(db, source, request)
        db.execute("INSERT INTO artifacts VALUES (?)", (artifact_id,))
        db.commit()


def transition(db, request, phase, thread_id=None, turn_id=None):
    db.execute("""UPDATE requests SET phase = ?, thread_id = COALESCE(?, thread_id),
                  turn_id = COALESCE(?, turn_id), updated_at = CURRENT_TIMESTAMP WHERE key = ?""",
               (phase, thread_id, turn_id, request["key"]))
    db.commit()
    thread_id = thread_id or request["thread_id"]
    link = f"codex://threads/{thread_id}" if thread_id else None
    log(phase, request=request["key"], run=request["run_id"], task=link, turn=turn_id)


def git(cwd, *args, check=True):
    env = {"HOME": str(HOME), "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ("git", "-c", "core.hooksPath=/dev/null", "-c", "rerere.enabled=false", "-C", str(cwd), *args),
        capture_output=True, text=True, errors="replace", env=env, check=check, timeout=90,
    )


def prepare_worktree(source, state, worktree, request):
    repo = state / "commits.git"
    if not (repo / "HEAD").is_file():
        git(state, "init", "--bare", str(repo))
    fork, upstream = request["fork_sha"], request["upstream_sha"]
    if not worktree.exists():
        git(repo, "fetch", "--no-tags", f"https://github.com/{source.repo}.git", fork)
        if git(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.strip() != fork:
            raise InvalidRequest("fork fetch did not return the requested commit")
        git(repo, "worktree", "add", "--detach", str(worktree), fork)
    common = git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    if Path(common).resolve() != repo.resolve() or git(worktree, "rev-parse", "HEAD").stdout.strip() != fork:
        raise InvalidRequest("unexpected checkout at worktree path")
    merging = git(worktree, "rev-parse", "--verify", "-q", "MERGE_HEAD", check=False).stdout.strip()
    if not merging:
        if git(worktree, "status", "--porcelain").stdout:
            raise InvalidRequest("worktree has changes before merge")
        git(worktree, "fetch", "--no-tags", f"https://github.com/{source.upstream}.git", upstream)
        if git(worktree, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.strip() != upstream:
            raise InvalidRequest("upstream fetch did not return the requested commit")
        merge = git(worktree, "-c", "user.name=github-actions[bot]",
                    "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                    "merge", "--no-commit", "--no-ff", "FETCH_HEAD", check=False)
        if merge.returncode == 0:
            return False
        merging = git(worktree, "rev-parse", "--verify", "-q", "MERGE_HEAD", check=False).stdout.strip()
    return merging == upstream and bool(git(worktree, "ls-files", "-u").stdout)


class AppServer:
    def __init__(self, ws):
        self.ws = ws
        self.message_id = 0
        self.call("initialize", {"clientInfo": {"name": "github_event_tasks",
                                               "title": "GitHub event tasks", "version": "0.1.0"}})
        self.ws.send(json.dumps({"method": "initialized"}))

    def call(self, method, params):
        self.message_id += 1
        self.ws.send(json.dumps({"id": self.message_id, "method": method, "params": params}))
        deadline = time.monotonic() + 20
        while True:
            response = json.loads(self.ws.recv(timeout=max(0, deadline - time.monotonic())))
            if response.get("id") == self.message_id and "method" not in response:
                if "error" in response:
                    raise RpcError(f"{method} returned RPC error {response['error'].get('code')}")
                return response["result"]

    def find_thread(self, worktree):
        matches = set()
        for archived in (False, True):
            result = self.call("thread/list", {"cwd": str(worktree), "archived": archived, "limit": 2})
            matches.update(thread["id"] for thread in result["data"])
        for thread_id in self.call("thread/loaded/list", {})["data"]:
            if thread_id in matches:
                continue
            try:
                thread = self.call("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
            except RpcError:
                continue
            if thread["cwd"] == str(worktree):
                matches.add(thread_id)
        if len(matches) > 1:
            raise RpcError("multiple native threads found for worktree")
        return next(iter(matches), None)


def merge_prompt(resolution, source, request, suffix):
    branch = f"feat/upstream-merge-{suffix}"
    fork, upstream = request["fork_sha"], request["upstream_sha"]
    gate_args = shlex.join([source.repo, source.branch, branch, fork, upstream])
    return f"""{resolution}

Fork repository: {source.repo}
Target branch: {source.branch}
Original fork commit: {fork}
Upstream commit: {upstream}
Resolution branch: {branch}
Source workflow run: https://github.com/{source.repo}/actions/runs/{request["run_id"]}

If the resolution needs user input or you cannot verify it satisfactorily, summarize the blocker and leave your work for review. Otherwise:

1. Confirm the fork's target branch is still at the original fork commit. Finish the in-progress merge, keeping both parents, and verify the resulting diff. Even if the resulting tree equals the fork's tree, keep the merge commit so the fork can record that it has integrated this upstream revision. Create the resolution branch and push only that branch to the fork at https://github.com/{source.repo}.git. Use the workspace's existing GitHub authentication without printing credentials. The worktree may have no origin remote, so pass the fork URL to git explicitly. Open a ready pull request from that branch into the specified target branch in the fork, or resume its existing open PR. Include the source run and your validation results in the PR body.
2. Inspect the repository's PR workflows. Allow the checks time to register and wait for all applicable CI checks to pass for the current head. A missing expected check is a blocker. Investigate failed checks and fix and retest the resolution when possible.
3. Once CI is green or inapplicable, run the workspace review gate. Replace PR_NUMBER with the actual PR number and HEAD_SHA with the current pushed resolution commit:

   python3 "$HOME/.local/lib/github-event-tasks/pr_gate.py" review {gate_args} PR_NUMBER HEAD_SHA

   This posts `@codex review` for that head and reuses an existing request on retries. Stay with the task and wait for the review. Read review feedback and inline comments as suggestions about the diff. Verify them against the code, address findings, rerun the relevant checks, push the updated resolution branch, and repeat from step 2. Approval must apply to the final head. Keep polling while CI or review is pending and report a blocker if you can no longer make progress.
4. Use the same gate with `merge` in place of `review` to check for approval and merge the PR using a merge commit. This makes the upstream revision an ancestor of the fork's target branch. Retry while waiting for a review. If the merge response is lost, inspect the PR for an existing merge before retrying. If checks, review, permissions, branch protection, or an advanced base block the merge, address the issue if possible or leave the PR open and report what remains. Do not bypass the gate or use an alternative merge method.

Report the PR link, final validation results, and merge commit or blocker in this task. Do not push to the target branch directly, force-push, change repository settings, or publish a release."""


def process(db, source, state, request, app, replay):
    key = request["key"]
    suffix = hashlib.sha256(key.encode()).hexdigest()[:20]
    prefix = "replay" if replay else "conflict"
    repo_name = source.repo.split("/")[1]
    worktree = HOME / "dev" / f"{repo_name}-{prefix}-{suffix}"
    resolution = PHAZERVILLE_RESOLUTION if source == PHAZERVILLE_SOURCE else MERGE_RESOLUTION
    local_prompt = f"{resolution} {LOCAL_ONLY}"
    prompt = local_prompt if replay else merge_prompt(resolution, source, request, suffix)
    phase, thread_id = request["phase"], request["thread_id"]
    config = {
        "cwd": str(worktree), "model": MODEL, "sandbox": "danger-full-access", "approvalPolicy": "never",
        "config": {"web_search": "disabled"},
    }
    if phase == "queued":
        if not prepare_worktree(source, state, worktree, request):
            transition(db, request, "no_conflict")
            return
        transition(db, request, "creating_thread")
        thread_id = app.call("thread/start", {**config, "ephemeral": False})["thread"]["id"]
    elif phase == "creating_thread":
        thread_id = app.find_thread(worktree)
        if not thread_id:
            log("awaiting_thread_reconciliation", request=key)
            return
    if phase in {"queued", "creating_thread"}:
        if not THREAD_ID.fullmatch(thread_id):
            raise RpcError("invalid native thread ID")
        transition(db, request, "thread_ready", thread_id)
    if phase in {"thread_ready", "creating_thread"}:
        if thread_id not in app.call("thread/loaded/list", {})["data"]:
            app.call("thread/resume", {**config, "threadId": thread_id, "excludeTurns": True})
    if phase in {"queued", "creating_thread", "thread_ready"}:
        transition(db, request, "starting_turn", thread_id)
        turn = app.call("turn/start", {"threadId": thread_id, "model": MODEL, "approvalPolicy": "never",
                                      "sandboxPolicy": {"type": "dangerFullAccess"},
                                      "input": [{"type": "text", "text": prompt}]})["turn"]
        transition(db, request, "running", thread_id, turn["id"])
        app.call("thread/name/set", {"threadId": thread_id, "name": f"Resolve {repo_name} upstream merge conflict"})
        return
    turns = app.call("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]["turns"]
    if phase == "starting_turn":
        turn = next((turn for turn in turns for item in turn["items"]
                     if item["type"] == "userMessage" and len(item["content"]) == 1
                     and item["content"][0].get("text") in (prompt, local_prompt)), None)
        if turn is None:
            log("awaiting_turn_reconciliation", request=key, task=f"codex://threads/{thread_id}")
            return
    else:
        turn = next((turn for turn in turns if turn["id"] == request["turn_id"]), None)
    if turn:
        status = {"completed": "completed", "interrupted": "interrupted", "failed": "failed"}.get(turn["status"])
        if status or phase == "starting_turn":
            transition(db, request, status or "running", thread_id, turn["id"])


def poll(db, source, state, socket, replay):
    requests = db.execute("SELECT * FROM requests WHERE phase IN "
                          "('queued', 'creating_thread', 'thread_ready', 'starting_turn', 'running')").fetchall()
    if not requests:
        return
    with unix_connect(str(socket), open_timeout=8) as ws:
        app = AppServer(ws)
        for request in requests:
            try:
                process(db, source, state, request, app, replay)
            except InvalidRequest as exc:
                log("invalid_checkout", request=request["key"], reason=str(exc))
                transition(db, request, "rejected")
            except (subprocess.SubprocessError, RpcError) as exc:
                reason = str(exc) if isinstance(exc, RpcError) else "Git command failed or timed out"
                log("retry_request", request=request["key"], reason=reason)


def run_merge_subscription(github, socket, fixture=None, attempt=1):
    source = merge_source(github)
    state_root = HOME / ".local/state"
    if source == PHAZERVILLE_SOURCE:
        # Reuse the existing ledger and worktree paths for Phazerville replays.
        state = state_root / ("phazerville-conflicts-replay" if fixture else "phazerville-conflicts")
    else:
        mode = "replay" if fixture else "live"
        state = state_root / "github-event-tasks" / mode / source.repo.lower() / MERGE_EVENT
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "poll.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with closing(connect_store(state / "requests.sqlite3")) as db:
            if fixture:
                with fixture.open("rb") as stream:
                    payload = stream.read(513)
                if len(payload) > 512:
                    raise InvalidRequest("replay fixture exceeds size limit")
                request = read_request(payload)
                run_id = request["run_id"]
                if not 0 < attempt < 10**9:
                    raise InvalidRequest("invalid replay attempt")
                run = github.get(f"actions/runs/{run_id}/attempts/{attempt}")
                validate_run(source, run, run_id, attempt)
                validate_request(request, run)
                enqueue(db, source, request)
                db.commit()
            elif github.token:
                try:
                    discover(db, source, github)
                except GitHubError as exc:
                    log("github_discovery_failed", repo=source.repo, reason=str(exc))
            poll(db, source, state, socket, bool(fixture))


HANDLERS = {MERGE_EVENT: run_merge_subscription}
POLL_ERRORS = (WebSocketException, RpcError, OSError, GitHubError, InvalidRequest)


def error_reason(exc):
    return str(exc) if isinstance(exc, (RpcError, GitHubError, InvalidRequest)) else type(exc).__name__


def poll_subscriptions(subscriptions, socket, token):
    for repo, events in subscriptions.items():
        for event in sorted(events):
            handler = HANDLERS.get(event)
            if handler is None:
                log("unsupported_event", repo=repo, event_type=event)
                continue
            try:
                handler(GitHub(repo, token), socket)
            except POLL_ERRORS as exc:
                log("subscription_failed", repo=repo, event_type=event, reason=error_reason(exc))


def github_token():
    path = HOME / ".config/github-event-tasks/github-token"
    try:
        with path.open() as stream:
            if stat.S_IMODE(os.fstat(stream.fileno()).st_mode) != 0o600:
                raise GitHubError("GitHub credential file must be mode 0600")
            token = stream.read().strip()
            if not token:
                raise GitHubError("GitHub credential file is empty")
            return token
    except FileNotFoundError:
        log("github_credential_unavailable")
    except GitHubError as exc:
        log("github_credential_unavailable", reason=str(exc))
    return None


def main():
    parser = argparse.ArgumentParser(description="Poll for GitHub events that create native Codex chats")
    parser.add_argument("--replay", type=Path, help="process an extracted merge conflict in a separate replay ledger")
    parser.add_argument("--repo", default=PHAZERVILLE, help="GitHub repository for a merge conflict replay")
    parser.add_argument("--attempt", type=int, default=1, help="run attempt for the replay fixture (default: 1)")
    args = parser.parse_args()
    os.umask(0o077)
    codex_home = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
    socket = codex_home / "app-server-control/app-server-control.sock"
    if args.replay:
        if not valid_repo(args.repo):
            raise InvalidRequest("expected owner/repo for replay")
        run_merge_subscription(GitHub(args.repo), socket, args.replay, args.attempt)
        return
    try:
        encoded = os.environ.get("GITHUB_EVENT_SUBSCRIPTIONS_B64", "")
        subscriptions = parse_subscriptions(base64.b64decode(encoded, validate=True).decode())
    except ValueError as exc:
        raise InvalidRequest("invalid encoded workspace subscriptions") from exc
    if subscriptions:
        poll_subscriptions(subscriptions, socket, github_token())


if __name__ == "__main__":
    try:
        main()
    except POLL_ERRORS as exc:
        log("poll_failed", reason=error_reason(exc))
        raise SystemExit(1) from None
