import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import dependabot
import poll


THREAD = "01a268b6-29c7-7ff0-8991-c20be7d87675"


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.remote = self.root / "remote.git"
        self.author = self.root / "author"
        self.worktree = self.root / "task"
        self.staging = self.root / "cleanup"
        self.api = Mock(repo="test-owner/example", token=None)
        self.git = poll.git
        self.git(self.root, "init", "--bare", "-b", "main", str(self.remote))
        self.git(self.root, "init", "-b", "main", str(self.author))
        (self.author / "base").write_text("base")
        self.commit("base")
        self.git(self.author, "checkout", "-b", "deps/update")
        (self.author / "update").write_text("update")
        self.commit("update")
        self.head = self.git(self.author, "rev-parse", "HEAD").stdout.strip()
        self.git(self.author, "checkout", "main")
        self.git(self.author, "merge", "--squash", "deps/update")
        self.commit("squash")
        self.merge = self.git(self.author, "rev-parse", "HEAD").stdout.strip()
        self.git(self.author, "push", str(self.remote), "main", "deps/update")
        self.pr = {
            "number": 1, "state": "closed", "merged": True, "merge_commit_sha": self.merge,
            "head": {"ref": "deps/update", "sha": self.head, "repo": {"full_name": self.api.repo}},
            "base": {"ref": "main", "repo": {"full_name": self.api.repo}},
        }
        self.app = Mock()
        self.archived = False

        def rpc(method, params):
            if method == "thread/read":
                return {"thread": {"id": THREAD, "cwd": str(self.worktree), "turns": []}}
            if method == "thread/list":
                return {"data": [{"id": THREAD}] if self.archived else []}
            if method == "thread/archive":
                self.archived = True
                return {}
            self.fail(f"unexpected RPC {method}")

        self.app.call.side_effect = rpc
        self.enterContext(patch.object(poll, "git", side_effect=self.fixture_git))

    def commit(self, message):
        self.git(self.author, "add", ".")
        self.git(self.author, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                 "commit", "-m", message)

    def fixture_git(self, path, *args, **kwargs):
        return self.git(path, *(str(self.remote) if arg.startswith("https://github.com/") else arg for arg in args),
                        **kwargs)

    def clone(self):
        self.git(self.root, "clone", "-b", "deps/update", str(self.remote), str(self.worktree))

    def remote_head(self):
        return self.git(self.remote, "rev-parse", "--verify", "-q", "refs/heads/deps/update", check=False).stdout.strip()

    def cleanup(self, **kwargs):
        return poll.cleanup_task(self.api, self.app, THREAD, self.worktree, "main", [self.pr], **kwargs)

    def unmerged_commit(self):
        tree = self.git(self.worktree, "rev-parse", "HEAD^{tree}").stdout.strip()
        return self.git(self.worktree, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                        "commit-tree", tree, "-p", self.head, "-m", "unmerged").stdout.strip()

    def test_squash_merged_branch_and_disposable_checkout_are_removed_and_archived(self):
        self.clone()
        self.git(self.worktree, "update-ref", "refs/codex/turn-diffs/captures/test", self.unmerged_commit())
        self.assertTrue(self.cleanup(staging=self.staging))
        self.assertFalse(self.worktree.exists())
        self.assertFalse(self.staging.exists())
        self.assertEqual(self.remote_head(), "")
        self.assertTrue(self.archived)
        self.assertTrue(self.cleanup(staging=self.staging))
        self.assertEqual(sum(call.args[0] == "thread/archive" for call in self.app.call.call_args_list), 1)

    def test_dirty_checkout_and_advanced_remote_branch_are_preserved(self):
        self.clone()
        (self.worktree / "local").write_text("untracked")
        with self.assertRaisesRegex(poll.InvalidRequest, "local changes"):
            self.cleanup(staging=self.staging)
        self.assertEqual(self.remote_head(), "")
        self.assertTrue(self.worktree.exists())
        (self.worktree / "local").unlink()
        self.git(self.author, "checkout", "deps/update")
        (self.author / "new").write_text("new")
        self.commit("new work")
        self.git(self.author, "push", str(self.remote), "deps/update")
        with self.assertRaisesRegex(poll.InvalidRequest, "advanced"):
            self.cleanup(staging=self.staging)
        self.assertTrue(self.worktree.exists())
        self.assertNotEqual(self.remote_head(), self.head)
        self.assertFalse(self.archived)

    def test_unmerged_local_branch_preserves_checkout_and_task(self):
        self.clone()
        self.git(self.worktree, "branch", "unfinished-repair", self.unmerged_commit())
        with self.assertRaisesRegex(poll.InvalidRequest, "unmerged local ref"):
            self.cleanup(staging=self.staging)
        self.assertEqual(self.remote_head(), "")
        self.assertTrue(self.worktree.exists())
        self.assertFalse(self.archived)

    def test_linked_checkout_only_removes_its_merged_branch(self):
        bare = self.root / "shared.git"
        self.git(self.root, "clone", "--bare", str(self.remote), str(bare))
        self.git(bare, "branch", "other", "main")
        self.git(bare, "worktree", "add", str(self.worktree), "deps/update")
        with (bare / "info/exclude").open("a") as excluded:
            excluded.write("\nignored-build\n")
        (self.worktree / "ignored-build").write_text("generated")
        self.assertTrue(self.cleanup(bare=bare))
        self.assertFalse(self.worktree.exists())
        self.assertEqual(self.remote_head(), "")
        self.assertEqual(self.git(bare, "branch", "--list", "deps/update").stdout, "")
        self.assertTrue(self.git(bare, "branch", "--list", "other").stdout)

    def test_removal_interruption_resumes_from_staging(self):
        self.clone()
        remove = poll.shutil.rmtree

        def interrupted(path, *args, **kwargs):
            if Path(path) == self.staging:
                raise OSError("fixture failure")
            return remove(path, *args, **kwargs)

        with patch.object(poll.shutil, "rmtree", side_effect=interrupted):
            with self.assertRaises(OSError):
                self.cleanup(staging=self.staging)
        self.assertFalse(self.worktree.exists())
        self.assertTrue(self.staging.exists())
        self.assertFalse(self.archived)
        self.assertTrue(self.cleanup(staging=self.staging))
        self.assertFalse(self.staging.exists())
        self.assertTrue(self.archived)

    def test_active_task_is_not_cleaned(self):
        self.clone()
        self.app.call.side_effect = None
        self.app.call.return_value = {"thread": {"id": THREAD, "cwd": str(self.worktree),
                                                "turns": [{"status": "inProgress"}]}}
        self.assertFalse(self.cleanup(staging=self.staging))
        self.assertTrue(self.worktree.exists())
        self.assertEqual(self.remote_head(), self.head)

    def test_remote_delete_denial_keeps_checkout_branch_and_task(self):
        self.clone()
        self.git(self.remote, "config", "receive.denyDeletes", "true")
        with self.assertRaises(subprocess.CalledProcessError):
            self.cleanup(staging=self.staging)
        self.assertEqual(self.remote_head(), self.head)
        self.assertTrue(self.worktree.is_dir())
        self.assertFalse(self.staging.exists())
        self.assertFalse(self.archived)

    def test_archive_failure_retries_after_local_and_remote_cleanup(self):
        self.clone()
        rpc = self.app.call.side_effect

        def unavailable(method, params):
            if method == "thread/archive":
                raise poll.RpcError("fixture archive failure")
            return rpc(method, params)

        self.app.call.side_effect = unavailable
        with self.assertRaises(poll.RpcError):
            self.cleanup(staging=self.staging)
        self.assertFalse(self.worktree.exists())
        self.assertEqual(self.remote_head(), "")
        self.app.call.side_effect = rpc
        self.assertTrue(self.cleanup(staging=self.staging))
        self.assertTrue(self.archived)

    def test_all_confirmed_merged_branches_are_pruned(self):
        self.git(self.remote, "branch", "deps/source", self.head)
        self.clone()
        source = {**self.pr, "number": 2, "head": {**self.pr["head"], "ref": "deps/source"}}
        self.assertTrue(poll.cleanup_task(self.api, self.app, THREAD, self.worktree, "main",
                                          [self.pr, source], staging=self.staging))
        self.assertEqual(self.git(self.remote, "branch", "--list", "deps/*").stdout, "")


class CompletionTests(unittest.TestCase):
    def test_conflict_cleanup_requires_successful_exact_trunk_workflows(self):
        source = poll.PHAZERVILLE_SOURCE
        api = Mock(repo=source.repo)
        sha = "a" * 40
        run = {"id": 1, "run_attempt": 1, "workflow_id": 2, "event": "push", "head_branch": source.branch,
               "head_sha": sha, "head_repository": {"full_name": source.repo}, "path": source.workflow,
               "status": "completed", "conclusion": "success"}
        api.collection.return_value = [dict(run, event="pull_request")]
        self.assertFalse(poll.trunk_ci_green(api, source, sha))
        for event in ("schedule", "workflow_dispatch"):
            api.collection.return_value = [dict(run, event=event)]
            self.assertTrue(poll.trunk_ci_green(api, source, sha))
            api.collection.return_value = [dict(run, event=event, head_sha="b" * 40)]
            self.assertFalse(poll.trunk_ci_green(api, source, sha))
        api.collection.return_value = [run, dict(run, run_attempt=2, conclusion="failure")]
        self.assertFalse(poll.trunk_ci_green(api, source, sha))
        api.collection.return_value = [run, dict(run, run_attempt=2, conclusion="success")]
        self.assertTrue(poll.trunk_ci_green(api, source, sha))

        schedule = dict(run, id=2, event="schedule")
        other_push = dict(run, id=3, workflow_id=3, path=".github/workflows/test.yml", conclusion="failure")
        api.collection.return_value = [schedule, other_push]
        self.assertFalse(poll.trunk_ci_green(api, source, sha))
        api.collection.return_value = [schedule, other_push, dict(other_push, run_attempt=2, conclusion="success")]
        self.assertTrue(poll.trunk_ci_green(api, source, sha))
        api.collection.return_value = [dict(run, conclusion="failure"), schedule]
        self.assertFalse(poll.trunk_ci_green(api, source, sha))
        api.collection.return_value = [run, dict(schedule, conclusion="failure")]
        self.assertFalse(poll.trunk_ci_green(api, source, sha))
        api.collection.assert_called_with(f"actions/runs?branch={source.branch}&head_sha={sha}", "workflow_runs")

    def test_dependabot_cleanup_requires_green_trunk_and_includes_original_pr(self):
        with tempfile.TemporaryDirectory() as scratch, closing(dependabot.ledger(Path(scratch) / "ledger")) as db:
            state = Path(scratch)
            api = Mock(repo="test-owner/example")
            sha = "a" * 40
            branch = "dependabot/npm_and_yarn/update"
            pr = {"number": 1, "state": "closed", "merged": True, "merge_commit_sha": "b" * 40,
                  "user": {"login": dependabot.BOT, "type": "Bot"},
                  "head": {"ref": branch, "sha": sha, "repo": {"id": 3, "full_name": api.repo}},
                  "base": {"ref": "main", "repo": {"id": 3, "full_name": api.repo}}}
            batch = {"id": "fixture", "direct": True, "branch": branch, "phase": "complete",
                     "sources": [{"number": 1, "sha": sha}], "pr": 1, "thread": THREAD, "notices": {},
                     "merge_sha": pr["merge_commit_sha"]}
            api.get_object.side_effect = lambda path="": pr if path else {"id": 3}
            app = Mock()
            with (patch.object(dependabot, "monitor", return_value=False) as monitor,
                  patch.object(dependabot, "scoped_client", return_value=api) as credential,
                  patch.object(dependabot, "cleanup_task", return_value=True) as cleanup):
                dependabot.cleanup_batch(db, api, app, batch, state / "task", state, 100)
                cleanup.assert_not_called()
                credential.assert_not_called()
                monitor.return_value = True
                dependabot.cleanup_batch(db, api, app, batch, state / "task", state, 101)
                cleanup.assert_called_once_with(api, app, THREAD, state / "task", "main", [pr],
                                                staging=state / "cleanup-fixture")
                self.assertTrue(batch["cleanup_done"])
                credential.assert_called_once_with(api.repo, poll.CONTENTS_WRITE)
