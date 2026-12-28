import os
import subprocess
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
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
            "body": "<!-- codex-review-receipt:v1 -->\n\n"
                    "Codex Review: Didn't find any major issues. Nice work!\n\n"
                    f"**Reviewed commit:** `{self.args.head[:10]}`\n\n<details> <summary>About Codex</summary>\n</details>",
            "user": {"login": pr_gate.REVIEWER}, "created_at": "2026-12-10T12:01:00Z",
        }
        self.comments = []
        self.reviews = []
        self.runs = []
        self.statuses = []
        self.operations = []
        self.enterContext(patch.object(pr_gate, "gh", side_effect=self.github))
        self.check_history = self.enterContext(patch.object(pr_gate, "check_history"))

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
            dict(self.clean, body=self.clean["body"].replace("receipt:v1", "receipt:v2")),
            dict(self.clean, body="Unexpected prefix\n" + self.clean["body"]),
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
        self.assertIn("merge_method=merge", merge)
        self.assertIn(f"sha={self.args.head}", merge)

    def test_legacy_clean_receipt_still_passes(self):
        legacy = dict(self.clean, body=self.clean["body"].split("\n\n", 1)[1])
        self.assertTrue(pr_gate.codex_approved(self.args.head, self.request, [legacy], []))

    def test_missing_upstream_ancestry_blocks_review_and_merge(self):
        self.check_history.side_effect = pr_gate.Blocked("The PR head must retain both commits")
        self.comments = [self.request, self.clean]
        for action in ("review", "merge"):
            self.args.action = action
            with self.assertRaisesRegex(pr_gate.Blocked, "retain both commits"):
                pr_gate.run(self.args)
        self.assertEqual(self.operations, [])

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


class ResolutionHistoryTests(unittest.TestCase):
    def test_merge_retains_the_upstream_commit_for_the_next_sync(self):
        repo = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*args, check=True):
            return subprocess.run(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                cwd=repo, check=check, capture_output=True, text=True,
            )

        config = repo / "platformio.ini"
        git("init", "-b", "fork")
        config.write_text("build_flags = base\n")
        git("add", config.name)
        git("commit", "-m", "Common ancestor")
        git("branch", "upstream")
        config.write_text("build_flags = base custom\n")
        git("commit", "-am", "Fork settings")
        fork = git("rev-parse", "HEAD").stdout.strip()
        git("switch", "upstream")
        config.write_text("build_flags = base upstream\n")
        git("commit", "-am", "Upstream settings")
        upstream = git("rev-parse", "HEAD").stdout.strip()

        git("switch", "-c", "resolution", "fork")
        self.assertEqual(git("merge", "upstream", check=False).returncode, 1)
        self.assertTrue(git("ls-files", "-u").stdout)
        config.write_text("build_flags = base custom\n")
        git("add", config.name)
        git("commit", "-m", "Resolve conflict by retaining the fork settings")
        resolution = git("rev-parse", "HEAD").stdout.strip()
        git("diff", "--exit-code", fork, resolution)

        git("switch", "-c", "squashed", "fork")
        git("merge", "--squash", "resolution")
        git("commit", "--allow-empty", "-m", "Squash resolution")
        squashed = git("rev-parse", "HEAD").stdout.strip()
        git("diff", "--exit-code", resolution, squashed)
        with patch.dict(os.environ, {"GIT_DIR": str(repo / ".git")}):
            pr_gate.check_history(Namespace(fork=fork, upstream=upstream, head=resolution))
            with self.assertRaisesRegex(pr_gate.Blocked, "retain both"):
                pr_gate.check_history(Namespace(fork=fork, upstream=upstream, head=squashed))
        self.assertEqual(git("merge", "upstream", check=False).returncode, 1)
        self.assertTrue(git("ls-files", "-u").stdout)
        git("merge", "--abort")

        git("switch", "fork")
        git("merge", "--no-ff", "resolution", "-m", "Merge resolution PR")
        git("merge-base", "--is-ancestor", upstream, "fork")

        git("switch", "upstream")
        (repo / "README.md").write_text("The next upstream change.\n")
        git("add", "README.md")
        git("commit", "-m", "Update upstream documentation")
        self.assertEqual(git("merge-base", "fork", "upstream").stdout.strip(), upstream)
        git("switch", "fork")
        git("merge", "--no-commit", "--no-ff", "upstream")
        self.assertFalse(git("ls-files", "-u").stdout)
        self.assertEqual(config.read_text(), "build_flags = base custom\n")
