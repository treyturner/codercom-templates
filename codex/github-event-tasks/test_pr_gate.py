import unittest
from argparse import Namespace
from unittest.mock import patch

import pr_gate


class PullRequestGateTests(unittest.TestCase):
    def setUp(self):
        self.args = Namespace(
            action="review", repo="test-owner/Fork", base="main", branch="feat/upstream-merge-" + "0" * 20,
            fork="a" * 40, upstream="b" * 40, head="c" * 40, pr=123,
        )
        self.pr = {
            "state": "OPEN", "isDraft": False, "isCrossRepository": False, "baseRefName": self.args.base,
            "baseRefOid": self.args.fork, "headRefName": self.args.branch, "headRefOid": self.args.head,
            "reviewDecision": "",
        }
        self.request = {
            "body": f"@codex review\n\n<!-- upstream-merge-review:{self.args.head} -->",
            "user": {"login": "test-owner"}, "created_at": "2026-12-10T12:00:00Z",
            "html_url": "https://github.com/test-owner/Fork/pull/123#issuecomment-1",
        }
        self.clean = {
            "body": f"{pr_gate.CLEAN_REVIEW} Keep it up!\n\n**Reviewed commit:** `{self.args.head[:10]}`",
            "user": {"login": pr_gate.REVIEWER}, "created_at": "2026-12-10T12:01:00Z",
        }
        self.comments = []
        self.reviews = []
        self.runs = []
        self.statuses = []
        self.operations = []
        self.enterContext(patch.object(pr_gate, "gh", side_effect=self.github))

    def github(self, *args):
        if args[:2] == ("pr", "view"):
            return self.pr
        if args[0] == "api" and "/git/ref/" in args[1]:
            return {"object": {"sha": self.args.fork}}
        if args == ("api", "user"):
            return {"login": "test-owner"}
        if args[:3] == ("api", "--paginate", "--slurp"):
            if "/check-runs?" in args[3]:
                return [{"check_runs": self.runs}]
            if "/status?" in args[3]:
                return [{"statuses": self.statuses}]
            return [self.comments if "/issues/" in args[3] else self.reviews]
        if args[:3] == ("api", "-X", "POST"):
            self.operations.append(args)
            self.comments.append(self.request)
            return self.request
        if args[:3] == ("api", "-X", "PUT"):
            self.operations.append(args)
            return {"merged": True, "sha": "d" * 40}
        self.fail(f"Unexpected GitHub command: {args}")

    def test_review_waits_for_ci_and_is_reused(self):
        for runs, statuses in [
            ([{"status": "in_progress", "conclusion": None}], []),
            ([], [{"state": "failure"}]),
        ]:
            self.runs, self.statuses = runs, statuses
            with self.assertRaisesRegex(pr_gate.Blocked, "CI is pending"):
                pr_gate.run(self.args)
        self.assertEqual(self.operations, [])
        self.statuses = [{"state": "success"}]
        pr_gate.run(self.args)
        pr_gate.run(self.args)
        self.assertEqual(len(self.operations), 1)
        self.assertEqual(self.operations[0][-1], f"body={self.request['body']}")

    def test_only_current_codex_review_merges(self):
        self.args.action = "merge"
        self.comments = [self.request]
        for review in [
            dict(self.clean, user={"login": "someone-else"}),
            dict(self.clean, body=self.clean["body"].replace("c" * 10, "e" * 10)),
            dict(self.clean, created_at="2026-12-10T11:59:00Z"),
        ]:
            self.comments[1:] = [review]
            with self.assertRaisesRegex(pr_gate.Blocked, "Waiting for a clean Codex review"):
                pr_gate.run(self.args)
        self.comments[1:] = [self.clean]
        self.reviews = [{
            "user": {"login": pr_gate.REVIEWER}, "commit_id": self.args.head, "state": "COMMENTED",
            "submitted_at": "2026-12-10T12:02:00Z",
        }]
        with self.assertRaisesRegex(pr_gate.Blocked, "Waiting for a clean Codex review"):
            pr_gate.run(self.args)
        self.assertEqual(self.operations, [])
        self.comments.append(dict(self.clean, created_at="2026-12-10T12:03:00Z"))
        pr_gate.run(self.args)
        merge, = self.operations
        self.assertIn("merge_method=squash", merge)
        self.assertIn(f"sha={self.args.head}", merge)
        self.assertIn(f"commit_message=Upstream-Merge-Commit: {self.args.upstream}", merge)

    def test_final_checks_block_merge_if_pr_changed_during_review_lookup(self):
        self.args.action = "merge"
        self.comments = [self.request, self.clean]
        for k, v, message in [
            ("baseRefOid", "d" * 40, "base branch advanced"),
            ("headRefOid", "d" * 40, "match the expected"),
            ("reviewDecision", "CHANGES_REQUESTED", "Outstanding requested changes"),
        ]:
            def change_during_lookup(*args):
                if "/reviews?" in args[-1]:
                    self.pr[k] = v
                return self.github(*args)

            with self.subTest(field=k), patch.dict(self.pr), patch.object(pr_gate, "gh", side_effect=change_during_lookup):
                with self.assertRaisesRegex(pr_gate.Blocked, message):
                    pr_gate.run(self.args)
        self.assertEqual(self.operations, [])
