import base64
import io
import os
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import alert_repair
import dependabot
import poll


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(poll, "HOME", self.home))
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home / ".codex")))
        self.log = self.enterContext(patch.object(poll, "log"))
        self.enterContext(patch.object(dependabot, "log", self.log))

    def test_slow_first_repository_rotates_after_pass_deadline(self):
        now = Mock(return_value=100)
        seen = []

        def handle(api, socket):
            seen.append(api.repo)
            if api.repo == "owner/a":
                now.return_value += 5
                poll.operation_timeout(20)

        repos = {repo: {poll.MERGE_EVENT} for repo in ("owner/a", "owner/b", "owner/c")}
        with (patch.object(poll, "PASS_SECONDS", 5), patch.object(poll.time, "monotonic", now),
              patch.dict(poll.HANDLERS, {poll.MERGE_EVENT: handle})):
            poll.poll_subscriptions(repos, None, "fixture")
            poll.poll_subscriptions(repos, None, "fixture")
        self.assertEqual(seen, ["owner/a", "owner/b", "owner/c", "owner/a"])
        self.log.assert_any_call("poll_deadline_reached", poller="github_events")

    def test_429_persists_across_workers_and_installation_token_rotation(self):
        response = io.BytesIO(b"{}")
        response.status = 200
        response.headers = {}
        limited = HTTPError("", 429, "", {"Retry-After": "120"}, io.BytesIO())
        with (patch.object(poll, "build_opener") as opener, patch.object(poll.time, "time", return_value=1000)):
            fetch = opener.return_value.open
            fetch.side_effect = [limited, response]
            with poll.scheduled_pass("dependabot"):
                poll.register_credential("old-fixture", "installation:1:2")
                with self.assertRaises(poll.GitHubError) as raised:
                    poll.GitHub("owner/a", "old-fixture").get()
                self.assertEqual(raised.exception.retry_at, 1120)
            with poll.scheduled_pass("github_events"):
                poll.register_credential("rotated-fixture", "installation:1:2")
                with self.assertRaisesRegex(poll.GitHubError, "cooling down"):
                    poll.GitHub("owner/b", "rotated-fixture").get()
                self.assertEqual(poll.GitHub("owner/b", "separate-fixture").get(), {})
            self.assertEqual(fetch.call_count, 2)

    def test_scheduled_entry_points_explain_missing_socket_and_skip_credentials(self):
        config = f"treyturner/nurevolution.net {poll.MERGE_EVENT} {poll.DEPENDABOT_EVENT}"
        with (patch.dict(os.environ, GITHUB_EVENT_SUBSCRIPTIONS_B64=base64.b64encode(config.encode()).decode()),
              patch("sys.argv", ["worker.py"]), patch.object(poll, "github_token") as workspace_token,
              patch.object(dependabot, "app_token") as app_token):
            poll.main()
            dependabot.main()
        for name in ("github_events", "dependabot"):
            self.log.assert_any_call("app_server_unavailable", poller=name, socket=str(poll.app_server_socket()))
        workspace_token.assert_not_called()
        app_token.assert_not_called()
        self.assertFalse(poll.pause_file().parent.exists())

    def test_unknown_start_is_reported_after_restart_without_retry(self):
        source = poll.PHAZERVILLE_SOURCE
        path = poll.pause_file().parent.parent / "phazerville-conflicts/requests.sqlite3"
        path.parent.mkdir(parents=True)
        worktree = self.home / "worktree"
        start = Mock()
        start.call.side_effect = ConnectionResetError
        with closing(poll.connect_store(path)) as db:
            poll.enqueue(db, source, {"fork_sha": "a" * 40, "upstream_sha": "b" * 40, "run_id": 42})
            db.commit()
            request = db.execute("SELECT * FROM requests").fetchone()
            with self.assertRaises(ConnectionResetError):
                poll.drive_task(db, request, start, worktree, "title", "repair it")
        with patch("sys.argv", ["worker.py", "--status", "--repo", source.repo]):
            poll.main()
        pending = next(call.kwargs for call in self.log.call_args_list if call.args[0] == "github_event_pending")
        self.assertEqual(pending["phase"], "creating_thread")
        self.assertGreaterEqual(pending["age_seconds"], 0)
        self.assertIn("socket unavailable", pending["reason"])
        app = Mock()
        app.find_thread.return_value = None
        with closing(poll.connect_store(path)) as db:
            request = db.execute("SELECT * FROM requests").fetchone()
            poll.drive_task(db, request, app, worktree, "title", "repair it")
            self.assertEqual(db.execute("SELECT phase FROM requests").fetchone()[0], "creating_thread")
        app.call.assert_not_called()

    def test_resolver_is_bounded_and_discards_subprocess_output(self):
        with patch.object(alert_repair, "operation_timeout", return_value=0.05):
            with self.assertRaisesRegex(alert_repair.ResolverUnavailable, "timed out"):
                alert_repair.run_resolver([sys.executable, "-c", "import time; time.sleep(5)"], self.home, {})
