import base64
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import alert_review as review
import alerts
import dependabot as dep
from poll import ALERT_OBSERVE, ALERT_REVIEW_READ, GitHubError


REPO = dep.NUREVOLUTION
BASE, HEAD, OTHER = "a" * 40, "b" * 40, "c" * 40
BRANCH = "deps/security-fixture"
OWNER = {"id": 12, "type": "User", "login": "treyturner"}
BOT = {"id": review.CODEX_BOT, "type": "Bot", "login": review.REVIEWER}
APP = {"id": review.CODEX_APP, "slug": "chatgpt-codex-connector"}
START, FINISH, LATER = ("2026-12-31T02:41:00Z", "2026-12-31T02:42:00Z", "2026-12-31T02:43:00Z")
LOCK = "package-lock.json"
REPO_ID = 409
ALERT = {"number": 9, "name": "ws", "path": LOCK, "range": "<8.23.4", "ghsa": "GHSA-fixture",
         "patched": "8.23.4"}


def comment(number, user, body, at=START, **fields):
    return {"id": number, "user": user, "body": body, "created_at": at, "updated_at": at, **fields}


def lock(ws):
    return {"lockfileVersion": 3, "packages": {
        "node_modules/ws": {"version": ws},
        "node_modules/unchanged": {"version": "1.0.0"},
    }}


class AlertReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.batch = {
            "id": "fixture", "security": True, "phase": "review", "pr": 119, "repo_id": REPO_ID,
            "branch": BRANCH, "target": "main", "base": BASE, "head": HEAD, "path": LOCK,
            "alerts": [ALERT], "improved": [9], "notices": {},
        }
        self.pr = {"number": 119, "body": "<!-- alert-repair:fixture -->", "state": "open", "draft": False,
                   "base": {"ref": "main", "sha": BASE, "repo": {"id": REPO_ID}},
                   "head": {"ref": BRANCH, "sha": HEAD, "repo": {"id": REPO_ID}}}
        self.alert = {"number": 9, "state": "open",
                      "dependency": {"package": {"name": "ws", "ecosystem": "npm"}, "manifest_path": LOCK},
                      "security_advisory": {"ghsa_id": "GHSA-fixture"},
                      "security_vulnerability": {"package": {"name": "ws", "ecosystem": "npm"},
                                                 "vulnerable_version_range": "<8.23.4",
                                                 "first_patched_version": {"identifier": "8.23.4"}}}
        self.api = Mock(repo=REPO)
        self.api.get_object.side_effect = self.get_object
        self.api.collection.side_effect = self.collection
        self.api.get.return_value = [
            {"change_type": "removed", "name": "ws", "version": "8.23.1",
             "vulnerabilities": [{"advisory_ghsa_id": "GHSA-fixture"}]},
        ]
        self.files = [{"filename": LOCK, "status": "modified"}]
        self.comments, self.reviews, self.statuses, self.advisories = [], [], [], []
        self.checks = [{"status": "completed", "conclusion": "success"}]
        self.workflow = {"verify.yml": 1, "codeql.yml": 2}
        self.runs = list(self.ci_run(name, num) for name, num in self.workflow.items())
        self.rest = Mock()
        self.rest.get_object.return_value = OWNER
        self.public = Mock()
        self.public.collection.side_effect = lambda endpoint: iter(self.advisories)
        self.writer = Mock()
        self.writer.write.side_effect = self.post
        self.identity = self.enterContext(patch.object(review, "github_token", return_value="fixture"))
        self.clients = self.enterContext(patch.object(review, "GitHub", side_effect=self.github))
        self.alert_client = self.enterContext(patch.object(alerts, "client", return_value=self.api))
        self.enterContext(patch.object(alerts, "app_server"))
        self.enterContext(patch.object(dep, "deliver_notice"))
        self.enterContext(patch.object(dep, "HOME", self.root))
        self.save()

    def github(self, repo, token=None):
        if repo is None:
            return self.rest if token else self.public
        self.assertEqual((repo, token), (REPO, "fixture"))
        return self.writer

    def save(self):
        with closing(dep.ledger(self.root / "alerts.sqlite3")) as db:
            dep.save(db, self.batch)

    def ledger(self):
        with closing(dep.ledger(self.root / "alerts.sqlite3")) as db:
            return json.loads(db.execute("SELECT record FROM batches").fetchone()[0])

    def run_service(self):
        alerts.service(REPO, None, self.root, True, False)
        return self.ledger()["codex_review"]

    def ci_run(self, name, ident):
        return {"id": ident + 100, "workflow_id": ident, "event": "pull_request", "head_branch": BRANCH,
                "head_sha": HEAD, "head_repository": {"full_name": REPO}, "run_attempt": 1,
                "path": f".github/workflows/{name}", "status": "completed", "conclusion": "success"}

    def get_object(self, endpoint=""):
        if not endpoint:
            return {"id": REPO_ID, "default_branch": "main", "owner": OWNER}
        if endpoint == "pulls/119":
            return self.pr
        if endpoint == "actions/permissions":
            return {"enabled": True}
        if endpoint.startswith("actions/workflows/"):
            workflow = endpoint.rsplit("/", 1)[1]
            return {"state": "active", "id": self.workflow[workflow], "path": f".github/workflows/{workflow}"}
        if endpoint == f"commits/{HEAD}":
            return {"sha": HEAD, "parents": [{"sha": BASE}]}
        if endpoint == f"commits/{HEAD[:10]}":
            return {"sha": HEAD}
        if endpoint == "dependabot/alerts/9":
            return self.alert
        if endpoint.startswith("contents/"):
            sha = parse_qs(urlsplit(endpoint).query)["ref"][0]
            return {"type": "file", "encoding": "base64",
                    "content": base64.b64encode(json.dumps(lock("8.23.1" if sha == BASE else "8.23.4")).encode())}
        self.fail(f"unexpected GET {endpoint}")

    def collection(self, endpoint, key=None):
        path = urlsplit(endpoint).path
        if path == "actions/runs":
            return iter(self.runs)
        if path.startswith("actions/workflows/"):
            workflow = path.split("/")[2]
            return iter(run for run in self.runs if run["path"].endswith("/" + workflow))
        data = {"pulls/119/files": self.files, "issues/119/comments": self.comments, "pulls/119/reviews": self.reviews,
                f"commits/{HEAD}/check-runs": self.checks, f"commits/{HEAD}/status": self.statuses}
        return iter(data[path])

    def owner_request(self, body=None):
        return comment(4, OWNER, body or review.request_marker(HEAD), author_association="OWNER")

    def clean(self, sha=HEAD[:10], at=FINISH, user=BOT, app=APP):
        return comment(5, user, f"<!-- codex-review-receipt:v1 -->\n\n"
                                f"Codex Review: Didn't find any major issues.\n\n**Reviewed commit:** `{sha}`",
                       at, performed_via_github_app=app)

    def post(self, method, endpoint, payload, *, before_send):
        self.assertEqual((method, endpoint, payload), ("POST", "issues/119/comments",
                                                       {"body": review.request_marker(HEAD)}))
        before_send()
        self.assertIn(HEAD, self.ledger()["codex_review_requests"])
        request = self.owner_request()
        self.comments.append(request)
        return request

    def test_service_posts_once_across_restarts_and_reports_clean_exact_head(self):
        self.assertEqual(self.run_service()["state"], "waiting_review")
        self.assertEqual(self.run_service()["state"], "waiting_review")
        self.comments.append(self.clean())
        result = self.run_service()
        self.assertEqual(result["state"], "reviewed_green")
        self.assertEqual(result["dependencies"], {"graph": "incomplete", "changed_versions": 1, "improved": [9]})
        self.assertEqual(self.pr["state"], "open")
        self.writer.write.assert_called_once()
        self.api.write.assert_not_called()
        queries = [parse_qs(urlsplit(call.args[0]).query) for call in self.public.collection.call_args_list]
        self.assertTrue(all(q["affects"] == ["ws@8.23.4"] for q in queries))

    def test_recovers_accepted_request_with_lost_response_no_duplicate(self):
        def lost(*args, **kwargs):
            self.post(*args, **kwargs)
            raise GitHubError("lost reply")

        self.writer.write.side_effect = lost
        self.assertEqual(self.run_service()["state"], "blocked")
        self.assertEqual(self.run_service()["request_id"], 4)
        self.comments.append(self.clean())
        self.assertEqual(self.run_service()["state"], "reviewed_green")
        self.writer.write.assert_called_once()

    def test_holds_unconfirmed_attempt_and_reports_permission_denial(self):
        for status in (None, 403):
            with self.subTest(status=status):
                self.writer.write.reset_mock()
                self.save()

                def blocked(*args, before_send):
                    before_send()
                    raise GitHubError("fixture", status=status)

                self.writer.write.side_effect = blocked
                self.assertEqual(self.run_service()["state"], "blocked")
                second = self.run_service()
                self.assertEqual(second["state"], "blocked")
                self.assertIn("HTTP 403" if status else "unconfirmed", second["reason"])
                self.writer.write.assert_called_once()

    def test_definitively_unsent_request_is_eligible_next_pass(self):
        self.writer.write.side_effect = GitHubError("preflight cooldown", retry_at=1000)
        self.assertEqual(self.run_service()["state"], "blocked")
        self.assertNotIn("codex_review_requests", self.ledger())
        self.writer.write.side_effect = self.post
        self.assertEqual(self.run_service()["request_id"], 4)

    def test_recognizes_existing_plain_owner_request_and_does_not_duplicate(self):
        self.comments = [self.owner_request("@codex review")]
        self.assertEqual(self.run_service()["state"], "waiting_review")
        self.comments.append(self.clean())
        self.assertEqual(self.run_service()["state"], "reviewed_green")
        self.writer.write.assert_not_called()
        self.identity.assert_not_called()

    def test_wrong_owner_credentials_and_forged_request_cannot_authorize_review(self):
        self.rest.get_object.return_value = dict(OWNER, id=22)
        self.comments = [dict(self.owner_request(), user=dict(OWNER, id=22)), self.clean()]
        self.assertIn("repository owner", self.run_service()["reason"])
        self.writer.write.assert_not_called()

    def test_rejects_stale_wrong_app_ambiguous_prefix_and_adverse_review(self):
        self.comments = [self.owner_request()]
        for receipt in (self.clean(OTHER), self.clean(at="2026-12-31T02:40:59Z"),
                        self.clean(user=dict(BOT, id=0)), self.clean(app=dict(APP, id=0))):
            with self.subTest(receipt=receipt):
                self.comments[1:] = [receipt]
                self.assertNotEqual(self.run_service()["state"], "reviewed_green")
        self.comments[1:] = [self.clean()]
        self.api.get_object.side_effect = lambda path="": (
            {"sha": OTHER} if path == f"commits/{HEAD[:10]}" else self.get_object(path))
        self.assertNotEqual(self.run_service()["state"], "reviewed_green")
        self.api.get_object.side_effect = self.get_object
        self.reviews = [{"user": BOT, "state": "CHANGES_REQUESTED", "commit_id": HEAD, "submitted_at": LATER}]
        self.assertNotEqual(self.run_service()["state"], "reviewed_green")
        self.writer.write.assert_not_called()

    def test_adverse_app_summary_blocks_existing_clean_receipt(self):
        state = {"code_review": {"commit_sha": HEAD, "status": "completed",
                                 "has_any_findings": True, "has_unresolved_findings": True}}
        self.comments = [
            self.owner_request(), self.clean(),
            comment(6, BOT, f"{review.SUMMARY}\n<!-- codex-review-state:v1 {json.dumps(state)} -->", LATER,
                    performed_via_github_app=APP),
        ]
        self.assertIn("has findings", self.run_service()["reason"])
        self.writer.write.assert_not_called()

    def test_all_configured_workflows_check_runs_and_statuses_required(self):
        normal = self.runs
        for bad in ([], normal[:1], [normal[0], dict(normal[1], head_sha=OTHER)],
                    [normal[0], dict(normal[1], conclusion="failure")]):
            with self.subTest(runs=bad):
                self.runs = bad
                self.assertIn("exact-head", self.run_service()["reason"])
        self.runs = normal
        self.statuses = [{"state": "failure"}]
        self.assertIn("commit status", self.run_service()["reason"])
        self.statuses = []
        self.checks = []
        self.assertIn("check runs", self.run_service()["reason"])
        self.writer.write.assert_not_called()

    def test_private_commit_statuses_use_separate_read_scope(self):
        review_api = Mock(repo=REPO)
        review_api.get_object.side_effect = self.get_object
        review_api.get.side_effect = self.api.get
        review_api.collection.side_effect = self.collection

        def observation_only(endpoint, key=None):
            if endpoint == f"commits/{HEAD}/status":
                raise GitHubError("Commit statuses read required", status=403)
            return self.collection(endpoint, key)

        def scoped(repo, permissions):
            self.assertEqual(repo, REPO)
            if permissions == ALERT_OBSERVE:
                return self.api
            self.assertEqual(permissions, {**ALERT_OBSERVE, "statuses": "read"})
            return review_api

        self.api.collection.side_effect = observation_only
        self.alert_client.side_effect = scoped
        self.assertEqual(self.run_service()["state"], "waiting_review")
        self.comments.append(self.clean())
        self.assertEqual(self.run_service()["state"], "reviewed_green")
        self.alert_client.assert_any_call(REPO, ALERT_REVIEW_READ)
        review_api.collection.assert_any_call(f"commits/{HEAD}/status", "statuses")
        self.writer.write.assert_called_once()

    def test_denied_review_read_scope_keeps_ordinary_alert_observation_working(self):
        def scoped(repo, permissions):
            if permissions == ALERT_OBSERVE:
                return self.api
            self.assertEqual(permissions, ALERT_REVIEW_READ)
            raise GitHubError("installation did not grant that permission", status=422)

        self.alert_client.side_effect = scoped
        outcome = self.run_service()
        self.assertEqual(outcome["state"], "blocked")
        self.assertIn("Commit statuses read", outcome["reason"])
        saved = self.ledger()
        self.assertEqual(saved["phase"], "review")
        self.assertEqual(saved["observed_ci"][0], HEAD)
        self.writer.write.assert_not_called()

    def test_head_is_rechecked_before_post_and_before_reporting_green(self):
        def drift_on_collection(endpoint, key=None):
            if endpoint == "issues/119/comments":
                self.pr["head"]["sha"] = OTHER
            return self.collection(endpoint, key)

        self.api.collection.side_effect = drift_on_collection
        self.assertIn("head changed", self.run_service()["reason"])
        self.writer.write.assert_not_called()
        self.pr["head"]["sha"] = HEAD
        self.comments = [self.owner_request(), self.clean()]
        self.assertIn("head changed", self.run_service()["reason"])
        self.writer.write.assert_not_called()

    def test_earlier_green_status_is_withdrawn_when_open_head_changes(self):
        self.comments = [self.owner_request(), self.clean()]
        self.assertEqual(self.run_service()["state"], "reviewed_green")
        self.pr["head"]["sha"] = OTHER
        self.assertEqual(self.run_service()["state"], "blocked")
        self.writer.write.assert_not_called()

    def test_official_changed_version_advisory_blocks_even_if_old_graph_misses_it(self):
        self.api.get.side_effect = GitHubError("no submitted graph", status=404)
        self.advisories = [
            {"ghsa_id": "GHSA-unrelated", "vulnerabilities": [
                {"package": {"ecosystem": "npm", "name": "unchanged"}, "vulnerable_version_range": "<2.0.0"}]},
            {"ghsa_id": "GHSA-old", "vulnerabilities": [
                {"package": {"ecosystem": "npm", "name": "ws"}, "vulnerable_version_range": "<8.23.4"}]},
        ]
        self.assertEqual(self.run_service()["dependencies"]["graph"], "unavailable")
        self.writer.write.assert_called_once()
        self.writer.write.reset_mock()
        self.advisories.append({"ghsa_id": "GHSA-new", "vulnerabilities": [
            {"package": {"ecosystem": "npm", "name": "ws"}, "vulnerable_version_range": "<8.24.0"}]})
        self.assertIn("GHSA-new", self.run_service()["reason"])
        self.writer.write.assert_not_called()

    def test_extra_files_and_changed_alert_record_hold(self):
        self.files.append({"filename": "package.json", "status": "modified"})
        self.assertIn("lockfile-only", self.run_service()["reason"])
        self.files.pop()
        self.alert["state"] = "dismissed"
        self.assertIn("Dependabot alert 9 changed", self.run_service()["reason"])
        self.writer.write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
