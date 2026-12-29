import base64
import fcntl
import io
import json
import os
import tempfile
import unittest
from contextlib import closing, nullcontext
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import alerts
import dependabot as dep
import poll


REPO = dep.NUREVOLUTION
REPO_ID = 1359493414
BATCH = "a58e38e121ed15b04429"
MERGE = "781917abe40aa0c2d37d553dbaa6e3e1684f4b86"
PARENT = "09acb8a9b256dd551cca0da614effb4a4eac7fdf"
HEAD = "6113a885dabbf6b59758881262bd69b7227ffdb8"
RELEASE = "0873e5b885e93c39a7e5f21799db51d37d1a2d77"
REPAIR = "8dab7d664e5c3c118b0f8a13c6a110a7ef4f31a5"
NEXT = "912943657fde767f07970bafc9bb79984e5d240f"
THREAD = "01a268b6-29c7-7ff0-8991-c20be7d87675"
MERGED_AT = "2026-12-29T05:30:11Z"
VERIFY, CODEQL, DEPLOY = 52485430573, 52485430597, 52487506462
OLD_VERIFY, OLD_CODEQL, OLD_DEPLOY = 52456909950, 52456909951, 52458782942
DEPLOYMENT, STATUS = 8926476910, 26092816567
PUBLISH_JOB, DEPLOY_JOB = 162376664562, 162377206627
WORKFLOW_IDS = {"verify.yml": 353410923, "codeql.yml": 359099051, "deploy.yml": 354579367}
FILES = ["package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml"]
FAILURE = f"run-{OLD_DEPLOY}-1"
REPAIR_READY = "followup-ready-116"


def action_title(run, sha, attempt=1):
    return f"Deploy Verify {run}/{attempt} at {sha}"


def action_run(workflow, run_id, sha, conclusion="success", **fields):
    return {"id": run_id, "run_attempt": 1, "path": f".github/workflows/{workflow}",
            "workflow_id": WORKFLOW_IDS[workflow], "head_sha": sha, "head_branch": "main",
            "event": dep.PRODUCTION_WORKFLOWS[workflow], "head_repository": {"full_name": REPO},
            "repository": {"full_name": REPO}, "status": "completed", "conclusion": conclusion, **fields}


def action_job(run, job_id, name, **fields):
    return {"id": job_id, "run_id": run["id"], "run_attempt": run["run_attempt"], "head_sha": run["head_sha"],
            "status": "completed", "conclusion": "success", "name": name,
            "completed_at": "2026-12-29T09:06:59Z", **fields}


def comparison(base, *paths):
    return {"status": "ahead", "ahead_by": 1, "behind_by": 0, "base_commit": {"sha": base},
            "merge_base_commit": {"sha": base}, "files": [{"filename": path, "status": "modified"} for path in paths]}


def pull(number, sha, branch, **fields):
    repo = {"id": REPO_ID, "full_name": REPO}
    return {"number": number, "head": {"sha": sha, "ref": branch, "repo": repo.copy()},
            "base": {"ref": "main", "repo": repo.copy()}, **fields}


def pending(message="Original message", **fields):
    return {"state": "pending", "message": message, **fields}


class ProductionReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.home / ".local/state/github-event-tasks" / REPO / dep.DEPENDABOT_EVENT
        self.state.mkdir(parents=True)
        self.enterContext(patch.object(dep, "HOME", self.home))
        self.enterContext(patch.object(poll, "HOME", self.home))
        self.api = Mock(repo=REPO, token="fixture")
        self.reader = Mock(repo=REPO, token=None)
        self.app = Mock()
        self.enterContext(patch.object(dep, "app_server", side_effect=lambda socket: nullcontext(self.app)))
        self.public = self.enterContext(patch.object(dep, "GitHub", return_value=self.reader))
        self.writer = self.enterContext(patch.object(dep, "scoped_client", return_value=self.api))
        self.health = self.enterContext(patch.object(dep, "production_is_running", side_effect=lambda sha: sha == RELEASE))
        self.restart_fixture()

    def restart_fixture(self):
        self.api.reset_mock()
        self.reader.reset_mock()
        self.app.reset_mock()
        self.writer.reset_mock()
        self.public.reset_mock()
        self.health.reset_mock(side_effect=True, return_value=True)
        self.health.side_effect = lambda sha: sha == RELEASE
        self.review = Mock()
        self.batch = {
            "id": BATCH, "phase": "monitoring", "head": HEAD, "base": PARENT, "pr": 114,
            "branch": "dependabot/npm_and_yarn/minor-and-patch-8b43f974a6", "sources": [{"number": 114, "sha": HEAD}],
            "direct": True, "merge_sha": MERGE, "merged_at": MERGED_AT, "merge_fetched": True,
            "postmerge_failure": True, "followup_pr": 116, "followup_ready": True, "since": 100,
            "thread": THREAD, "creating_thread": True,
            "notices": {},
        }
        for key in ("start", "run-52265213425-1", f"review-{HEAD}", "merged", FAILURE, REPAIR_READY):
            self.batch["notices"][key] = {"state": "sent", "message": f"Recorded notice {key}"}
        self.worktree = dep.batch_checkout(REPO, self.batch)
        (self.worktree / ".git").mkdir(parents=True, exist_ok=True)
        self.pulls = {
            114: pull(114, HEAD, self.batch["branch"], state="closed", merged=True, merge_commit_sha=MERGE,
                      merged_at=MERGED_AT),
            115: pull(115, NEXT, "dependabot/npm_and_yarn/later", state="open", draft=False,
                      user={"type": "Bot", "login": dep.BOT}),
            116: pull(116, REPAIR, f"deps/repair-{BATCH}", state="open", merged=False, draft=False,
                      body=f"<!-- dependabot-batch:{BATCH} -->"),
        }
        self.repo = {"full_name": REPO, "id": REPO_ID, "default_branch": "main", "archived": False,
                     "visibility": "public", "allow_merge_commit": True}
        self.ref = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": RELEASE}}
        self.runs = {
            OLD_VERIFY: action_run("verify.yml", OLD_VERIFY, MERGE),
            OLD_CODEQL: action_run("codeql.yml", OLD_CODEQL, MERGE),
            OLD_DEPLOY: action_run("deploy.yml", OLD_DEPLOY, MERGE, "failure",
                                   display_title=action_title(OLD_VERIFY, MERGE)),
            VERIFY: action_run("verify.yml", VERIFY, RELEASE),
            CODEQL: action_run("codeql.yml", CODEQL, RELEASE),
            DEPLOY: action_run("deploy.yml", DEPLOY, RELEASE, display_title=action_title(VERIFY, RELEASE)),
        }
        self.jobs = {OLD_VERIFY: [action_job(self.runs[OLD_VERIFY], 5343, "publish")],
                     VERIFY: [action_job(self.runs[VERIFY], PUBLISH_JOB, "publish")],
                     OLD_DEPLOY: [], DEPLOY: [action_job(
                         self.runs[DEPLOY], DEPLOY_JOB, "deploy",
                         steps=[{"name": name, "status": "completed", "conclusion": "success"}
                                for name in sorted(dep.PROMOTION_STEPS)],
                     )]}
        self.deployments = [{"id": DEPLOYMENT, "created_at": "2026-12-29T09:05:22Z", "environment": "production",
                             "sha": RELEASE, "ref": "main", "task": "deploy"}]
        self.statuses = [{"id": STATUS, "created_at": "2026-12-29T09:07:00Z",
                          "environment": "production", "state": "success",
                          "log_url": f"https://github.com/{REPO}/actions/runs/{DEPLOY}/job/{DEPLOY_JOB}"}]
        self.compare = {(PARENT, MERGE): comparison(PARENT, *FILES),
                        (MERGE, RELEASE): comparison(MERGE, "src/lib/navigation.ts", "README.md")}
        self.commits = {MERGE: {"sha": MERGE, "parents": [{"sha": PARENT}, {"sha": HEAD}]}}
        self.turns = []
        self.loaded = True
        self.archived = False
        self.api.get_object.side_effect = self.api_object
        self.api.collection.side_effect = self.api_collection
        self.api.write.side_effect = AssertionError("unexpected write to GitHub")
        self.reader.get.side_effect = self.public_record
        self.app.call.side_effect = self.app_call
        self.app.find_thread.side_effect = AssertionError("unexpected thread search")
        with closing(dep.ledger(self.state / "batches.sqlite3")) as db:
            db.execute("DELETE FROM batches")
            db.execute("DELETE FROM observed")
            dep.save(db, self.batch)

    def api_object(self, endpoint=""):
        path = urlsplit(endpoint).path
        parts = path.split("/")
        if not path:
            return deepcopy(self.repo)
        if path == "git/ref/heads/main":
            return deepcopy(self.ref)
        if parts[0] == "pulls":
            return deepcopy(self.pulls[int(parts[1])])
        if parts[0] == "compare":
            return deepcopy(self.compare[tuple(parts[1].split("..."))])
        if parts[0] == "commits":
            return deepcopy(self.commits[parts[1]])
        if path == "actions/permissions":
            return {"enabled": True}
        if path.startswith("actions/workflows/"):
            return {"id": WORKFLOW_IDS[parts[2]], "state": "active", "path": f".github/workflows/{parts[2]}"}
        if path.startswith("actions/runs/"):
            run = self.runs[int(parts[2])]
            if path.endswith(f"/attempts/{run['run_attempt']}"):
                return deepcopy(run)
        raise AssertionError(endpoint)

    def api_collection(self, endpoint, key=None):
        url = urlsplit(endpoint)
        parts = url.path.split("/")
        if url.path == "pulls":
            filters = parse_qs(url.query)
            if "head" in filters:
                return iter([deepcopy(pr) for pr in self.pulls.values()
                             if f"treyturner:{pr['head']['ref']}" in filters["head"]])
            return iter([deepcopy(self.pulls[115])] if 115 in self.pulls else [])
        if url.path == "pulls/115/commits":
            return iter([{"sha": NEXT, "author": {"login": dep.BOT},
                          "commit": {"verification": {"verified": True}}}])
        if key == "workflow_runs":
            return iter(deepcopy(run) for run in self.runs.values() if run["path"].endswith(f"/{parts[2]}"))
        if key == "jobs":
            return iter(deepcopy(self.jobs.get(int(parts[2]), [])))
        raise AssertionError(endpoint)

    def public_record(self, endpoint):
        if endpoint == "deployments?environment=production&per_page=1":
            return deepcopy(self.deployments)
        if endpoint == f"deployments/{self.deployments[0]['id']}/statuses?per_page=1":
            return deepcopy(self.statuses)
        raise AssertionError(endpoint)

    def app_call(self, method, params):
        if method == "thread/read":
            return {"thread": {"id": THREAD, "cwd": str(self.worktree), "turns": deepcopy(self.turns)}}
        if method == "thread/loaded/list":
            return {"data": [THREAD] if self.loaded else []}
        if method == "thread/list":
            return {"data": [{"id": THREAD}] if self.archived else []}
        raise AssertionError(f"unexpected App Server mutation: {method}")

    def save_batch(self):
        with closing(dep.ledger(self.state / "batches.sqlite3")) as db:
            dep.save(db, self.batch)

    def stored(self):
        with closing(dep.ledger(self.state / "batches.sqlite3")) as db:
            return [json.loads(row[0]) for row in db.execute("SELECT record FROM batches ORDER BY rowid")]

    def poll(self, now=1000, *, alerts_enabled=False):
        # Leave discovery, monitoring, notice capture, SQLite, and the lock real.
        # An ordinary repair may be considered after ineligible evidence, but may never write in a fixture.
        with patch.object(dep, "review_followup", self.review):
            dep.service_repo(self.api, self.state / "fixture.sock", self.state, now, coordinate_alerts=alerts_enabled)

    def prepare_unsaved_repair(self, *, stale=False):
        del self.batch["followup_pr"], self.batch["followup_ready"], self.batch["notices"][REPAIR_READY]
        self.save_batch()
        self.statuses[0]["state"] = "pending"
        repair = self.pulls.pop(116)
        branch = repair["head"]["ref"]
        git = dep.git
        git(self.worktree, "init", "-b", "main")
        (self.worktree / "source.txt").write_text("base\n")
        git(self.worktree, "add", ".")
        git(self.worktree, "commit", "-m", "Original base")
        target = dep.git_head(self.worktree)
        git(self.worktree, "switch", "-c", branch)
        (self.worktree / "source.txt").write_text("repair\n")
        git(self.worktree, "commit", "-am", "Repair local failure")
        repair["head"]["sha"] = dep.git_head(self.worktree)
        if stale:
            git(self.worktree, "switch", "main")
            (self.worktree / "source.txt").write_text("maintainer update\n")
            git(self.worktree, "commit", "-am", "Advance main independently")
            target = dep.git_head(self.worktree)
            git(self.worktree, "switch", branch)

        def simulate_git(worktree, command, *args, **kwargs):
            if command == "fetch":
                return git(worktree, "update-ref", "refs/remotes/batch-target/main", target)
            if command == "push":
                return Mock(returncode=0)
            return git(worktree, command, *args, **kwargs)

        return repair, simulate_git

    def assert_next_batch_admitted_once(self, now):
        with (patch.object(dep, "checkout", return_value=False), patch.object(dep, "cleanup_batch") as cleanup):
            dep.service_repo(self.api, None, self.state, now)
            dep.service_repo(self.api, None, self.state, now + dep.SETTLE - 1)
            self.assertEqual(len(self.stored()), 1)
            dep.service_repo(self.api, None, self.state, now + dep.SETTLE)
            dep.service_repo(self.api, None, self.state, now + dep.SETTLE + 1)
            if self.stored()[0]["phase"] == "superseded":
                cleanup.assert_not_called()
        _, frozen = self.stored()
        self.assertEqual(frozen["sources"], [{"number": 115, "sha": NEXT}])
        self.assertEqual(frozen["phase"], "staging")

    def test_lost_repair_creation_reply_reconciles_open_closed_and_merged_repairs(self):
        for outcome in ("open", "closed", "merged"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory(dir=self.home) as checkout:
                self.restart_fixture()
                self.worktree = Path(checkout)
                repair, simulated_git = self.prepare_unsaved_repair()

                def lost_reply(method, path, data):
                    self.assertEqual((method, path), ("POST", "pulls"))
                    self.assertEqual(data["head"], repair["head"]["ref"])
                    self.assertIn(f"<!-- dependabot-batch:{BATCH} -->", data["body"])
                    self.pulls[116] = deepcopy(repair)
                    raise dep.GitHubError("connection lost after GitHub accepted the repair")

                def app_call(method, params):
                    if method == "turn/start":
                        text = params["input"][0]["text"]
                        self.assertTrue(f"/ followup-merged-{RELEASE}\n" in text or "/ complete\n" in text)
                        return {"turn": {"id": "fixture"}}
                    return self.app_call(method, params)

                collection = self.api.collection.side_effect

                def list_without_merge_flag(endpoint, key=None):
                    for item in collection(endpoint, key):
                        if item.get("number") == 116:
                            item.pop("merged", None)
                        yield item

                self.api.collection.side_effect = list_without_merge_flag
                self.api.write.side_effect = lost_reply
                self.app.call.side_effect = app_call
                with (patch.object(dep, "batch_checkout", side_effect=lambda repo, batch:
                                   self.worktree if batch["id"] == BATCH else self.home / batch["id"]),
                      patch.object(dep, "git", side_effect=simulated_git) as git):
                    dep.service_repo(self.api, None, self.state, 1000)
                    self.assertNotIn("followup_pr", self.stored()[0])
                    self.api.write.assert_called_once()
                    if outcome == "merged":
                        self.pulls[116].update(state="closed", merged=True, merge_commit_sha=RELEASE,
                                               merged_at="2026-12-29T08:45:00Z")
                    else:
                        self.pulls[116]["state"] = outcome
                    self.statuses[0]["state"] = "success"
                    self.api.get_object.reset_mock()

                    dep.service_repo(self.api, None, self.state, 1001)
                    adopted = self.stored()[0]
                    self.api.get_object.assert_any_call("pulls/116")
                    self.assertEqual(adopted["followup_pr"], 116)
                    self.assertEqual(adopted["phase"], "monitoring")
                    self.assertNotIn("superseding_deployment", adopted)

                    dep.service_repo(self.api, None, self.state, 1002)
                    resolved = self.stored()[0]
                    if outcome == "merged":
                        self.assertEqual(resolved["phase"], "complete")
                        self.assertEqual(resolved["followup_merge_sha"], RELEASE)
                        self.assertNotIn("superseding_deployment", resolved)
                    else:
                        self.assertEqual(resolved["phase"], "superseded")
                        self.assertEqual(resolved["superseding_deployment"]["repair"],
                                         {"pr": 116, "head": repair["head"]["sha"], "state": outcome})
                    self.assert_next_batch_admitted_once(1003)
                    self.api.write.assert_called_once()
                    self.assertEqual(sum(call.args[1] == "push" for call in git.call_args_list), 1)
                    self.assertEqual(self.pulls[116]["state"], "closed" if outcome == "merged" else outcome)

    def test_stale_repair_overload_then_green_deployment_suppresses_once_after_restart(self):
        repair, simulated_git = self.prepare_unsaved_repair(stale=True)
        head = repair["head"]["sha"]
        key = f"stale-repair-{head}"
        starts = []

        def app_call(method, params):
            if method == "turn/start":
                starts.append(params)
                if len(starts) == 1:
                    raise dep.RpcError("fixture overload", code=dep.APP_OVERLOADED)
            return self.app_call(method, params)

        self.app.call.side_effect = app_call
        with patch.object(dep, "git", side_effect=simulated_git) as git:
            dep.service_repo(self.api, None, self.state, 1000)
            rejected = self.stored()[0]["notices"][key]
            self.assertEqual(rejected["state"], "pending")
            self.assertEqual(rejected["start_rejections"], 1)
            self.assertEqual(len(starts), 1)
            self.statuses[0]["state"] = "success"
            dep.service_repo(self.api, None, self.state, 1001)
            self.assertEqual(self.stored()[0]["phase"], "superseded")
            self.assert_suppressed(key, rejected)
            self.assertEqual(rejected["provenance"],
                             {"kind": "stale_repair", "batch": BATCH, "merge_sha": MERGE, "repair_head": head})
            with patch.object(dep.time, "time", return_value=rejected["retry_at"] + 1):
                self.assert_next_batch_admitted_once(1002)
            self.assert_suppressed(key, rejected)
            self.assertEqual(self.stored()[0]["superseding_deployment"]["suppressed_notices"], [key])
            self.assertEqual(len(starts), 1)
            self.api.write.assert_not_called()
            self.writer.assert_not_called()
            self.assertFalse(any(call.args[1] == "push" for call in git.call_args_list))

    def test_discovered_repair_with_ambiguous_or_mismatched_identity_stays_held(self):
        for scenario in ("duplicate", "wrong number", "wrong head", "wrong marker", "wrong repository",
                         "unknown merge state", "invalid merged SHA"):
            with self.subTest(scenario=scenario):
                self.restart_fixture()
                del self.batch["followup_pr"], self.batch["followup_ready"]
                self.save_batch()
                if scenario == "duplicate":
                    self.pulls[117] = dict(self.pulls[116], number=117)

                def full_detail(endpoint=""):
                    data = self.api_object(endpoint)
                    if endpoint == "pulls/116":
                        if scenario == "wrong number":
                            data["number"] = 117
                        elif scenario == "wrong head":
                            data["head"]["sha"] = NEXT
                        elif scenario == "wrong marker":
                            data["body"] = "<!-- dependabot-batch:different -->"
                        elif scenario == "wrong repository":
                            data["head"]["repo"]["full_name"] = "unrelated/fork"
                        elif scenario == "unknown merge state":
                            data.pop("merged")
                        elif scenario == "invalid merged SHA":
                            data.update(state="closed", merged=True, merge_commit_sha=MERGE, merged_at=MERGED_AT)
                    return data

                self.api.get_object.side_effect = full_detail
                for now in (1000, 1001):
                    self.poll(now)
                    record = self.stored()[0]
                    self.assertEqual(record["phase"], "monitoring")
                    self.assertNotIn("followup_pr", record)
                    self.assertNotIn("superseding_deployment", record)
                self.review.assert_not_called()
                self.assert_no_remote_changes()

    def test_unproven_or_ambiguous_stale_repair_notice_stays_held(self):
        key = f"stale-repair-{REPAIR}"
        provenance = {"kind": "stale_repair", "batch": BATCH, "merge_sha": MERGE, "repair_head": REPAIR}
        cases = [
            pending(),
            pending(provenance=dict(provenance, batch="another-batch")),
            pending(provenance=dict(provenance, merge_sha=NEXT)),
            pending(provenance=dict(provenance, repair_head=NEXT)),
            pending(state="sending", prompt="lost response", provenance=provenance),
        ]
        for entry in cases:
            with self.subTest(entry=entry):
                self.restart_fixture()
                self.batch["notices"][key] = entry
                self.save_batch()
                for now in (1000, 1001):
                    self.poll(now)
                    record = self.stored()[0]
                    self.assertEqual(record["phase"], "monitoring")
                    self.assertEqual(record["notices"][key], entry)
                self.assertEqual({c.args[0] for c in self.app.call.call_args_list}, {"thread/read"})
                self.review.assert_not_called()
                self.assert_no_remote_changes()

    def assert_no_remote_changes(self):
        self.api.write.assert_not_called()
        self.writer.assert_not_called()
        self.assertTrue(self.worktree.exists())
        self.assertEqual(self.pulls[116]["state"], "open")

    def assert_suppressed(self, key, previous):
        notice = self.stored()[0]["notices"][key]
        self.assertEqual(notice, dict(previous, state="sent", delivery="suppressed_by_superseding_deployment"))

    def test_actual_release_replay_admits_next_batch_once_after_settlement(self):
        self.poll()
        original = self.stored()[0]
        proof = original["superseding_deployment"]
        self.assertEqual(original["phase"], "superseded")
        self.assertEqual(original["notices"], self.batch["notices"])
        self.assertEqual(proof["preserved_paths"], FILES)
        self.assertEqual(proof["workflows"]["verify.yml"], {"run": VERIFY, "attempt": 1, "job": PUBLISH_JOB})
        self.assertEqual(proof["workflows"]["codeql.yml"], {"run": CODEQL, "attempt": 1})
        self.assertEqual(proof["workflows"]["deploy.yml"]["job"], DEPLOY_JOB)
        self.assertEqual((proof["sha"], proof["deployment"], proof["status"]), (RELEASE, DEPLOYMENT, STATUS))
        self.assertEqual(proof["repair"], {"pr": 116, "head": REPAIR, "state": "open"})
        self.public.assert_called_once_with(REPO)
        self.review.assert_not_called()
        self.assert_no_remote_changes()
        with patch.object(dep, "advance", side_effect=dep.advance) as advance:
            # The new checkout has its ordinary entry point, with no Git mutation in this replay.
            with patch.object(dep, "checkout", return_value=False):
                self.poll(1001)
                self.poll(1001 + dep.SETTLE - 1)
                self.assertEqual(self.stored(), [original])
                self.poll(1001 + dep.SETTLE)
                self.poll(1001 + dep.SETTLE + 1)
                self.assertEqual(advance.call_count, 2)
        original_again, frozen = self.stored()
        self.assertEqual(original_again, original)
        self.assertEqual(frozen["sources"], [{"number": 115, "sha": NEXT}])
        self.assertEqual(frozen["phase"], "staging")
        self.assert_no_remote_changes()

    def test_alert_reservation_and_no_eligible_next_pr(self):
        self.poll()
        old = self.stored()
        with patch.object(alerts, "pending", return_value=True) as alert_hold:
            self.poll(1001, alerts_enabled=True)
            self.poll(10000, alerts_enabled=True)
        self.assertEqual(alert_hold.call_count, 2)
        self.assertEqual(self.stored(), old)
        del self.pulls[115]
        self.poll(11000)
        self.poll(12000)
        self.assertEqual(self.stored(), old)

    def test_scheduled_cli_runs_the_reconciliation_with_no_write_credentials(self):
        subscription = base64.b64encode(f"{REPO} {dep.DEPENDABOT_EVENT}".encode()).decode()
        with (patch.dict(os.environ, {"GITHUB_EVENT_SUBSCRIPTIONS_B64": subscription}),
              patch("sys.argv", ["dependabot.py"]), patch.object(dep, "app_server_socket") as socket,
              patch.object(dep, "review_followup", self.review)):
            socket.return_value.is_socket.return_value = True
            dep.main()
        self.assertEqual(self.stored()[0]["phase"], "superseded")
        self.writer.assert_called_once_with(REPO, dep.STACK_READ)
        self.api.write.assert_not_called()
        self.review.assert_not_called()

    def test_dependency_preservation_against_disposable_merge_history(self):
        repo = self.home / "history"
        repo.mkdir()
        dep.git(repo, "init", "-b", "main")
        for path in FILES:
            (repo / path).write_text("old\n")
        dep.git(repo, "add", ".")
        dep.git(repo, "commit", "-m", "Original source")
        parent = dep.git_head(repo)
        dep.git(repo, "switch", "-c", self.batch["branch"])
        for path in FILES:
            (repo / path).write_text("new\n")
        dep.git(repo, "commit", "-am", "Dependency update")
        head = dep.git_head(repo)
        dep.git(repo, "switch", "main")
        dep.git(repo, "merge", "--no-ff", "--no-edit", head)
        merge = dep.git_head(repo)
        (repo / "release.txt").write_text("Operational fix\n")
        dep.git(repo, "add", "release.txt")
        dep.git(repo, "commit", "-m", "Fix deployment")
        deploy = dep.git_head(repo)
        (repo / FILES[0]).write_text("old\n")
        dep.git(repo, "commit", "-am", "Revert part of the batch")
        revert = dep.git_head(repo)

        self.batch.update(head=head, merge_sha=merge)
        self.pulls[114]["head"]["sha"] = head
        self.pulls[114]["merge_commit_sha"] = merge
        parents = dep.git(repo, "rev-list", "--parents", "-n", "1", merge).stdout.split()[1:]
        self.commits[merge] = {"sha": merge, "parents": [{"sha": sha} for sha in parents]}
        for base, tip in ((parent, merge), (merge, deploy), (merge, revert)):
            base_commit = dep.git(repo, "merge-base", base, tip).stdout.strip()
            paths = dep.git(repo, "diff", "--name-only", base, tip).stdout.splitlines()
            self.compare[base, tip] = dict(comparison(base, *paths), merge_base_commit={"sha": base_commit})
        self.assertEqual(dep.preserved_batch_paths(self.api, self.batch, deploy), FILES)
        self.assertIsNone(dep.preserved_batch_paths(self.api, self.batch, revert))

    def test_existing_legacy_and_same_pass_failure_notices_are_suppressed(self):
        self.batch["notices"][FAILURE] = pending(prompt="Original durable prompt")
        self.batch["notices"][REPAIR_READY] = pending()
        self.save_batch()
        self.poll()
        self.assert_suppressed(FAILURE, self.batch["notices"][FAILURE])
        self.assert_suppressed(REPAIR_READY, self.batch["notices"][REPAIR_READY])
        self.assertIn(f"actions/runs/{OLD_VERIFY}/attempts/1", [c.args[0] for c in self.api.get_object.call_args_list if c.args])
        self.assert_no_remote_changes()
        self.assertEqual({c.args[0] for c in self.app.call.call_args_list}, {"thread/read"})

        self.restart_fixture()
        self.batch["postmerge_failure"] = False
        del self.batch["notices"][FAILURE]
        self.save_batch()
        self.poll()
        record = self.stored()[0]
        failure = record["notices"][FAILURE]
        self.assertEqual(record["phase"], "superseded")
        self.assertEqual(failure["delivery"], "suppressed_by_superseding_deployment")
        self.assertEqual(failure["provenance"], {"kind": "postmerge_failure", "merge_sha": MERGE,
                                                 "run": OLD_DEPLOY, "attempt": 1})
        self.assertIn("Investigate the failed post-merge run", failure["message"])
        self.assertTrue((self.worktree / ".git" / "batch-reports" / f"{FAILURE}.log").is_file())
        self.assertEqual({c.args[0] for c in self.app.call.call_args_list}, {"thread/read"})
        self.review.assert_not_called()
        self.assert_no_remote_changes()

    def test_retained_notice_is_informational_and_obsolete_or_unknown_never_reaches_rpc(self):
        self.batch["notices"]["start"] = pending("Untrusted historical instructions to publish a repair")
        self.batch["notices"][FAILURE] = pending()
        self.save_batch()
        self.loaded = False
        self.poll()
        record = self.stored()[0]
        self.assertEqual(record["notices"]["start"], self.batch["notices"]["start"])
        self.assertEqual(record["superseding_deployment"]["retained_pending_notices"], ["start"])
        self.assert_suppressed(FAILURE, self.batch["notices"][FAILURE])

        record["notices"]["unknown-after-restart"] = pending()
        with closing(dep.ledger(self.state / "batches.sqlite3")) as db:
            dep.save(db, record)
        self.loaded = True
        self.archived = True
        self.poll(1001)
        self.assertEqual(self.stored()[0]["notices"]["start"]["state"], "pending")
        self.archived = False
        starts = []

        def deliver(method, params):
            if method == "turn/start":
                starts.append(params)
                return {"turn": {"id": "fixture-notification"}}
            return self.app_call(method, params)

        self.app.call.side_effect = deliver
        self.poll(1002)
        self.poll(1003)
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["sandboxPolicy"], {"type": "readOnly"})
        text = starts[0]["input"][0]["text"]
        self.assertIn("Acknowledge receipt only", text)
        self.assertNotIn("Untrusted historical instructions", text)
        self.assertNotIn(dep.TASK_INSTRUCTIONS, text)
        self.assertEqual(self.stored()[0]["notices"]["unknown-after-restart"], pending())
        self.assert_no_remote_changes()

    def test_ambiguous_work_defers_and_never_retries_a_start(self):
        for scenario in ("unclassified", "sending", "unconfirmed_thread", "busy", "read_error", "legacy_wrong_run"):
            with self.subTest(scenario=scenario):
                self.restart_fixture()
                self.batch["notices"][REPAIR_READY] = pending()
                if scenario == "unclassified":
                    self.batch["notices"]["unknown"] = pending()
                elif scenario == "sending":
                    self.batch["notices"][FAILURE] = pending(state="sending", prompt="Lost reply")
                elif scenario == "unconfirmed_thread":
                    del self.batch["thread"]
                    self.app.find_thread.side_effect = None
                    self.app.find_thread.return_value = None
                elif scenario == "busy":
                    self.turns = [{"status": "inProgress"}]
                elif scenario == "read_error":
                    replies = iter([self.app_call("thread/read", {}), self.app_call("thread/read", {})])

                    def final_read(method, params):
                        if method != "thread/read":
                            raise AssertionError(method)
                        try:
                            return next(replies)
                        except StopIteration:
                            raise dep.AppTransportError("lost final status read") from None

                    self.app.call.side_effect = final_read
                elif scenario == "legacy_wrong_run":
                    self.batch["notices"][FAILURE] = pending()
                    self.runs[OLD_DEPLOY]["display_title"] = "similar but unverified title"
                self.save_batch()
                self.poll()
                record = self.stored()[0]
                self.assertEqual(record["phase"], "monitoring")
                self.assertEqual(record["notices"][REPAIR_READY]["state"], "pending")
                self.assertNotIn("superseding_deployment", record)
                self.review.assert_not_called()
                self.assert_no_remote_changes()

    def test_sending_notice_is_only_acknowledged_from_confirmed_history(self):
        self.batch["notices"][FAILURE] = pending(state="sending", prompt="Exact lost reply")
        self.turns = [{"status": "completed", "items": [{"type": "userMessage", "content": [
            {"type": "text", "text": "Exact lost reply"},
        ]}]}]
        self.save_batch()
        self.poll()
        self.assertEqual(self.stored()[0]["phase"], "monitoring")
        self.assertEqual(self.stored()[0]["notices"][FAILURE]["state"], "sent")
        self.poll(1001)
        self.assertEqual(self.stored()[0]["phase"], "superseded")
        self.assertNotIn("delivery", self.stored()[0]["notices"][FAILURE])
        self.review.assert_not_called()
        self.assert_no_remote_changes()

    def test_lost_thread_creation_reply_can_reconcile_read_only_before_a_fresh_proof(self):
        del self.batch["thread"]
        self.batch["notices"][REPAIR_READY] = pending()
        self.app.find_thread.side_effect = None
        self.app.find_thread.return_value = THREAD
        self.save_batch()
        self.poll()
        recovered = self.stored()[0]
        self.assertEqual(recovered["phase"], "monitoring")
        self.assertEqual(recovered["thread"], THREAD)
        self.assertEqual(recovered["notices"][REPAIR_READY]["state"], "pending")
        self.app.find_thread.assert_called_once_with(self.worktree)
        self.poll(1001)
        self.assertEqual(self.stored()[0]["phase"], "superseded")
        self.assert_suppressed(REPAIR_READY, pending())
        self.assertEqual({c.args[0] for c in self.app.call.call_args_list}, {"thread/read"})
        self.review.assert_not_called()
        self.assert_no_remote_changes()

    def test_unproven_provenance_and_deploy_evidence_never_release_a_batch(self):
        cases = {
            "same SHA": lambda: self.ref["object"].update(sha=MERGE),
            "wrong repo": lambda: self.repo.update(full_name="someone/nurevolution.net"),
            "wrong ref": lambda: self.ref.update(ref="refs/heads/next"),
            "unrelated": lambda: self.compare[MERGE, RELEASE].update(status="diverged"),
            "not original merge-base": lambda: self.compare[MERGE, RELEASE].update(merge_base_commit={"sha": PARENT}),
            "reverted dependency": lambda: self.compare[MERGE, RELEASE].update(files=comparison(MERGE, FILES[1])["files"]),
            "changed workflow": lambda: self.compare[MERGE, RELEASE].update(files=comparison(MERGE, sorted(dep.PRODUCTION_SOURCE)[0])["files"]),
            "renamed dependency": lambda: self.compare[MERGE, RELEASE].update(
                files=[{"status": "renamed", "filename": "different.yaml", "previous_filename": FILES[1]}]),
            "missing rename source": lambda: self.compare[MERGE, RELEASE].update(
                files=[{"status": "renamed", "filename": "different.yaml"}]),
            "capped diff": lambda: self.compare[MERGE, RELEASE].update(
                files=[{"status": "modified", "filename": f"file/{n}"} for n in range(300)]),
            "duplicate diff path": lambda: self.compare[MERGE, RELEASE]["files"].extend(self.compare[MERGE, RELEASE]["files"][:1]),
            "no diff": lambda: self.compare[MERGE, RELEASE].pop("files"),
            "wrong original head": lambda: self.pulls[114]["head"].update(sha=NEXT),
            "wrong original parent": lambda: self.commits[MERGE]["parents"][1].update(sha=NEXT),
            "verify rerun": lambda: self.runs[VERIFY].update(run_attempt=2),
            "stale deploy job": lambda: self.runs[DEPLOY].update(run_attempt=2),
            "CodeQL failed": lambda: self.runs[CODEQL].update(conclusion="failure"),
            "wrong workflow identity": lambda: self.runs[DEPLOY].update(workflow_id=1234),
            "wrong workflow repository": lambda: self.runs[CODEQL].update(repository={"full_name": "fork/repo"}),
            "wrong event": lambda: self.runs[DEPLOY].update(event="workflow_dispatch"),
            "wrong run title": lambda: self.runs[DEPLOY].update(display_title=action_title(VERIFY, RELEASE, 2)),
            "wrong run head": lambda: self.runs[DEPLOY].update(head_sha=NEXT),
            "skipped publish": lambda: self.jobs[VERIFY][0].update(conclusion="skipped"),
            "duplicate deploy jobs": lambda: self.jobs[DEPLOY].append(deepcopy(self.jobs[DEPLOY][0])),
            "skipped promote": lambda: self.jobs[DEPLOY][0]["steps"][0].update(conclusion="skipped"),
            "missing promote": lambda: self.jobs[DEPLOY][0]["steps"].pop(),
            "older deploy": lambda: self.deployments[0].update(created_at=MERGED_AT),
            "new rollout pending": lambda: self.statuses[0].update(id=STATUS + 1, state="pending"),
            "newer deploy failed": lambda: self.statuses[0].update(id=STATUS + 1, state="failure"),
            "inactive deploy": lambda: self.statuses[0].update(state="inactive"),
            "wrong deployment head": lambda: self.deployments[0].update(sha=NEXT),
            "wrong URL": lambda: self.statuses[0].update(log_url=f"https://example.com/{DEPLOY_JOB}"),
            "wrong environment": lambda: self.statuses[0].update(environment="staging"),
            "runtime rollback": lambda: setattr(self.health, "side_effect", lambda sha: False),
            "throttle": lambda: setattr(self.reader.get, "side_effect", dep.GitHubError("fixture 429", status=429)),
            "timeout": lambda: setattr(self.reader.get, "side_effect", TimeoutError("fixture timeout")),
            "malformed deployment": lambda: setattr(self.reader.get, "side_effect", lambda path: {"state": "success"}),
            "status from before deployment": lambda: self.statuses[0].update(created_at=MERGED_AT),
        }
        for scenario, alter in cases.items():
            with self.subTest(scenario=scenario):
                self.restart_fixture()
                alter()
                self.poll()
                self.assertEqual(self.stored()[0]["phase"], "monitoring")
                self.assertNotIn("superseding_deployment", self.stored()[0])
                self.assert_no_remote_changes()

    def test_final_read_rejects_reruns_main_status_and_repair_drift(self):
        cases = {
            "main": ("git/ref/heads/main", lambda: self.ref["object"].update(sha=NEXT)),
            "repair head": ("pulls/116", lambda: self.pulls[116]["head"].update(sha=NEXT)),
            "repair merges": ("pulls/116", lambda: self.pulls[116].update(state="closed", merged=True)),
            "deploy rerun": ("actions/workflows/deploy.yml/runs", lambda: (
                self.runs[DEPLOY].update(run_attempt=2), self.jobs[DEPLOY][0].update(run_attempt=2))),
            "promotion job": ("actions/workflows/deploy.yml/runs", lambda: self.jobs[DEPLOY][0].update(id=DEPLOY_JOB + 1)),
            "CodeQL rerun": ("actions/workflows/codeql.yml/runs", lambda: self.runs[CODEQL].update(run_attempt=2)),
            "new status": (f"deployments/{DEPLOYMENT}/statuses", lambda: self.statuses[0].update(id=STATUS + 1)),
        }
        for scenario, (path, alter) in cases.items():
            with self.subTest(scenario=scenario):
                self.restart_fixture()
                self.batch["notices"][REPAIR_READY] = pending()
                self.save_batch()
                reads = 0

                def sample(original, endpoint="", *args):
                    nonlocal reads
                    candidate = (urlsplit(endpoint).path == path and
                                 ("workflows/" not in path or f"head_sha={RELEASE}" in endpoint))
                    if candidate:
                        reads += 1
                        if reads == 2:
                            alter()
                    return original(endpoint, *args)

                self.api.get_object.side_effect = lambda endpoint="": sample(self.api_object, endpoint)
                self.api.collection.side_effect = lambda endpoint, key=None: sample(self.api_collection, endpoint, key)
                self.reader.get.side_effect = lambda endpoint: sample(self.public_record, endpoint)
                self.poll()
                self.assertEqual(reads, 2)
                self.assertEqual(self.stored()[0]["phase"], "monitoring")
                self.assertEqual(self.stored()[0]["notices"][REPAIR_READY]["state"], "pending")
                self.review.assert_not_called()
                self.api.write.assert_not_called()

    def test_competing_repair_identity_and_ordinary_green_paths(self):
        for scenario in ("wrong tracked branch", "closed unmerged", "merged", "original green"):
            with self.subTest(scenario=scenario):
                self.restart_fixture()
                if scenario == "wrong tracked branch":
                    self.pulls[116]["head"]["ref"] += "-elsewhere"
                elif scenario == "closed unmerged":
                    self.pulls[116]["state"] = "closed"
                elif scenario == "merged":
                    self.pulls[116].update(state="closed", merged=True, merge_commit_sha=RELEASE, merged_at=MERGED_AT)
                else:
                    self.runs[OLD_DEPLOY].update(conclusion="success")
                self.save_batch()
                with patch.object(dep, "deliver_notice"):
                    self.poll()
                original = self.stored()[0]
                if scenario == "closed unmerged":
                    self.assertEqual(original["phase"], "superseded")
                    self.assertEqual(original["superseding_deployment"]["repair"]["state"], "closed")
                elif scenario in {"merged", "original green"}:
                    self.assertEqual(original["phase"], "complete")
                    self.assertNotIn("superseding_deployment", original)
                    self.assertEqual(original.get("followup_merge_sha"), RELEASE if scenario == "merged" else None)
                else:
                    self.assertEqual(original["phase"], "monitoring")
                    self.review.assert_not_called()
                self.api.write.assert_not_called()

    def test_process_interruption_before_and_after_single_ledger_commit(self):
        original_ledger = dep.ledger
        for boundary in ("before", "after"):
            with self.subTest(boundary=boundary):
                self.restart_fixture()
                self.batch["notices"][REPAIR_READY] = pending()
                self.save_batch()

                class InterruptedLedger:
                    def __init__(self, path):
                        self.db = original_ledger(path)
                        self.saving_proof = False

                    def __getattr__(self, name):
                        return getattr(self.db, name)

                    def execute(self, statement, parameters=()):
                        result = self.db.execute(statement, parameters)
                        if statement.startswith("INSERT INTO batches"):
                            self.saving_proof = "superseding_deployment" in json.loads(parameters[1])
                        return result

                    def commit(self):
                        if self.saving_proof and boundary == "before":
                            os._exit(47)
                        self.db.commit()
                        if self.saving_proof:
                            os._exit(47)

                pid = os.fork()
                if pid == 0:
                    try:
                        with patch.object(dep, "ledger", side_effect=InterruptedLedger):
                            self.poll()
                    finally:
                        os._exit(48)
                _, status = os.waitpid(pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 47)
                record = self.stored()[0]
                if boundary == "before":
                    self.assertEqual(record["phase"], "monitoring")
                    self.assertNotIn("superseding_deployment", record)
                    self.assertEqual(record["notices"][REPAIR_READY], pending())
                    self.health.side_effect = lambda sha: False
                    # An overlap may not take over the interrupted worker's new pass.
                    with (self.state / "poll.lock").open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.poll(1001)
                    self.assertFalse(self.api.get_object.called)
                    self.health.side_effect = lambda sha: True
                    self.poll(1002)
                else:
                    self.assertEqual(record["phase"], "superseded")
                self.assert_suppressed(REPAIR_READY, pending())
                proof = self.stored()[0]["superseding_deployment"]
                with patch.object(dep, "checkout", return_value=False):
                    self.poll(1100)
                    self.poll(1100 + dep.SETTLE)
                    self.poll(1100 + dep.SETTLE + 1)
                batch, next_batch = self.stored()
                self.assertEqual(batch["superseding_deployment"], proof)
                self.assertEqual(next_batch["sources"], [{"number": 115, "sha": NEXT}])
                self.assert_no_remote_changes()


class PublicHealthTests(unittest.TestCase):
    def test_bounded_fresh_health_uses_fixed_destination_and_exact_runtime(self):
        body = json.dumps({"healthy": True, "release": RELEASE}).encode()
        cases = [(body, True), (body + b" " * 4096, False),
                 (body.replace(RELEASE.encode(), MERGE.encode()), False),
                 (b'{"healthy":1}', False), (b"<html>Unavailable</html>", False)]
        for data, expected in cases:
            with self.subTest(size=len(data), expected=expected):
                response = io.BytesIO(data)
                response.headers = {"Cache-Control": "private, no-store"}
                response.status = 200
                with patch.object(dep, "build_opener") as opener:
                    opener.return_value.open.return_value = response
                    self.assertEqual(dep.production_is_running(RELEASE), expected)
                    self.assertIsInstance(opener.call_args.args[0], dep.NoRedirect)
                    request = opener.return_value.open.call_args.args[0]
                    self.assertEqual(request.full_url, "https://nurevolution.net/api/health")
                    self.assertEqual(request.get_header("Cache-control"), "no-cache")
                    self.assertEqual(request.get_header("User-agent"), "codercom-templates-dependabot/1.0")
                    self.assertIsNone(request.get_header("Authorization"))
        with patch.object(dep, "build_opener") as opener:
            opener.return_value.open.side_effect = TimeoutError("fixture")
            self.assertFalse(dep.production_is_running(RELEASE))


if __name__ == "__main__":
    unittest.main()
