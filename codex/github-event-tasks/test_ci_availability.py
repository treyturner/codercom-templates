import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import dependabot as dep


HEAD = "a" * 40
OTHER = "b" * 40
THREAD = "01a2a153-4531-77d1-a61e-a3be6d15e179"


class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.batch = {
            "id": "fixture", "phase": "checks", "head": HEAD, "base": OTHER,
            "branch": "dependabot/uv/wcmatch-13.0", "pr": 309, "since": 100, "notices": {},
        }
        self.api = Mock(repo=dep.LDP)
        self.enterContext(patch.object(dep, "scoped_client", return_value=self.api))
        self.enabled = None
        self.states = {"ci.yml": "active", "codeql.yml": "active"}
        self.runs = {workflow: [] for workflow in self.states}
        self.extra = []
        self.api.get_object.side_effect = self.metadata
        self.api.collection.side_effect = self.collection
        self.api.write.return_value = {"merged": True}

    def metadata(self, path):
        if path == "actions/permissions":
            if self.enabled is None:
                raise dep.GitHubError("GitHub API HTTP 403", status=403)
            return {"enabled": self.enabled}
        if path.startswith("actions/workflows/"):
            state = self.states[path.split("/")[-1]]
            if state is None:
                raise dep.GitHubError("GitHub API HTTP 404", status=404)
            return {"state": state}
        self.fail(f"unexpected metadata request: {path}")

    def collection(self, path, key):
        if path.startswith("actions/workflows/"):
            return iter(self.runs[path.split("/")[2]])
        if key == "check_runs":
            return iter(self.extra)
        return iter([])

    def workflow_run(self, conclusion="success", *, sha=HEAD, attempt=1):
        return {"id": 1, "run_attempt": attempt, "status": "completed", "conclusion": conclusion,
                "event": "pull_request", "head_sha": sha, "head_branch": self.batch["branch"],
                "head_repository": {"full_name": self.api.repo}}

    def check(self, now=101):
        return dep.check_runs(self.api, self.batch, self.root, ("ci.yml", "codeql.yml"),
                              event="pull_request", branch=self.batch["branch"], sha=HEAD, now=now)

    def test_unknown_repository_setting_and_missing_runs_hold_once_across_restart(self):
        with patch.object(dep, "log") as log, patch.object(dep, "capture_failure") as failure:
            self.assertFalse(dep.all_green(self.check()))
            self.assertEqual(self.batch["notices"], {})
            self.batch = json.loads(json.dumps(self.batch))
            self.assertFalse(dep.all_green(self.check(10000)))
            log.assert_called_once()
            self.assertEqual(log.call_args.args[0], "dependabot_ci_paused")
            self.assertIn("No exact-head run for ci.yml", self.batch["ci_pauses"]["workflows"]["reasons"][0])
            self.runs = dict.fromkeys(self.runs, [self.workflow_run(sha=OTHER)])
            self.assertFalse(dep.all_green(self.check()))
            log.assert_called_once()
            self.runs = dict.fromkeys(self.runs, [self.workflow_run()])
            self.assertTrue(dep.all_green(self.check()))
            self.assertFalse(self.batch["ci_pauses"])
            self.assertEqual(log.call_args.args[0], "dependabot_ci_resumed")
            failure.assert_not_called()

    def test_disabled_repository_or_workflow_cannot_pass_with_old_green_runs(self):
        self.runs = dict.fromkeys(self.runs, [self.workflow_run()])
        self.enabled = False
        self.assertFalse(dep.all_green(self.check()))
        self.api.collection.assert_not_called()
        self.enabled = True
        self.states["ci.yml"] = "disabled_manually"
        self.assertFalse(dep.all_green(self.check()))
        self.assertIn("disabled_manually", self.batch["ci_pauses"]["workflows"]["reasons"][0])
        self.states["ci.yml"] = None
        self.assertFalse(dep.all_green(self.check()))
        self.assertIn("HTTP 404", self.batch["ci_pauses"]["workflows"]["reasons"][0])
        self.states["ci.yml"] = "active"
        self.assertTrue(dep.all_green(self.check()))

    def test_cancelled_run_is_operational_hold_and_actual_failure_invokes_repair(self):
        self.runs["ci.yml"] = [self.workflow_run("cancelled")]
        self.runs["codeql.yml"] = [self.workflow_run("failure")]
        with patch.object(dep, "capture_failure") as failure, patch.object(dep, "log") as log:
            self.assertFalse(dep.all_green(self.check()))
            self.assertFalse(dep.all_green(self.check()))
            failure.assert_not_called()
            log.assert_called_once()
            self.runs["ci.yml"] = [self.workflow_run("success", attempt=2)]
            self.assertFalse(dep.all_green(self.check()))
            failure.assert_called_once_with(self.api, self.batch, self.root, self.runs["codeql.yml"][0])
            self.assertFalse(self.batch["ci_pauses"])

    def test_cancelled_additional_check_blocks_merge_without_repair(self):
        self.runs = dict.fromkeys(self.runs, [self.workflow_run()])
        self.extra = [{"status": "completed", "conclusion": "cancelled"}]
        with (patch.object(dep, "git_head", return_value=HEAD),
              patch.object(dep, "git", return_value=Mock(stdout="")),
              patch.object(dep, "source_is_current", return_value=True)):
            dep.merge_checked_pr(self.api, self.batch, {"mergeable": True}, self.root, 101, False)
            self.api.write.assert_not_called()
            self.assertEqual(self.batch["notices"], {})
            self.assertIn("additional-checks", self.batch["ci_pauses"])
            self.extra = [{"name": name, "status": "completed", "conclusion": "success",
                           "app": {"slug": "github-actions"}} for name in dep.LDP_REQUIRED_CHECKS]
            # A successful workflow without both named checks is still a hold.
            missing = self.extra.pop()
            dep.merge_checked_pr(self.api, self.batch, {"mergeable": True}, self.root, 102, False)
            self.api.write.assert_not_called()
            self.extra.append(missing)
            dep.merge_checked_pr(self.api, self.batch, {"mergeable": True}, self.root, 102, False)
            self.api.write.assert_called_once_with("PUT", "pulls/309/merge", {"sha": HEAD, "merge_method": "merge"})

    def test_service_keeps_existing_task_and_does_not_send_turn_while_paused(self):
        state = self.root / "state"
        state.mkdir()
        self.batch["thread"] = THREAD
        self.batch["notices"] = {"start": {"state": "sent", "message": "start"},
                                 "missing-pull_request-old-ci.yml": {"state": "pending", "message": "missing"}}
        with closing(dep.ledger(state / "batches.sqlite3")) as db:
            dep.save(db, self.batch)
        app = Mock()
        app.call.return_value = {"thread": {"turns": []}}

        def advance(db, api, batch, worktree, now, *, task_busy, app):
            dep.check_runs(api, batch, worktree, ("ci.yml", "codeql.yml"), event="pull_request",
                           branch=batch["branch"], sha=batch["head"], now=now)

        with (patch("poll.unix_connect"), patch("poll.AppServer", return_value=app),
              patch.object(dep, "advance", side_effect=advance),
              patch.object(dep, "deliver_notice") as deliver):
            dep.service_repo(self.api, None, state, 101)
            deliver.assert_not_called()
            with closing(dep.ledger(state / "batches.sqlite3")) as db:
                saved = json.loads(db.execute("select record from batches").fetchone()[0])
            self.assertEqual(saved["thread"], THREAD)
            self.assertEqual(saved["phase"], "checks")
            self.assertEqual(saved["notices"]["missing-pull_request-old-ci.yml"]["delivery"], "superseded_ci_availability")
            self.runs = dict.fromkeys(self.runs, [self.workflow_run()])
            dep.service_repo(self.api, None, state, 102)
            self.assertEqual(deliver.call_args.args[3]["thread"], THREAD)
