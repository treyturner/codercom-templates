import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import poll
import watch_owned as watch

OWNER = "owner", 7
PROFILE = {"login": "Owner", "id": 7}
TARGET = "owner/project"


def repository(name=TARGET, number=19, **changes):
    return {"full_name": name, "id": number, "node_id": f"node-{number}", "owner": PROFILE, "fork": False,
            "archived": False, "disabled": False, "mirror_url": None, **changes}


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock(spec=poll.GitHub)
        self.watcher = Mock(spec=poll.GitHub)
        self.repo = repository()
        self.reader.get_object.return_value = self.repo
        self.watcher.get_object.side_effect = self.not_watched
        self.log = self.enterContext(patch.object(watch, "log"))
        self.set_states([(self.repo, "UNSUBSCRIBED")])

    def set_states(self, records):
        self.reader.write.return_value = {"data": {"nodes": [
            {"id": repo["node_id"], "nameWithOwner": repo["full_name"], "viewerSubscription": state}
            for repo, state in records]}}

    def not_watched(self, path):
        if path.endswith("/subscription"):
            raise poll.GitHubError("not found", status=404)
        return self.repo

    def reconcile(self, *, target=TARGET, apply=False, blocked=()):
        watch.reconcile(self.reader, self.watcher, OWNER, set(blocked), target, apply)

    def test_default_preview_reports_only_confirmed_unsubscribed_originals(self):
        repos = [self.repo, repository("owner/fork", 20, fork=True), repository("owner/archive", 21, archived=True),
                 repository("owner/mirror", 22, mirror_url="https://example.test"),
                 repository("owner/disabled", 23, disabled=True), repository("owner/excluded", 24),
                 repository("owner/foreign", 25, owner={"id": 8, "login": "SomeoneElse"})]
        self.reader.collection.return_value = repos
        self.reconcile(target=None, blocked=["owner/excluded"])
        self.log.assert_any_call("watch_owned_candidate", repo=TARGET)
        self.assertEqual(sum(call.args == ("watch_owned_candidate",) for call in self.log.call_args_list), 1)
        self.watcher.request.assert_not_called()
        self.reader.collection.assert_called_once_with("user/repos?affiliation=owner")
        self.assertEqual(self.reader.write.call_args.args[:2], ("POST", "graphql"))

    def test_only_one_explicit_put_and_readback_then_next_run_preserves(self):
        subscribed = {"subscribed": True, "ignored": False}
        self.watcher.get_object.side_effect = [self.repo, poll.GitHubError("missing", status=404), subscribed]
        self.reconcile(apply=True)
        write = self.watcher.request.call_args
        self.assertEqual(write.args, (f"repos/{TARGET}/subscription",))
        self.assertEqual(write.kwargs["method"], "PUT")
        self.assertEqual(write.kwargs["payload"], {"subscribed": True})
        self.log.assert_any_call("watch_owned_subscribed", repo=TARGET)
        self.set_states([(self.repo, "SUBSCRIBED")])
        self.reconcile(apply=True)
        self.watcher.request.assert_called_once()

    def test_any_existing_rest_record_and_preserved_graph_states_never_write(self):
        for state in ("SUBSCRIBED", "IGNORED", "UNSUBSCRIBED"):
            for flags in ((False, False), (False, True), (True, False)):
                with self.subTest(state=state, flags=flags):
                    self.set_states([(self.repo, state)])
                    self.watcher.get_object.side_effect = [self.repo, dict(zip(("subscribed", "ignored"), flags))]
                    self.reconcile(apply=True)
                    self.watcher.request.assert_not_called()

    def test_unknown_graphql_result_and_invalid_metadata_fail_closed(self):
        for state in (None, "CUSTOM", "UNKNOWN"):
            self.set_states([(self.repo, state)])
            with self.assertRaisesRegex(poll.InvalidRequest, "GraphQL Watch state"):
                self.reconcile(apply=True)
        self.reader.write.return_value = {"data": {"nodes": [None]}, "errors": [{"message": "Forbidden"}]}
        with self.assertRaisesRegex(poll.InvalidRequest, "complete result"):
            self.reconcile(apply=True)
        self.reader.get_object.return_value = repository(archived=None)
        with self.assertRaisesRegex(poll.InvalidRequest, "eligibility"):
            self.reconcile(apply=True)
        self.watcher.get_object.assert_not_called()
        self.watcher.request.assert_not_called()

    def test_404_from_repository_visibility_is_not_a_candidate_and_403_is_not_404(self):
        for replies in ([poll.GitHubError("missing metadata", status=404)],
                        [self.repo, poll.GitHubError("forbidden", status=403)]):
            self.watcher.get_object.side_effect = replies
            with self.assertRaises(poll.GitHubError):
                self.reconcile(apply=True)
        self.watcher.get_object.side_effect = [repository(number=31)]
        with self.assertRaisesRegex(poll.InvalidRequest, "same eligible repository"):
            self.reconcile(apply=True)
        self.watcher.request.assert_not_called()

    def test_ambiguity_uses_one_readback_and_never_retries_put(self):
        def lose_reply(path, *, method, payload, before_send):
            before_send()
            raise poll.GitHubError("lost response")

        self.watcher.request.side_effect = lose_reply
        for final in (None, {"subscribed": True, "ignored": False}):
            with self.subTest(final=final):
                self.watcher.request.reset_mock()
                self.watcher.get_object.reset_mock()
                missing = poll.GitHubError("not watched", status=404)
                self.watcher.get_object.side_effect = [self.repo, missing, missing if final is None else final]
                if final is None:
                    with self.assertRaisesRegex(poll.InvalidRequest, "not confirmed"):
                        self.reconcile(apply=True)
                else:
                    self.reconcile(apply=True)
                self.watcher.request.assert_called_once()
                self.assertEqual(self.watcher.get_object.call_count, 3)

    def test_explicit_exclusions_hold_even_for_explicit_apply(self):
        with self.assertRaisesRegex(poll.InvalidRequest, "outside the Watch policy"):
            self.reconcile(apply=True, blocked=[TARGET])
        self.reader.write.assert_not_called()
        self.watcher.get_object.assert_not_called()


class CredentialAndEntryPointTests(unittest.TestCase):
    def test_exclusion_file_normalizes_names_and_rejects_ambiguous_entries(self):
        with patch.object(watch, "private_file", return_value="Owner/Keep # manual choice\n\n"):
            self.assertEqual(watch.exclusions(), {"owner/keep"})
        with (patch.object(watch, "private_file", return_value="Owner/*\n"),
              self.assertRaisesRegex(poll.InvalidRequest, "invalid repository")):
            watch.exclusions()

    def test_private_files_require_owner_mode_and_disallow_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(watch, "HOME", Path(tmp)):
            (Path(tmp) / ".config/github-event-tasks").mkdir(parents=True)
            path = Path(tmp) / ".config/github-event-tasks/notifications-token"
            path.write_text("fixture")
            path.chmod(0o640)
            with self.assertRaisesRegex(poll.InvalidRequest, "0600"):
                watch.private_file("notifications-token", 256)
            path.chmod(0o600)
            self.assertEqual(watch.private_file("notifications-token", 256), "fixture")
            moved = path.rename(path.with_suffix(".saved"))
            path.symlink_to(moved)
            with self.assertRaisesRegex(poll.InvalidRequest, "cannot open"):
                watch.private_file("notifications-token", 256)

    def test_exact_classic_scope_and_same_id_and_login_are_required(self):
        reader = Mock()
        reader.get_object.return_value = PROFILE
        watcher = Mock()

        def resolve(scopes, profile):
            def request(path, *, headers_out):
                headers_out["x-oauth-scopes"] = scopes
                return json.dumps(profile).encode(), 200, ""
            watcher.request.side_effect = request
            with (patch.object(watch, "private_file", return_value="ghp_" + "f" * 36),
                  patch.object(watch, "github_token", return_value="workspace-fixture"),
                  patch.object(watch, "GitHub", side_effect=[reader, watcher])):
                return watch.authenticated_clients()

        self.assertEqual(resolve("notifications", PROFILE), (reader, watcher, OWNER))
        for scopes in ("", "repo, notifications", "notifications, read:user"):
            with self.subTest(scopes=scopes), self.assertRaisesRegex(poll.InvalidRequest, "exactly"):
                resolve(scopes, PROFILE)
        for profile in ({"id": 8, "login": "Owner"}, {"id": 7, "login": "Other"}):
            with self.assertRaisesRegex(poll.InvalidRequest, "same owner"):
                resolve("notifications", profile)

    def test_scheduled_owner_opt_in_is_preview_only_and_independent_of_app_socket(self):
        lines = "@me KeepWorkflowsAlive\n@me WatchOwnedRepos\n"
        self.assertEqual(poll.parse_subscriptions(lines),
                         {"@me": {poll.KEEP_WORKFLOWS_EVENT, poll.WATCH_OWNED_EVENT}})
        value = base64.b64encode(lines.encode()).decode()
        with (patch.dict(os.environ, GITHUB_EVENT_SUBSCRIPTIONS_B64=value), patch("sys.argv", ["poll.py"]),
              patch.object(poll, "polling_paused", return_value=False), patch.object(watch, "run") as run,
              patch.object(poll, "poll_subscriptions") as normal):
            poll.main()
        run.assert_called_once_with()
        normal.assert_not_called()

    def test_manual_write_requires_exact_repo_and_respects_pause(self):
        with patch("sys.argv", ["poll.py", "--watch-owned-repos", "--apply-watch"]), self.assertRaises(SystemExit):
            poll.main()
        with (patch("sys.argv", ["poll.py", "--watch-owned-repos", "--apply-watch", "--repo", TARGET]),
              patch.object(poll, "polling_paused", return_value=True), patch.object(watch, "run") as run,
              self.assertRaises(SystemExit)):
            poll.main()
        run.assert_not_called()
