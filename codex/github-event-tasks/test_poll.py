import io
import json
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import dependabot
import poll


class PauseTests(unittest.TestCase):
    def test_workspace_override_stops_scheduled_handlers_until_resumed(self):
        workspace_home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(poll, "HOME", workspace_home))
        self.enterContext(patch("os.umask"))
        read_subscriptions = self.enterContext(patch.object(poll, "parse_subscriptions"))
        read_dependabot_subscriptions = self.enterContext(patch.object(dependabot, "parse_subscriptions"))
        log = self.enterContext(patch.object(poll, "log"))

        with patch("sys.argv", ["github-event-tasks", "--pause"]):
            poll.main()
        log.assert_called_once_with("github_event_poll_override", paused=True)
        log.reset_mock()

        with patch("sys.argv", ["github-event-tasks", "--status"]):
            poll.main()
        log.assert_any_call("github_event_poll_override", paused=True)

        for entry, options, name in (
            (poll.main, [], "github_events"),
            (poll.main, ["--keep-workflows-alive"], "keep_workflows_alive"),
            (dependabot.main, [], "dependabot"),
        ):
            with self.subTest(poller=name), patch("sys.argv", ["poller", *options]):
                log.reset_mock()
                entry()
                log.assert_called_once_with("github_event_poll_disabled_override", poller=name)
        read_subscriptions.assert_not_called()
        read_dependabot_subscriptions.assert_not_called()

        log.reset_mock()
        with patch("sys.argv", ["github-event-tasks", "--resume"]):
            poll.main()
        log.assert_called_once_with("github_event_poll_override", paused=False)
        self.assertFalse(poll.polling_paused("github_events"))


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.store = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(self.store) / "requests.sqlite3"
        self.source = poll.PHAZERVILLE_SOURCE
        self.data = {"fork_sha": "a" * 40, "upstream_sha": "b" * 40, "run_id": 100}
        self.run_info = {
            "id": 100, "run_attempt": 1, "status": "completed", "conclusion": "failure",
            "head_branch": "main", "path": self.source.workflow, "event": "schedule", "head_sha": "a" * 40,
            "repository": {"full_name": self.source.repo}, "head_repository": {"full_name": self.source.repo},
        }

    def archive(self, data, filename="phazerville-merge-conflict.json"):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(filename, json.dumps(data))
        return buffer.getvalue()

    def discover(self, github, source=None):
        with closing(poll.connect_store(self.db_path)) as db:
            poll.discover(db, source or self.source, github)
            return db.execute("SELECT * FROM requests").fetchall()

    def artifact(self, artifact_id=1, run_id=100, name="phazerville-merge-conflict-1"):
        return {"id": artifact_id, "workflow_run": {"id": run_id}, "name": name}

    def test_reopened_ledger_deduplicates_artifacts_and_runs(self):
        github = Mock()
        github.artifacts.return_value = [self.artifact()]
        github.get.side_effect = [self.run_info, self.archive(self.data)]
        original, = self.discover(github)

        github.artifacts.return_value.append(self.artifact(2, 200))
        github.get.side_effect = [dict(self.run_info, id=200), self.archive(dict(self.data, run_id=200))]
        repeated, = self.discover(github)
        self.assertEqual(original["key"], repeated["key"])
        self.assertEqual(repeated["run_id"], 100)

    def test_rejects_other_ref_before_download(self):
        github = Mock()
        github.artifacts.return_value = [self.artifact()]
        github.get.return_value = dict(self.run_info, head_branch="other")
        self.assertEqual(self.discover(github), [])
        github.get.assert_called_once_with("actions/runs/100/attempts/1")

    def test_generic_fork_uses_parent_and_its_own_workflow(self):
        github = Mock(repo="test-owner/otherfork")
        repo_info = {
            "fork": True, "full_name": "test-owner/OtherFork", "default_branch": "trunk",
            "parent": {"full_name": "other-owner/Parent"}, "source": {"full_name": "original-owner/Source"},
        }
        repo = {"full_name": repo_info["full_name"]}
        run_info = dict(self.run_info, path=poll.MERGE_WORKFLOW, head_branch="trunk", repository=repo, head_repository=repo)
        github.artifacts.return_value = [self.artifact(), self.artifact(2, name=f"codex-event-{poll.MERGE_EVENT}-1")]
        github.get.side_effect = [repo_info, run_info, self.archive(self.data, "codex-event.json")]
        source = poll.merge_source(github)
        self.assertEqual(source.upstream, "other-owner/Parent")
        request, = self.discover(github, source)
        self.assertTrue(request["key"].startswith("test-owner/OtherFork:"))
        self.assertEqual(github.get.call_count, 3)

    def test_rejects_duplicate_or_unexpected_payload_fields(self):
        with self.assertRaises(poll.InvalidRequest):
            poll.read_request(b'{"run_id":100,"run_id":101}')
        with self.assertRaises(poll.InvalidRequest):
            poll.read_request(json.dumps(dict(self.data, prompt="untrusted text")))

    def test_unseen_thread_does_not_retry_create(self):
        app = Mock()
        app.find_thread.return_value = None
        with closing(poll.connect_store(self.db_path)) as db:
            poll.enqueue(db, self.source, self.data)
            request = db.execute("SELECT * FROM requests").fetchone()
            poll.transition(db, request, "creating_thread")
        with closing(poll.connect_store(self.db_path)) as db, patch.object(poll, "prepare_worktree") as prepare:
            pending = db.execute("SELECT * FROM requests").fetchone()
            poll.process(db, self.source, Path(self.store), pending, app, replay=True)
            self.assertEqual(db.execute("SELECT phase FROM requests").fetchone()[0], "creating_thread")
        app.call.assert_not_called()
        prepare.assert_not_called()

    def test_merge_replay_retries_rejected_start_but_not_rejected_rename(self):
        app = Mock()
        app.call.side_effect = [
            poll.RpcError("overload", code=-32001),
            {"thread": {"id": "01a268b6-29c7-7ff0-8991-c20be7d87675"}},
            {"turn": {"id": "turn-1"}},
            poll.RpcError("overload", code=-32001),
            {"thread": {"turns": [{"id": "turn-1", "status": "completed"}]}},
        ]
        with (patch.object(poll, "unix_connect"), patch.object(poll, "AppServer", return_value=app),
              patch.object(poll, "prepare_worktree", return_value=True) as prepare,
              patch.object(poll.time, "time", return_value=10000) as clock):
            with closing(poll.connect_store(self.db_path)) as db:
                poll.enqueue(db, self.source, self.data)
                poll.poll(db, self.source, Path(self.store), None, replay=True)
            with closing(poll.connect_store(self.db_path)) as db:
                poll.poll(db, self.source, Path(self.store), None, replay=True)
                self.assertEqual(prepare.call_count, 1)
                clock.return_value += 900
                poll.poll(db, self.source, Path(self.store), None, replay=True)
                self.assertEqual(db.execute("SELECT phase FROM requests").fetchone()[0], "running")
                poll.poll(db, self.source, Path(self.store), None, replay=True)
                self.assertEqual(db.execute("SELECT phase FROM requests").fetchone()[0], "completed")
        self.assertEqual([call.args[0] for call in app.call.call_args_list],
                         ["thread/start", "thread/start", "turn/start", "thread/name/set", "thread/read"])

    def test_reconciles_only_the_expected_turn(self):
        app = Mock()
        thread_id = "01a268b6-29c7-7ff0-8991-c20be7d87675"
        item = {"type": "userMessage", "content": [{"type": "text", "text": "Other message"}]}
        turn = {"id": "turn-1", "status": "completed", "items": [item]}
        app.call.return_value = {"thread": {"turns": [turn]}}
        with closing(poll.connect_store(self.db_path)) as db:
            poll.enqueue(db, self.source, self.data)
            request = db.execute("SELECT * FROM requests").fetchone()
            poll.transition(db, request, "starting_turn", thread_id)
            pending = db.execute("SELECT * FROM requests").fetchone()
            poll.process(db, self.source, Path(self.store), pending, app, replay=True)
            self.assertEqual(db.execute("SELECT phase FROM requests").fetchone()[0], "starting_turn")

            item["content"][0]["text"] = f"{poll.PHAZERVILLE_RESOLUTION} {poll.LOCAL_ONLY}"
            poll.process(db, self.source, Path(self.store), pending, app, replay=False)
            self.assertEqual(db.execute("SELECT phase, turn_id FROM requests").fetchone()[:], ("completed", "turn-1"))
        self.assertEqual([call.args[0] for call in app.call.call_args_list], ["thread/read", "thread/read"])

    def test_starts_full_access_turns_and_keeps_replay_local(self):
        for replay in (False, True):
            with self.subTest(replay=replay), closing(poll.connect_store(":memory:")) as db:
                app = Mock()
                app.call.side_effect = [
                    {"thread": {"id": "01a268b6-29c7-7ff0-8991-c20be7d87675"}},
                    {"turn": {"id": "turn-1"}},
                    {},
                ]
                poll.enqueue(db, self.source, self.data)
                request = db.execute("SELECT * FROM requests").fetchone()
                with patch.object(poll, "prepare_worktree", return_value=True):
                    poll.process(db, self.source, Path(self.store), request, app, replay=replay)
                start, turn, _ = [call.args[1] for call in app.call.call_args_list]
                self.assertEqual(start["sandbox"], "danger-full-access")
                self.assertFalse(start["ephemeral"])
                self.assertEqual(turn["sandboxPolicy"], {"type": "dangerFullAccess"})
                prompt = turn["input"][0]["text"]
                self.assertIn("LTO and no-LTO", prompt)
                self.assertEqual("Keep the changes local and uncommitted" in prompt, replay)
                self.assertEqual("@codex review" in prompt, not replay)
                self.assertEqual("using a merge commit" in prompt, not replay)


class SubscriptionTests(unittest.TestCase):
    def test_multiple_repos_unknown_events_and_duplicate_lines(self):
        subscriptions = poll.parse_subscriptions("""
            treyturner/O_C-Phazerville ResolveUpstreamMergeConflict
            treyturner/SomeOtherRepo ResolveUpstreamMergeConflict SomeOtherEventWeDontYetHandle
            treyturner/someotherrepo ResolveUpstreamMergeConflict # duplicate
            https://github.com/unconfigured/repo ResolveUpstreamMergeConflict
            unconfigured/.. ResolveUpstreamMergeConflict
        """)
        socket = Path("/tmp/test-codex.sock")
        merge_handler = Mock(side_effect=[poll.GitHubError("GitHub API HTTP 403"), None])
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (patch.dict(poll.HANDLERS, {poll.MERGE_EVENT: merge_handler}), patch.object(poll, "log") as log,
              patch.object(poll, "HOME", home)):
            poll.poll_subscriptions(subscriptions, socket, "fixture-token")
        self.assertEqual([call.args[0].repo for call in merge_handler.call_args_list],
                         ["treyturner/o_c-phazerville", "treyturner/someotherrepo"])
        log.assert_any_call("unsupported_event", repo="treyturner/someotherrepo", event_type="SomeOtherEventWeDontYetHandle")


if __name__ == "__main__":
    unittest.main()
