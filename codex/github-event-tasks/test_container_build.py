import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import poll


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
        self.enterContext(patch.object(poll, "AppServer", return_value=self.app))
        self.enterContext(patch.object(poll, "unix_connect"))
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
