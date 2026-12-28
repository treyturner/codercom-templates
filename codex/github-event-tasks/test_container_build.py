import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import poll
from poll import AppServer as RealAppServer


REPO = "treyturner/docker-xerabora"
HEAD = "8b2640a39a5a70411926a8c6273c52f2e4f801bb"
THREAD = "01a268b6-29c7-7ff0-8991-c20be7d87675"


class ContainerBuildTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(poll, "HOME", self.home))
        self.source = poll.ContainerBuild(REPO, "main")
        self.repo = {"full_name": "treyturner/docker-xeRAbora", "default_branch": "main", "archived": False}
        self.pr = {"number": 10, "state": "open", "draft": False,
                   "head": {"ref": "automation/xerabora-v3.0.0", "sha": HEAD, "repo": self.repo},
                   "base": {"ref": "main", "repo": self.repo}}
        self.change = {"filename": "Dockerfile", "status": "modified", "additions": 1, "deletions": 1,
                       "patch": "@@ -1,4 +1,4 @@\n-ARG UPSTREAM_REF=v2.8.0\n+ARG UPSTREAM_REF=v3.0.0"}
        self.run_info = {"id": 51964500392, "run_attempt": 1, "head_branch": self.pr["head"]["ref"],
                         "head_repository": self.repo, "head_sha": HEAD, "event": "pull_request",
                         "path": ".github/workflows/pull-request.yml", "status": "completed", "conclusion": "failure",
                         "pull_requests": [{"number": 10, "base": {"ref": "main"}, "head": {"sha": HEAD}}]}
        self.runs = [self.run_info]
        self.job = {"id": 160665029678, "head_sha": HEAD, "name": "Build and test", "run_id": 51964500392,
                    "run_attempt": 1, "status": "completed", "conclusion": "failure",
                    "steps": [{"name": "Run ./.github/actions/build-test", "conclusion": "failure"}]}
        self.api = Mock(repo=REPO, token="test", collection=Mock(side_effect=self.collection))
        self.api.get_object.side_effect = lambda path="": self.pr if path else self.repo
        self.app = Mock()
        self.server = self.enterContext(patch.object(poll, "AppServer", return_value=self.app))
        self.connect = self.enterContext(patch.object(poll, "unix_connect"))
        self.enterContext(patch.object(poll, "checkout_commit"))
        self.enterContext(patch.object(poll, "git", return_value=Mock(stdout="")))

    def collection(self, path, key=None):
        if path.startswith("pulls?"):
            return [self.pr]
        if path == "pulls/10/files":
            return [self.change]
        if path.startswith("actions/workflows/pull-request.yml/runs?"):
            return self.runs
        if path == f"actions/runs/51964500392/attempts/{self.run_info['run_attempt']}/jobs":
            return [self.job]
        self.fail(path)

    def candidates(self):
        return list(poll.container_candidates(self.api, self.source))

    def phases(self):
        state = self.home / ".local/state/github-event-tasks" / REPO / poll.CONTAINER_EVENT
        with closing(sqlite3.connect(state / "requests.sqlite3")) as db:
            return dict(db.execute("SELECT number, phase FROM requests"))

    def test_moving_pin_is_not_an_in_place_upgrade(self):
        for gap in (" FROM alpine AS runtime\n", "@@ -50,2 +49,3 @@\n", "+ARG OTHER=x\n"):
            with self.subTest(gap=gap):
                self.change["patch"] = f"@@ -1,3 +1,3 @@\n-ARG UPSTREAM_REF=v2.8.0\n{gap}+ARG UPSTREAM_REF=v3.0.0"
                self.assertEqual(self.candidates(), [])

    def test_same_repo_current_pin_only(self):
        self.assertEqual(self.candidates()[0]["tag"], "v3.0.0")
        for obj, changes in (
            (self.pr, {"draft": True}), (self.pr, {"state": "closed"}),
            (self.pr["head"], {"repo": {"full_name": "fork/docker-xerabora"}}),
            (self.pr["base"], {"ref": "dev"}), (self.pr["head"], {"ref": "feature/v3.0.0"}),
            (self.change, {"filename": "README.md"}), (self.change, {"additions": 2}),
            (self.change, {"patch": "-ARG UPSTREAM_REF=v4.0.0\n+ARG UPSTREAM_REF=v3.0.0"}),
            (self.change, {"patch": "-ARG UPSTREAM_REF=v2.8.0\n+ARG UPSTREAM_REF=v3.0.1"}),
        ):
            with self.subTest(changes=changes), patch.dict(obj, changes):
                self.assertEqual(self.candidates(), [])

    def test_only_failure_of_configured_step_in_current_attempt(self):
        for obj, changes in (
            (self.run_info, {"head_sha": "b" * 40}), (self.run_info, {"event": "push"}),
            (self.run_info, {"path": ".github/workflows/update-check.yml"}),
            (self.run_info, {"pull_requests": []}), (self.run_info, {"conclusion": "cancelled"}),
            (self.run_info, {"head_repository": {"full_name": "fork/project"}}),
            (self.job, {"name": "Deploy"}), (self.job, {"run_attempt": 2}),
            (self.job["steps"][0], {"name": "Run actions/checkout@abc"}),
            (self.job["steps"][0], {"conclusion": "skipped"}),
        ):
            with self.subTest(changes=changes), patch.dict(obj, changes):
                self.assertEqual(self.candidates(), [])
        for newer in (dict(self.run_info, run_attempt=2, conclusion="success"),
                      dict(self.run_info, id=51964500393, status="in_progress", conclusion=None)):
            self.runs = [newer, self.run_info]
            self.assertEqual(self.candidates(), [])

    def test_configurable_wrapper_and_step(self):
        config = self.home / ".config/github-event-tasks/container-builds.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({REPO: {"branch_prefix": "updates/", "version_arg": "VERSION",
                                             "step": "Build image"}}))
        self.source = poll.container_source(REPO, "main")
        self.pr["head"]["ref"] = self.run_info["head_branch"] = "updates/v3.0.0"
        self.change["patch"] = self.change["patch"].replace("UPSTREAM_REF", "VERSION")
        self.job["steps"][0]["name"] = "Build image"
        self.assertEqual(len(self.candidates()), 1)

    def test_preview_and_restart_after_lost_turn_response(self):
        with patch.object(poll, "GitHub", return_value=self.api), patch.object(poll, "github_token"), \
                patch("sys.argv", ["github-event-tasks", "--preview-container-builds", "--repo", REPO]):
            poll.main()
        self.assertFalse((self.home / ".local/state").exists())
        self.app.call.assert_not_called()
        self.app.call.side_effect = [{"thread": {"id": THREAD}}, TimeoutError()]
        poll.run_container_subscription(self.api, None)
        prompt = self.app.call.call_args.args[1]["input"][0]["text"]
        self.assertIn("actions/runs/51964500392/job/160665029678", prompt)
        self.assertIn(HEAD, prompt)
        self.assertIn("Do not push", prompt)
        turn = {"id": "turn-1", "status": "completed", "items": [
            {"type": "userMessage", "content": [{"text": prompt}]}]}
        self.app.call.side_effect = [{"thread": {"turns": [turn]}}]
        self.run_info["run_attempt"] = self.job["run_attempt"] = 2
        poll.run_container_subscription(self.api, None)
        poll.run_container_subscription(self.api, None)
        self.assertEqual([call.args[0] for call in self.app.call.call_args_list],
                         ["thread/start", "turn/start", "thread/read"])

    def test_changed_head_prevents_dispatch(self):
        self.api.get_object.side_effect = [self.repo, dict(self.pr, head=dict(self.pr["head"], sha="f" * 40))]
        poll.run_container_subscription(self.api, None)
        self.app.call.assert_not_called()

    def test_draft_before_dispatch_can_become_ready_on_the_same_head(self):
        draft = dict(self.pr, draft=True)
        with patch.object(self.api, "get_object", side_effect=[self.repo, self.pr, draft]):
            poll.run_container_subscription(self.api, None)
        with patch.dict(self.pr, draft=True):
            poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "queued"})
        self.app.call.assert_not_called()
        self.app.call.side_effect = [{"thread": {"id": THREAD}}, {"turn": {"id": "t"}}, {}]
        poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "running"})

    def test_disconnect_does_not_strand_next_request(self):
        first, = self.candidates()
        second = dict(first, number=11, key=f"{REPO}:11:{HEAD}")
        self.api.get_object.side_effect = lambda path="": (
            dict(self.pr, number=int(path.split("/")[1])) if path else self.repo)
        self.app.call.side_effect = poll.WebSocketException("disconnected")
        with patch.object(poll, "container_candidates", return_value=[first, second]), \
                patch.object(poll, "release_bump", return_value=True), \
                patch.object(poll, "container_failure", return_value=(51964500392, 1, 160665029678)):
            self.server.side_effect = [self.app, ConnectionRefusedError()]
            poll.run_container_subscription(self.api, None)
            self.assertEqual(self.phases(), {10: "creating_thread", 11: "queued"})
            self.assertEqual(self.connect.call_count, 2)
            self.assertEqual(self.app.call.call_count, 1)
            self.server.side_effect = None
            self.app.find_thread.return_value = THREAD
            self.app.call.side_effect = [
                {"data": [THREAD]}, {"turn": {"id": "first"}}, {},
                {"thread": {"id": "b" * 8 + THREAD[8:]}}, {"turn": {"id": "second"}}, {}]
            poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "running", 11: "running"})
        starts = [call for call in self.app.call.call_args_list if call.args[0] == "thread/start"]
        self.assertEqual(len(starts), 2)
        self.assertNotEqual(starts[0].args[1]["cwd"], starts[1].args[1]["cwd"])

    def rejected_start(self, *, turn=False, code=-32001):
        ws = Mock()
        replies = [{"id": 1, "result": {}}]
        if turn:
            replies.append({"id": 2, "result": {"thread": {"id": THREAD}}})
        replies.append({"id": len(replies) + 1, "error": {"code": code, "message": "sensitive detail"}})
        ws.recv.side_effect = map(json.dumps, replies)
        self.server.return_value = RealAppServer(ws)
        with patch.object(poll, "log") as log:
            poll.run_container_subscription(self.api, None)
        self.assertNotIn("sensitive detail", str(log.call_args_list))
        self.server.return_value = self.app
        return json.loads(ws.send.call_args.args[0])["method"]

    def test_rejected_thread_backs_off_across_restarts_and_rechecks_failure(self):
        with patch.object(poll.time, "time", return_value=10000) as clock:
            self.assertEqual(self.rejected_start(), "thread/start")
            self.assertEqual(self.phases(), {10: "queued"})
            poll.run_container_subscription(self.api, None)
            self.assertEqual(self.connect.call_count, 1)
            clock.return_value += 900
            self.assertEqual(self.rejected_start(), "thread/start")
            clock.return_value += 899
            poll.run_container_subscription(self.api, None)
            self.assertEqual(self.connect.call_count, 2)
            clock.return_value += 901
            with patch.dict(self.run_info, conclusion="success"):
                poll.run_container_subscription(self.api, None)
            self.assertEqual(self.connect.call_count, 2)
            self.run_info["run_attempt"] = self.job["run_attempt"] = 2
            self.app.call.side_effect = [{"thread": {"id": THREAD}}, {"turn": {"id": "t"}}, {}]
            poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "running"})
        self.assertIn("attempt 2", self.app.call.call_args_list[1].args[1]["input"][0]["text"])
        self.app.find_thread.assert_not_called()

    def test_rejected_turn_waits_for_ready_pr_and_reuses_confirmed_thread(self):
        with patch.object(poll.time, "time", return_value=10000) as clock:
            self.assertEqual(self.rejected_start(turn=True), "turn/start")
            self.assertEqual(self.phases(), {10: "thread_ready"})
            poll.run_container_subscription(self.api, None)
            clock.return_value += 900
            with patch.dict(self.pr, draft=True):
                poll.run_container_subscription(self.api, None)
            self.assertEqual(self.connect.call_count, 1)
            self.app.call.side_effect = [{"data": []}, {}, {"turn": {"id": "t"}}, {}]
            poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "running"})
        self.assertEqual([call.args[0] for call in self.app.call.call_args_list],
                         ["thread/loaded/list", "thread/resume", "turn/start", "thread/name/set"])
        self.assertEqual(self.app.call.call_args_list[2].args[1]["threadId"], THREAD)

    def test_unconfirmed_rpc_error_still_requires_reconciliation(self):
        self.rejected_start(code=-32000)
        self.app.find_thread.return_value = None
        poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "creating_thread"})
        self.app.find_thread.assert_called_once()
        self.app.call.assert_not_called()

    def test_partial_discovery_cannot_dispatch_a_queued_request(self):
        with patch.object(self.api, "get_object", side_effect=[self.repo, dict(self.pr, draft=True)]):
            poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "queued"})

        def partial_page():
            yield self.pr
            raise poll.GitHubError("GitHub API HTTP 503", status=503)

        self.api.collection.side_effect = lambda path, key=None: (
            partial_page() if path.startswith("pulls?") else self.collection(path, key))
        poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "queued"})
        self.connect.assert_not_called()

    def test_github_outage_reconciles_native_state_without_authorizing_a_turn(self):
        self.app.call.side_effect = TimeoutError()
        poll.run_container_subscription(self.api, None)
        self.app.find_thread.return_value = THREAD
        unavailable = poll.GitHubError("GitHub API HTTP 503", status=503)
        with patch.object(self.api, "get_object", side_effect=unavailable):
            poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "thread_ready"})
        self.assertEqual(self.app.call.call_count, 1)
        with patch.dict(self.pr, draft=True):
            poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "thread_ready"})
        self.app.call.side_effect = [{"data": [THREAD]}, TimeoutError()]
        poll.run_container_subscription(self.api, None)
        prompt = self.app.call.call_args.args[1]["input"][0]["text"]
        turn = {"id": "t", "status": "inProgress", "items": [
            {"type": "userMessage", "content": [{"text": prompt}]}]}
        self.app.call.side_effect = None
        self.app.call.return_value = {"thread": {"turns": [turn]}}
        with patch.object(self.api, "collection", side_effect=unavailable):
            poll.run_container_subscription(self.api, None)
            self.assertEqual(self.phases(), {10: "running"})
            turn["status"] = "completed"
            poll.run_container_subscription(self.api, None)
        self.assertEqual(self.phases(), {10: "completed"})
        self.assertEqual([call.args[0] for call in self.app.call.call_args_list],
                         ["thread/start", "thread/loaded/list", "turn/start", "thread/read", "thread/read"])
