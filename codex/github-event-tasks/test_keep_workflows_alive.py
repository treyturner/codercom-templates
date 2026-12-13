import base64
import fcntl
import io
import json
import os
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import poll


class WorkflowMaintenanceTests(unittest.TestCase):
    event = poll.KEEP_WORKFLOWS_EVENT
    repo = "owner/firmware"
    api = "https://api.github.com/"
    next_page = '<https://example.invalid/untrusted>; rel="next"'
    first_page = "actions/workflows?per_page=100&page=1"

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(poll, "HOME", self.home))
        token = self.home / ".config/github-event-tasks/github-token"
        token.parent.mkdir(parents=True)
        token.write_text("fixture-token")
        token.chmod(0o600)
        self.calls = []
        self.responses = {}
        self.opener = self.enterContext(patch.object(poll, "build_opener")).return_value
        self.opener.open.side_effect = self.open
        self.log = self.enterContext(patch.object(poll, "log"))
        for name in ("unix_connect", "prepare_worktree", "run_merge_subscription", "git"):
            self.enterContext(patch.object(poll, name, side_effect=AssertionError(name)))

    def queue(self, method, endpoint, body=None, *, status=200, headers=None, repo=None):
        path = f"repos/{repo}/{endpoint}".rstrip("/") if repo else endpoint
        self.responses.setdefault((method, path), []).append((status, body, headers or {}))

    def open(self, request, timeout):
        self.assertTrue(request.full_url.startswith(self.api))
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
        call = (request.get_method(), request.full_url.removeprefix(self.api))
        self.calls.append(call)
        self.assertIn(call, self.responses)
        self.assertTrue(self.responses[call], f"No fixture response remains for {call}")
        status, body, fields = self.responses[call].pop(0)
        headers = Message()
        for key, value in fields.items():
            headers[key] = value
        response = io.BytesIO(b"" if body is None else json.dumps(body).encode())
        if status >= 400:
            raise HTTPError(request.full_url, status, "fixture", headers, response)
        response.status = status
        response.headers = headers
        return response

    def queue_repo(self, repo=None, *, archived=False):
        repo = repo or self.repo
        self.queue("GET", "", {"full_name": repo, "archived": archived}, repo=repo)

    def queue_workflows(self, *workflows, repo=None, page=1, more=False):
        self.queue("GET", f"actions/workflows?per_page=100&page={page}", {"workflows": list(workflows)},
                   headers={"Link": self.next_page} if more else None, repo=repo or self.repo)

    def workflow(self, workflow_id, state=poll.INACTIVE_WORKFLOW):
        return {"id": workflow_id, "state": state}

    def queue_state(self, workflow_id, state):
        self.queue("GET", f"actions/workflows/{workflow_id}", self.workflow(workflow_id, state), repo=self.repo)

    def maintain(self, *, dry_run=False):
        poll.keep_workflows_alive({self.repo: {self.event}}, dry_run=dry_run)

    def events(self):
        return [call.args[0] for call in self.log.call_args_list]

    def test_pages_and_verifies_only_workflows_disabled_for_inactivity(self):
        self.queue_repo()
        self.queue_workflows(self.workflow(1, "disabled_manually"), self.workflow(2, "disabled_fork"),
                             self.workflow(3, "active"), self.workflow(4, "deleted"),
                             self.workflow(5, "other_disabled"), more=True)
        self.queue_workflows(self.workflow(6), self.workflow(7), self.workflow(6), page=2)
        self.queue_state(6, poll.INACTIVE_WORKFLOW)
        self.queue("PUT", "actions/workflows/6/enable", status=204, repo=self.repo)
        self.queue_state(6, "active")
        self.queue_state(7, "disabled_manually")
        self.maintain()
        self.assertEqual(self.calls, [
            ("GET", f"repos/{self.repo}"), ("GET", f"repos/{self.repo}/{self.first_page}"),
            ("GET", f"repos/{self.repo}/actions/workflows?per_page=100&page=2"),
            ("GET", f"repos/{self.repo}/actions/workflows/6"), ("PUT", f"repos/{self.repo}/actions/workflows/6/enable"),
            ("GET", f"repos/{self.repo}/actions/workflows/6"), ("GET", f"repos/{self.repo}/actions/workflows/7"),
        ])
        self.log.assert_called_once_with("workflow_enabled", repo=self.repo, workflow_id=6)

    def test_account_scope_paginates_deduplicates_and_skips_archived_repositories(self):
        subscriptions = poll.parse_subscriptions(f"@me {self.event}\nOWNER/Firmware {self.event}\n"
                                                 f"org/explicit {self.event}")
        self.queue("GET", "user", {"login": "Owner"})
        self.queue("GET", "user/repos?affiliation=owner&per_page=100&page=1", [
            {"full_name": "Owner/Firmware", "owner": {"login": "Owner"}},
            {"full_name": "org/implicit", "owner": {"login": "org"}},
        ], headers={"Link": self.next_page})
        self.queue("GET", "user/repos?affiliation=owner&per_page=100&page=2", [
            {"full_name": "Owner/Archived", "owner": {"login": "Owner"}},
            {"full_name": "Owner/Mismatch", "owner": {"login": "org"}},
        ])
        self.queue_repo("owner/archived", archived=True)
        self.queue_repo()
        self.queue_workflows()
        self.queue_repo("org/explicit")
        self.queue_workflows(repo="org/explicit")
        poll.keep_workflows_alive(subscriptions, dry_run=False)
        self.assertEqual(self.calls.count(("GET", f"repos/{self.repo}")), 1)
        self.assertEqual(self.calls.count(("GET", "repos/org/explicit")), 1)
        self.assertIn(("GET", "repos/owner/archived"), self.calls)
        self.log.assert_called_once_with("workflow_maintenance_skipped_archived", repo="owner/archived")

    def test_account_discovery_failure_allows_explicit_repositories(self):
        self.queue("GET", "user", {"login": "Owner"})
        self.queue("GET", "user/repos?affiliation=owner&per_page=100&page=1", status=503)
        self.queue_repo()
        self.queue_workflows(self.workflow(1))
        self.queue_state(1, poll.INACTIVE_WORKFLOW)
        poll.keep_workflows_alive({"@me": {self.event}, self.repo: {self.event}}, dry_run=True)
        self.assertEqual(self.events(), ["workflow_maintenance_failed", "workflow_would_enable"])
        self.assertEqual(self.log.call_args_list[0].kwargs["operation"], "list_owned_repositories")

    def test_dry_run_cli_reads_current_state_without_writes_or_other_events(self):
        self.queue_repo()
        self.queue_workflows(self.workflow(1))
        self.queue_state(1, poll.INACTIVE_WORKFLOW)
        config = f"{self.repo} {poll.MERGE_EVENT} {self.event}"
        with patch.dict(os.environ, {"GITHUB_EVENT_SUBSCRIPTIONS_B64": base64.b64encode(config.encode()).decode()}):
            with patch("sys.argv", ["poll.py", "--keep-workflows-alive", "--dry-run"]):
                poll.main()
        self.assertTrue(self.calls and all(method == "GET" for method, _ in self.calls))
        self.log.assert_called_once_with("workflow_would_enable", repo=self.repo, workflow_id=1)

    def test_ordinary_poll_ignores_maintenance_and_owner_selector_is_reserved(self):
        subscriptions = poll.parse_subscriptions(f"@me {poll.MERGE_EVENT}\n@me {self.event}\n{self.repo} {self.event}")
        poll.poll_subscriptions(subscriptions, Path("/no-socket"), "fixture-token")
        self.assertEqual(self.calls, [])
        self.opener.open.assert_not_called()
        self.log.assert_called_once_with("invalid_subscription", line=1)

    def test_permission_and_readback_failures_are_eligible_on_the_next_pass(self):
        self.queue_repo()
        self.queue_workflows(self.workflow(1), self.workflow(2), self.workflow(3))
        for workflow_id in (1, 2, 3):
            self.queue_state(workflow_id, poll.INACTIVE_WORKFLOW)
        self.queue("PUT", "actions/workflows/1/enable", {"message": "sensitive details"}, status=403, repo=self.repo)
        self.queue("PUT", "actions/workflows/2/enable", {"unexpected": True}, status=200, repo=self.repo)
        self.queue("PUT", "actions/workflows/3/enable", status=204, repo=self.repo)
        self.queue_state(3, poll.INACTIVE_WORKFLOW)
        self.maintain()
        self.assertEqual(self.events(), ["workflow_maintenance_failed"] * 3)
        self.assertEqual([call.kwargs["operation"] for call in self.log.call_args_list],
                         ["enable_workflow", "enable_workflow", "verify_workflow_state"])
        self.assertNotIn("sensitive details", repr(self.log.call_args_list))
        self.log.reset_mock()
        self.queue_repo()
        self.queue_workflows(self.workflow(1), self.workflow(2), self.workflow(3))
        for workflow_id in (1, 2, 3):
            self.queue_state(workflow_id, poll.INACTIVE_WORKFLOW)
            self.queue("PUT", f"actions/workflows/{workflow_id}/enable", status=204, repo=self.repo)
            self.queue_state(workflow_id, "active")
        self.maintain()
        self.assertEqual(self.events(), ["workflow_enabled"] * 3)

    def test_rate_limit_stops_current_pass_and_persists_the_retry_deadline(self):
        self.queue_repo()
        self.queue_workflows(self.workflow(1), self.workflow(2))
        self.queue_state(1, poll.INACTIVE_WORKFLOW)
        self.queue("PUT", "actions/workflows/1/enable", status=429, headers={"Retry-After": "120"}, repo=self.repo)
        with patch.object(poll.time, "time", return_value=1000):
            self.maintain()
        self.assertEqual(len(self.calls), 4)
        with patch.object(poll.time, "time", return_value=1100):
            self.maintain()
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.events(), ["workflow_maintenance_failed", "workflow_maintenance_deferred"])
        self.queue_repo()
        self.queue_workflows()
        with patch.object(poll.time, "time", return_value=1120):
            self.maintain()
        self.assertEqual(len(self.calls), 6)

    def test_primary_and_secondary_rate_limits_distinguish_permission_errors(self):
        for headers, body, deadline in [
            ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1300"}, {}, 1300),
            ({}, {"message": "You exceeded a secondary rate limit"}, 1060),
            ({}, {"message": "Resource not accessible by personal access token"}, None),
        ]:
            self.queue("GET", "user", body, status=403, headers=headers)
            with patch.object(poll.time, "time", return_value=1000), self.assertRaises(poll.GitHubError) as err:
                poll.GitHub(None, "fixture-token").get("user")
            self.assertEqual(err.exception.retry_at, deadline)

    def test_authentication_failure_stops_before_the_next_repository(self):
        self.queue("GET", "", status=401, repo=self.repo)
        poll.keep_workflows_alive({self.repo: {self.event}, "z/second": {self.event}}, dry_run=False)
        self.assertEqual(self.calls, [("GET", f"repos/{self.repo}")])
        self.assertIn("check the workspace token file", self.log.call_args.kwargs["reason"])

    def test_overlapping_maintenance_pass_does_not_access_github(self):
        state = self.home / ".local/state/github-event-tasks/keep-workflows-alive"
        state.mkdir(parents=True)
        with (state / "poll.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.maintain()
        self.assertEqual(self.calls, [])
        self.log.assert_called_once_with("workflow_maintenance_already_running")
