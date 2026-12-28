import json
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import dependabot as dep


BASE = "a" * 40
HEAD = "b" * 40
MERGE = "c" * 40
THREAD = "01a268b6-29c7-7ff0-8991-c20be7d87675"
SOURCE = {"number": 136, "sha": "d" * 40}
GREEN_RUN = {"id": 5, "run_attempt": 1, "status": "completed", "conclusion": "success"}


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(dep, "repository_actions_enabled", return_value=None))
        self.enterContext(patch.object(dep, "workflow_issue", return_value=None))
        self.cwd = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = self.cwd / "ledger.sqlite3"
        self.db = self.enterContext(closing(dep.ledger(self.db_path)))
        self.api = Mock(repo="treyturner/treyturner.info-astro", token="fixture-app-token")
        self.scoped_client = self.enterContext(patch.object(dep, "scoped_client", return_value=self.api))
        self.api.collection.side_effect = lambda *args: iter([])
        self.batch = {
            "id": "fixture", "branch": "deps/batch-fixture", "base": BASE, "sources": [SOURCE],
            "phase": "checks", "notices": {}, "head": HEAD, "pr": 999, "since": 100,
        }
        self.pr = {
            "number": 999, "head": {"sha": HEAD, "ref": self.batch["branch"], "repo": {"full_name": self.api.repo}},
            "base": {"ref": "main", "repo": {"full_name": self.api.repo}}, "body": "<!-- dependabot-batch:fixture -->",
            "state": "open", "draft": False, "mergeable": True,
        }
        self.api.get_object.return_value = self.pr

    def test_freezes_only_a_stable_group_and_remembers_it_after_restart(self):
        examples = {
            "treyturner/beets-plugins": [58],
            "treyturner/treyturner.info-astro": [136, 137],
            "treyturner/nurevolution.net": [102, 103],
        }
        for repo, numbers in examples.items():
            with self.subTest(repo=repo):
                sources = [{"number": n, "sha": f"{n:040x}"} for n in numbers]
                self.assertIsNone(dep.freeze(self.db, repo, BASE, sources, 100))
                with closing(dep.ledger(self.db_path)) as restarted:
                    self.assertIsNone(dep.freeze(restarted, repo, BASE, sources, 699))
                    frozen = dep.freeze(restarted, repo, BASE, sources, 700)
                    self.assertEqual(frozen["sources"], sources)
                    self.assertEqual(frozen.get("direct", False), len(sources) == 1)
                    self.assertIsNone(dep.freeze(restarted, repo, BASE, sources, 1000))

    def direct_pr(self):
        branch = "dependabot/github_actions/routine-actions-d67bd51282"
        dep.freeze(self.db, self.api.repo, BASE, [SOURCE], 100)
        batch = dep.freeze(self.db, self.api.repo, BASE, [SOURCE], 700)
        self.pr.update(number=SOURCE["number"], user={"type": "Bot", "login": dep.BOT}, body="")
        self.pr["head"].update(sha=SOURCE["sha"], ref=branch, repo={"id": 7})
        self.pr["base"]["repo"] = {"id": 7}
        return batch, branch

    def test_single_pr_uses_its_own_ci_and_merges_without_opening_a_stack(self):
        batch, branch = self.direct_pr()
        with (patch.object(dep, "fetch_sources", return_value=(7, BASE)),
              patch.object(dep, "checkout", return_value=True),
              patch.object(dep, "git_head", return_value=SOURCE["sha"]),
              patch.object(dep, "ancestor", return_value=True),
              patch.object(dep, "routine_diff", return_value=True),
              patch.object(dep, "git", return_value=Mock(stdout="")) as git,
              patch.object(dep, "latest_run", return_value=GREEN_RUN) as run):
            dep.advance(self.db, self.api, batch, self.cwd, 700)
            self.assertIn(f"Original Dependabot PR: https://github.com/{self.api.repo}/pull/{SOURCE['number']}",
                          dep.batch_prompt(self.api, batch, "start", "Ready"))
            self.api.write.assert_not_called()
            batch["notices"]["start"]["state"] = "sent"
            self.api.write.return_value = {"merged": True}
            run.return_value = dict(GREEN_RUN, conclusion="failure")
            with patch.object(dep, "capture_failure") as failed:
                dep.advance(self.db, self.api, batch, self.cwd, 701)
                self.assertTrue(failed.called)
            self.api.write.assert_not_called()
            run.return_value = GREEN_RUN
            dep.advance(self.db, self.api, batch, self.cwd, 702)
            run.assert_called_with(self.api, "codeql.yml", "pull_request", branch,
                                   sha=SOURCE["sha"])
            self.api.write.assert_called_once_with("PUT", f"pulls/{SOURCE['number']}/merge",
                                                   {"sha": SOURCE["sha"], "merge_method": "merge"})
            self.pr.update(state="closed", merged=True, merge_commit_sha=MERGE, merged_at="2026-12-15T13:00:00Z")
            dep.advance(self.db, self.api, batch, self.cwd, 703)
            self.assertEqual(batch["phase"], "monitoring")
            self.assertEqual(batch["merge_sha"], MERGE)
            self.assertFalse(any(call.args[1] == "push" for call in git.call_args_list))

    def test_single_pr_reconciles_a_repair_push_after_restart(self):
        batch, branch = self.direct_pr()
        ref = f"refs/heads/{branch}"
        with (patch.object(dep, "fetch_sources", return_value=(7, BASE)),
              patch.object(dep, "checkout", return_value=True),
              patch.object(dep, "git_head", return_value=HEAD),
              patch.object(dep, "ancestor", return_value=True),
              patch.object(dep, "routine_diff", return_value=True),
              patch.object(dep, "git", side_effect=subprocess.TimeoutExpired("git push", 60)) as git):
            with self.assertRaises(subprocess.TimeoutExpired):
                dep.advance(self.db, self.api, batch, self.cwd, 700)
            git.assert_called_once_with(self.cwd, "push", f"--force-with-lease={ref}:{SOURCE['sha']}",
                                        f"https://github.com/{self.api.repo}.git", f"{HEAD}:{ref}", token=self.api.token)
            self.pr["head"]["sha"] = HEAD
            with closing(dep.ledger(self.db_path)) as restarted:
                saved = json.loads(restarted.execute("SELECT record FROM batches").fetchone()[0])
                dep.advance(restarted, self.api, saved, self.cwd, 701)
                self.assertEqual(saved["head"], HEAD)
                self.assertNotIn("pending_head", saved)
            self.assertEqual(git.call_count, 1)
            self.api.write.assert_not_called()

    def test_external_single_pr_update_never_closes_the_original(self):
        batch, _ = self.direct_pr()
        self.pr["head"]["sha"] = HEAD
        with (patch.object(dep, "fetch_sources", return_value=(7, BASE)),
              patch.object(dep, "checkout") as checkout):
            dep.advance(self.db, self.api, batch, self.cwd, 700)
        self.assertEqual(batch["phase"], "superseded")
        self.assertEqual(self.pr["state"], "open")
        self.api.write.assert_not_called()
        checkout.assert_not_called()

    def test_paused_single_pr_reconciles_a_new_base_without_replacing_task(self):
        batch, _ = self.direct_pr()
        batch.update(phase="checks", thread=THREAD,
                     ci_pauses={"workflows": {"sha": SOURCE["sha"], "reasons": ["No exact-head run"]}})
        with (patch.object(dep, "fetch_sources", return_value=(7, MERGE)),
              patch.object(dep, "checkout", return_value=False),
              patch.object(dep, "check_pr_ci") as check):
            dep.advance(self.db, self.api, batch, self.cwd, 700)
        self.assertEqual(batch["base"], MERGE)
        self.assertFalse(batch.get("ci_pauses"))
        self.assertEqual(batch["thread"], THREAD)
        self.assertIn("conflict", batch["notices"])
        check.assert_not_called()
        self.api.write.assert_not_called()

    def test_authentic_same_repo_pr_and_verified_bot_commits_are_required(self):
        pr = {
            "number": 136, "state": "open", "draft": False,
            "user": {"type": "Bot", "login": dep.BOT},
            "base": {"ref": "main", "repo": {"id": 7}},
            "head": {"ref": "dependabot/github_actions/bump", "sha": SOURCE["sha"], "repo": {"id": 7}},
        }
        commits = [{"sha": SOURCE["sha"], "author": {"login": dep.BOT},
                    "commit": {"verification": {"verified": True}}}]
        self.api.collection.side_effect = [[pr], commits]
        self.assertEqual(dep.verified_sources(self.api, 7), [SOURCE])
        commits[0]["author"]["login"] = "untrusted"
        self.api.collection.side_effect = [[pr], commits]
        self.assertEqual(dep.verified_sources(self.api, 7), [])
        pr["head"]["repo"]["id"] = 8
        self.assertIsNone(dep.source_head(pr, 7))

    def test_missing_and_failed_checks_block_and_green_head_merges_once(self):
        self.api.write.return_value = {"merged": True}
        with (patch.object(dep, "source_is_current", return_value=True),
              patch.object(dep, "checkout", return_value=True),
              patch.object(dep, "git_head", return_value=HEAD),
              patch.object(dep, "git", return_value=Mock(stdout="")),
              patch.object(dep, "capture_failure") as failure,
              patch.object(dep, "latest_run", side_effect=[
                  None, GREEN_RUN, dict(GREEN_RUN, conclusion="failure"), GREEN_RUN, GREEN_RUN, GREEN_RUN])):
            dep.advance(self.db, self.api, self.batch, self.cwd, 4000)
            self.assertIn("No exact-head run for ci.yml", self.batch["ci_pauses"]["workflows"]["reasons"][0])
            self.assertEqual(self.batch["notices"], {})
            self.api.write.assert_not_called()
            dep.advance(self.db, self.api, self.batch, self.cwd, 4010)
            failure.assert_called_once()
            self.api.write.assert_not_called()
            dep.advance(self.db, self.api, self.batch, self.cwd, 4020)
            self.api.write.assert_called_once_with("PUT", "pulls/999/merge", {"sha": HEAD, "merge_method": "merge"})
            self.pr.update(state="closed", merged=True, merge_commit_sha=MERGE, merged_at="2026-12-15T13:00:00Z")
            dep.advance(self.db, self.api, self.batch, self.cwd, 4030)
            self.assertEqual(self.batch["phase"], "monitoring")
            self.assertEqual(self.batch["merge_sha"], MERGE)
            self.assertEqual(self.api.write.call_count, 1)

    def test_changed_source_or_base_closes_the_stale_integration_pr(self):
        with patch.object(dep, "source_is_current", return_value=False):
            dep.advance(self.db, self.api, self.batch, self.cwd, 200)
        self.api.write.assert_called_once_with("PATCH", "pulls/999", {"state": "closed"})
        self.assertEqual(self.batch["phase"], "superseded")

    def test_publishes_app_owned_stack_once_for_an_unchanged_head(self):
        del self.batch["head"], self.batch["pr"]
        self.batch["phase"] = "staging"
        writer = Mock(token="publication-fixture-token")
        writer.write.return_value = self.pr
        self.scoped_client.return_value = writer
        with (patch.object(dep, "git_head", return_value=HEAD),
              patch.object(dep, "ancestor", return_value=True),
              patch.object(dep, "routine_diff", return_value=True),
              patch.object(dep, "git") as git):
            dep.publish_stack(self.db, self.api, self.batch, self.cwd, 200)
            dep.publish_stack(self.db, self.api, self.batch, self.cwd, 201)
        git.assert_called_once_with(self.cwd, "push", f"https://github.com/{self.api.repo}.git",
                                    f"{HEAD}:refs/heads/{self.batch['branch']}", token=writer.token)
        self.scoped_client.assert_called_once_with(self.api.repo, dep.STACK_PUBLISH)
        self.api.write.assert_not_called()
        method, path, payload = writer.write.call_args.args
        self.assertEqual((method, path), ("POST", "pulls"))
        self.assertIn(f"/pull/{SOURCE['number']}", payload["body"])
        self.assertEqual(self.batch["phase"], "checks")
        self.assertEqual(writer.write.call_count, 1)

    def test_ambiguous_task_creation_and_turn_are_reconciled(self):
        self.batch["notices"] = {}
        dep.notice(self.batch, "start", "Ready")
        (self.cwd / ".git").mkdir()
        app = Mock()
        app.call.side_effect = dep.RpcError("reply lost")
        with self.assertRaises(dep.RpcError):
            dep.deliver_notice(self.db, app, self.api, self.batch, self.cwd)
        self.assertTrue(self.batch["creating_thread"])
        self.assertEqual([call.args[0] for call in app.call.call_args_list], ["thread/start"])
        with closing(dep.ledger(self.db_path)) as restarted:
            batch = json.loads(restarted.execute("SELECT record FROM batches").fetchone()[0])
            app.call.reset_mock()
            app.find_thread.return_value = THREAD
            app.call.side_effect = [{"data": [THREAD]}, dep.RpcError("turn reply lost")]
            with self.assertRaises(dep.RpcError):
                dep.deliver_notice(restarted, app, self.api, batch, self.cwd)
            self.assertEqual([call.args[0] for call in app.call.call_args_list], ["thread/loaded/list", "turn/start"])
            prompt = batch["notices"]["start"]["prompt"]
            app.call.reset_mock()
            app.call.side_effect = None
            app.call.return_value = {"thread": {"turns": [{"items": [
                {"type": "userMessage", "content": [{"type": "text", "text": prompt}]},
            ]}]}}
            dep.deliver_notice(restarted, app, self.api, batch, self.cwd)
            self.assertEqual(batch["thread"], THREAD)
            self.assertEqual(batch["notices"]["start"]["state"], "sent")
            self.assertEqual([call.args[0] for call in app.call.call_args_list], ["thread/read"])

    def test_deployment_failure_uses_verify_lineage_and_the_original_task(self):
        self.api.repo = dep.NUREVOLUTION
        self.batch.update(phase="monitoring", thread=THREAD, merge_sha=MERGE, merged_at="2026-12-15T13:00:00Z")
        dep.notice(self.batch, "start", "Ready")
        self.batch["notices"]["start"]["state"] = "sent"
        (self.cwd / ".git").mkdir()
        failed = dict(GREEN_RUN, id=7, run_attempt=2, conclusion="failure")
        self.api.collection.side_effect = lambda path, key: iter(
            [{"name": "publish", "conclusion": "success"}] if "/5/attempts/" in path else [])
        with (patch.object(dep, "check_runs", return_value={"verify.yml": GREEN_RUN, "codeql.yml": GREEN_RUN}),
              patch.object(dep, "latest_run", return_value=failed) as latest):
            dep.monitor(self.api, self.batch, self.cwd, 200)
            dep.monitor(self.api, self.batch, self.cwd, 201)
        self.assertEqual(self.batch["phase"], "monitoring")
        self.assertEqual(list(self.batch["notices"]), ["start", "run-7-2"])
        self.assertEqual(latest.call_args.kwargs["title"], f"Deploy Verify 5/1 at {MERGE}")
        self.assertNotIn("sha", latest.call_args.kwargs)
        app = Mock()
        app.call.side_effect = [{"thread": {"turns": []}}, {"data": [THREAD]}, {"turn": {"id": "repair"}}]
        dep.deliver_notice(self.db, app, self.api, self.batch, self.cwd)
        self.assertEqual(app.call.call_args.args[0], "turn/start")
        self.assertEqual(app.call.call_args.args[1]["threadId"], THREAD)
        self.assertIn("/actions/runs/7/attempts/2", app.call.call_args.args[1]["input"][0]["text"])

    def test_oversized_job_log_does_not_block_post_merge_failure_reporting(self):
        self.batch.update(phase="monitoring", merge_sha=MERGE)
        (self.cwd / ".git").mkdir()
        run = dict(GREEN_RUN, id=7, run_attempt=2, conclusion="failure")
        self.api.collection.side_effect = None
        self.api.collection.return_value = [{"id": 101, "conclusion": "failure"}, {"id": 102, "conclusion": "failure"}]
        self.api.get.side_effect = [dep.InvalidRequest("artifact exceeds size limit"), b"Other job diagnostic"]

        dep.capture_failure(self.api, self.batch, self.cwd, run)
        dep.capture_failure(self.api, self.batch, self.cwd, run)

        self.assertTrue(self.batch["postmerge_failure"])
        self.assertIn("/actions/runs/7/attempts/2", self.batch["notices"]["run-7-2"]["message"])
        report = (self.cwd / ".git/batch-reports/run-7-2.log").read_text()
        self.assertEqual(report, "Logs unavailable for job 101.\nOther job diagnostic\n")
        self.assertEqual(self.api.get.call_count, 2)

    def test_cancelled_deployment_holds_without_waking_repair_task(self):
        self.api.repo = dep.NUREVOLUTION
        self.batch.update(phase="monitoring", merge_sha=MERGE, merged_at="2026-12-15T13:00:00Z")
        self.api.collection.side_effect = lambda *args: iter([{"name": "publish", "conclusion": "success"}])
        with (patch.object(dep, "check_runs", return_value={"verify.yml": GREEN_RUN, "codeql.yml": GREEN_RUN}),
              patch.object(dep, "latest_run", return_value=dict(GREEN_RUN, conclusion="cancelled")) as run,
              patch.object(dep, "capture_failure") as repair):
            self.assertFalse(dep.monitor(self.api, self.batch, self.cwd, 200))
            self.assertIn("deployment", self.batch["ci_pauses"])
            self.assertEqual(self.batch["notices"], {})
            run.return_value = GREEN_RUN
            self.assertTrue(dep.monitor(self.api, self.batch, self.cwd, 201))
            self.assertFalse(self.batch["ci_pauses"])
            repair.assert_not_called()

    def test_post_merge_repair_on_task_branch_opens_one_ready_pr(self):
        self.batch.update(phase="monitoring", postmerge_failure=True, merge_sha=MERGE)
        self.api.write.side_effect = lambda method, path, data: {
            **self.pr, "number": 1000, "draft": data["draft"],
            "head": {**self.pr["head"], "sha": HEAD, "ref": data["head"]},
        }
        local_branch = "refs/heads/follow-up/fixture-webkit-copy"
        remote = f"https://github.com/{self.api.repo}.git"
        with patch.object(dep, "git", side_effect=[
            Mock(), Mock(stdout=MERGE), Mock(stdout="", returncode=1),
            Mock(stdout=local_branch + "\n", returncode=0), Mock(stdout=HEAD, returncode=0),
            Mock(returncode=0), Mock(),
        ]) as git:
            dep.review_followup(self.api, self.batch, self.cwd)
            dep.review_followup(self.api, self.batch, self.cwd)
        method, path, payload = self.api.write.call_args.args
        self.assertEqual((method, path), ("POST", "pulls"))
        self.assertFalse(payload["draft"])
        self.assertEqual(self.api.write.call_count, 1)
        git.assert_any_call(self.cwd, "rev-parse", "--verify", local_branch, check=False)
        git.assert_called_with(self.cwd, "push", remote, f"{HEAD}:refs/heads/deps/repair-fixture", token=self.api.token)
        self.assertEqual(self.batch["followup_pr"], 1000)
        self.assertTrue(self.batch["followup_ready"])

    def test_legacy_draft_is_marked_ready_without_creating_another_pr(self):
        self.batch.update(phase="monitoring", postmerge_failure=True, merge_sha=MERGE, followup_pr=1000)
        self.api.get_object.return_value = {
            **self.pr, "number": 1000, "draft": True, "node_id": "PR_fixture",
            "head": {**self.pr["head"], "ref": "deps/repair-fixture"},
        }
        with patch.object(dep, "GitHub") as github, patch.object(dep, "git") as git:
            github.return_value.write.return_value = {
                "data": {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": False}}},
            }
            dep.review_followup(self.api, self.batch, self.cwd)
            dep.review_followup(self.api, self.batch, self.cwd)
        github.assert_called_once_with(None, self.api.token)
        method, path, payload = github.return_value.write.call_args.args
        self.assertEqual((method, path), ("POST", "graphql"))
        self.assertEqual(payload["variables"], {"id": "PR_fixture"})
        git.assert_not_called()
        self.api.write.assert_not_called()
        self.assertTrue(self.batch["followup_ready"])

    def test_green_rerun_still_publishes_a_committed_followup(self):
        self.batch.update(phase="monitoring", postmerge_failure=True, merge_sha=MERGE, merge_fetched=True)
        with (patch.object(dep, "monitor", return_value=True),
              patch.object(dep, "review_followup") as publish):
            dep.advance(self.db, self.api, self.batch, self.cwd, 200)
        publish.assert_called_once_with(self.api, self.batch, self.cwd)
        self.assertEqual(self.batch["phase"], "complete")

    def merged_followup(self):
        self.api.repo = dep.NUREVOLUTION
        self.batch.update(phase="monitoring", postmerge_failure=True, merge_sha=MERGE,
                          merged_at="2026-12-15T13:00:00Z", merge_fetched=True,
                          followup_pr=1000, followup_ready=True)
        repair_sha = "e" * 40
        main_sha = "f" * 40
        pr = {
            **self.pr, "number": 1000, "state": "closed", "merged": True,
            "merge_commit_sha": repair_sha, "merged_at": "2026-12-15T14:00:00Z",
            "head": {"ref": "deps/repair-fixture", "repo": {"full_name": self.api.repo}},
            "base": {"ref": "main", "repo": {"full_name": self.api.repo}},
        }
        responses = {
            "pulls/1000": pr,
            "git/ref/heads/main": {"object": {"sha": main_sha}},
            dep.query(f"compare/{MERGE}...{repair_sha}", per_page=1, page=2): {"status": "ahead"},
            dep.query(f"compare/{repair_sha}...{main_sha}", per_page=1, page=2): {"status": "ahead"},
        }
        self.api.get_object.side_effect = responses.__getitem__
        return repair_sha, main_sha, responses

    def test_merged_repair_requires_its_own_verify_and_deployment_before_releasing_batch(self):
        repair_sha, _, _ = self.merged_followup()
        self.api.collection.side_effect = lambda *args: iter([{"name": "publish", "conclusion": "success"}])
        failed_deploy = dict(GREEN_RUN, id=6, conclusion="failure")
        with (patch.object(dep, "latest_run", side_effect=[
                  GREEN_RUN, GREEN_RUN, failed_deploy, GREEN_RUN, GREEN_RUN, GREEN_RUN]) as run,
              patch.object(dep, "capture_failure") as failure):
            dep.advance(self.db, self.api, self.batch, self.cwd, 200)
            self.assertEqual(self.batch["phase"], "monitoring")
            self.assertEqual(self.batch["merge_sha"], MERGE)
            self.assertEqual(self.batch["followup_merge_sha"], repair_sha)
            failure.assert_called_once_with(self.api, self.batch, self.cwd, failed_deploy)
            dep.save(self.db, self.batch)
            with closing(dep.ledger(self.db_path)) as restarted:
                saved = json.loads(restarted.execute("SELECT record FROM batches").fetchone()[0])
                dep.advance(restarted, self.api, saved, self.cwd, 201)
            self.assertEqual(saved["phase"], "complete")
            self.assertIn(repair_sha, saved["notices"]["complete"]["message"])
            run.assert_any_call(self.api, "verify.yml", "push", "main", sha=repair_sha)
            run.assert_called_with(self.api, "deploy.yml", "workflow_run", "main",
                                   title=f"Deploy Verify 5/1 at {repair_sha}", after="2026-12-15T14:00:00Z")
            self.api.write.assert_not_called()

    def test_unmerged_repair_still_monitors_the_original_merge(self):
        _, _, responses = self.merged_followup()
        responses["pulls/1000"].update(state="open", merged=False)
        with patch.object(dep, "check_runs", return_value={"verify.yml": None, "codeql.yml": GREEN_RUN}) as checks:
            dep.advance(self.db, self.api, self.batch, self.cwd, 200)
        self.assertEqual(self.batch["phase"], "monitoring")
        self.assertNotIn("followup_merge_sha", self.batch)
        checks.assert_called_once_with(self.api, self.batch, self.cwd, dep.WORKFLOWS[self.api.repo][1],
                                       event="push", branch="main", sha=MERGE, now=200, report=True)

    def test_repair_outside_main_never_releases_batch(self):
        repair_sha, main_sha, responses = self.merged_followup()
        responses[dep.query(f"compare/{repair_sha}...{main_sha}", per_page=1, page=2)] = {"status": "diverged"}
        with patch.object(dep, "monitor") as monitor, self.assertRaises(dep.InvalidRequest):
            dep.advance(self.db, self.api, self.batch, self.cwd, 200)
        monitor.assert_not_called()
        self.assertEqual(self.batch["phase"], "monitoring")
        self.assertNotIn("followup_merge_sha", self.batch)

    def test_terminal_batch_does_not_wake_archived_thread(self):
        self.batch.update(phase="complete", thread=THREAD)
        dep.notice(self.batch, "complete", "Finished")
        (self.cwd / ".git").mkdir()
        app = Mock()
        app.call.return_value = {"data": [{"id": THREAD}]}
        dep.deliver_notice(self.db, app, self.api, self.batch, self.cwd)
        dep.deliver_notice(self.db, app, self.api, self.batch, self.cwd)
        app.call.assert_called_once_with("thread/list", {"cwd": str(self.cwd), "archived": True, "limit": 100})
        self.assertEqual(self.batch["notices"]["complete"]["state"], "sent")
        self.assertEqual(self.batch["notices"]["complete"]["delivery"], "skipped_archived")


class HistoryTests(unittest.TestCase):
    def test_workflow_ref_and_package_versions_keep_source_ancestry(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        remote = root / "upstream"
        remote.mkdir()
        dep.git(remote, "init", "-b", "main")
        path = remote / ".github/workflows/codeql.yml"
        path.parent.mkdir(parents=True)
        path.write_text(f"steps:\n  - uses: github/codeql-action/init@{BASE} # v4.1.0\n")
        package = remote / "package.json"
        package.write_text(json.dumps({"dependencies": {"astro": "^5.0.0"}, "scripts": {"build": "astro build"}}))
        dep.git(remote, "add", ".")
        dep.git(remote, "commit", "-m", "Base")
        base = dep.git_head(remote)
        dep.git(remote, "checkout", "-b", "actions")
        path.write_text(f"steps:\n  - uses: github/codeql-action/init@{HEAD} # v4.1.1\n")
        dep.git(remote, "commit", "-am", "Update action SHA")
        actions_head = dep.git_head(remote)
        dep.git(remote, "checkout", "-b", "packages", base)
        package.write_text(json.dumps({"dependencies": {"astro": "^5.0.1"}, "scripts": {"build": "astro build"}}))
        dep.git(remote, "commit", "-am", "Update package version")
        package_head = dep.git_head(remote)
        stack = root / "stack"
        batch = {"branch": "deps/test", "base": base,
                 "sources": [{"number": 136, "sha": actions_head}, {"number": 137, "sha": package_head}]}
        api = Mock(repo="treyturner/treyturner.info-astro", token=None)
        real_git = dep.git

        def fixture_git(path, *args, **kwargs):
            return real_git(path, *(str(remote) if arg.startswith("https://github.com/") else arg for arg in args), **kwargs)

        direct = root / "direct"
        single = {"direct": True, "branch": "dependabot/actions", "base": base,
                  "sources": [{"number": 136, "sha": actions_head}]}
        with patch.object(dep, "git", side_effect=fixture_git):
            self.assertTrue(dep.checkout(api, single, direct))
            self.assertEqual(dep.git_head(direct), actions_head)
            single["base"] = package_head
            self.assertTrue(dep.checkout(api, single, direct))
            self.assertTrue(dep.checkout(api, batch, stack))
            self.assertTrue(dep.checkout(api, batch, stack))
        self.assertTrue(dep.ancestor(direct, actions_head))
        self.assertTrue(dep.ancestor(direct, package_head))
        self.assertTrue(dep.routine_diff(direct, package_head))
        self.assertTrue(dep.ancestor(stack, actions_head))
        self.assertTrue(dep.ancestor(stack, package_head))
        self.assertTrue(dep.routine_diff(stack, base))

        with (stack / ".github/workflows/codeql.yml").open("a") as output:
            output.write("permissions: write-all\n")
        dep.git(stack, "commit", "-am", "Broader workflow change")
        self.assertFalse(dep.routine_diff(stack, base))

    def test_conflicting_bumps_leave_a_reviewable_in_progress_merge(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        remote = root / "upstream"
        remote.mkdir()
        dep.git(remote, "init", "-b", "main")
        lockfile = "plugins/nohirescd/uv.lock"
        path = remote / lockfile
        path.parent.mkdir(parents=True)
        path.write_text('version = "1"\n')
        dep.git(remote, "add", ".")
        dep.git(remote, "commit", "-m", "Base")
        base = dep.git_head(remote)
        sources = []
        for number in (58, 59):
            dep.git(remote, "checkout", "-b", f"bump-{number}", base)
            path.write_text(f'version = "{number}"\n')
            dep.git(remote, "commit", "-am", "Update lock")
            sources.append({"number": number, "sha": dep.git_head(remote)})
        stack = root / "stack"
        batch = {"branch": "deps/test", "base": base, "sources": sources}
        api = Mock(repo="treyturner/beets-plugins", token=None)
        real_git = dep.git

        def fixture_git(path, *args, **kwargs):
            return real_git(path, *(str(remote) if arg.startswith("https://github.com/") else arg for arg in args), **kwargs)

        with patch.object(dep, "git", side_effect=fixture_git):
            self.assertFalse(dep.checkout(api, batch, stack))
            self.assertTrue(dep.git(stack, "ls-files", "-u").stdout)
            self.assertFalse(dep.checkout(api, batch, stack))
            (stack / lockfile).write_text('version = "59"\n')
            dep.git(stack, "add", lockfile)
            dep.git(stack, "commit", "-m", "Resolve lockfile merge")
            self.assertTrue(dep.checkout(api, batch, stack))
        self.assertTrue(all(dep.ancestor(stack, source["sha"]) for source in sources))
        self.assertTrue(dep.routine_diff(stack, base))
