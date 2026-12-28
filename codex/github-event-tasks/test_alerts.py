import base64
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import alert_graph as graph
import alert_repair
import alerts
import dependabot as dep
import poll
from poll import GitHubError, InvalidRequest

BASE = "a" * 40
HEAD = "b" * 40
MERGE = "c" * 40
REPO = "owner/project"
PACKAGE = {"ecosystem": "npm", "name": "qs"}


def item(number=1, expression=">= 6.7.0, <= 6.14.1"):
    return {"number": number, "state": "open",
            "dependency": {"manifest_path": graph.NPM, "package": PACKAGE},
            "security_advisory": {"ghsa_id": "GHSA-example"},
            "security_vulnerability": {"package": PACKAGE, "vulnerable_version_range": expression,
                                       "first_patched_version": {"identifier": "6.14.2"}}}


def lock(version):
    return json.dumps({"lockfileVersion": 1, "dependencies": {"qs": {"version": version}}}) + "\n"


def plan():
    return dict(id="fixture", repo_id=7, target="master", base=BASE, sources={}, path=graph.NPM,
                lock=lock("6.7.0"), manifest='{"dependencies":{"qs":"^6.7.0"}}', workspace=None,
                targets=["qs"], alerts=[graph.advisory(item())], covered=[], reserved=[])


def pr():
    repository = {"id": 7, "full_name": REPO}
    return {"number": 8, "state": "open", "body": "<!-- alert-repair:fixture -->",
            "head": {"repo": repository, "ref": "deps/security-fixture", "sha": HEAD},
            "base": {"repo": repository, "ref": "master"}}


class GraphTests(unittest.TestCase):
    def test_cursor_only_and_repeated_cursor(self):
        api = Mock()
        link = '<https://example.invalid/ignored?after=abc%3D>; rel="next"'
        api.request.side_effect = [(b'[{"number":1}]', 200, link), (b'[]', 200, "")]
        self.assertEqual(list(graph.alerts(api)), [{"number": 1}])
        api.request.assert_called_with("dependabot/alerts?state=open&per_page=100&after=abc%3D")
        api.request.side_effect = [(b'[]', 200, link)] * 2
        with self.assertRaises(InvalidRequest):
            list(graph.alerts(api))

    def test_npm_copies_aliases_and_multiple_ranges(self):
        records = [graph.advisory(item()), graph.advisory(item(2, "< 6.7.3"))]
        before = graph.graph(graph.NPM, lock("6.7.0"))
        partial = graph.graph(graph.NPM, lock("6.11.0"))
        self.assertEqual(graph.improvements(records, before, partial), [2])
        for version in (2, 3):
            packages = {"": {}, "node_modules/qs": {"version": "6.14.2"},
                        "node_modules/parent/node_modules/alias": {"name": "qs", "version": "6.14.1"}}
            result = graph.graph(graph.NPM, json.dumps({"lockfileVersion": version, "packages": packages}))
            self.assertEqual(graph.affected(records, result), {1})
        nested = json.loads(lock("6.14.2"))
        nested["dependencies"]["qs"]["dependencies"] = {"qs": {"version": "6.7.0"}}
        self.assertEqual(graph.affected(records, graph.graph(graph.NPM, json.dumps(nested))), {1, 2})
        with self.assertRaises(InvalidRequest):
            graph.improvements(records, before, {})

    def test_pnpm_multidocument_and_prerelease(self):
        def doc(key):
            return f"""---
lockfileVersion: '9.0'
importers: {{.: {{}}}}
packages:
  '{key}': {{resolution: {{integrity: sha512-example}}}}
snapshots:
  '{key}(vue@3.5.48)': {{}}
"""
        versions = graph.graph(graph.PNPM, doc("pnpm@12.3.4") + doc("@vitest/mocker@4.1.11"))
        self.assertTrue(graph.vulnerable(next(iter(versions["@vitest/mocker"])), ">= 2.1.0-beta.7, < 4.1.12"))
        with self.assertRaises(InvalidRequest):
            graph.graph(graph.PNPM, doc("pnpm@12.3.4") + "packages: {}\n")
        with self.assertRaises(ValueError):
            graph.advisory(item(expression="< 2.0.0 || >= 5"))

    def test_rejects_unknown_sources_and_non_registry_specs(self):
        with self.assertRaises(InvalidRequest):
            graph.graph(graph.NPM, lock("git+https://example.invalid"))
        with self.assertRaises(InvalidRequest):
            alert_repair.validate_manifest({"dependencies": {"qs": "file:../outside"}})
        with self.assertRaises(InvalidRequest), patch.object(alert_repair, "resolve", return_value=lock("6.11.0")):
            alert_repair.candidate(plan())


class RuntimeTests(unittest.TestCase):
    def test_resolver_uses_configured_mise_node_without_global_alias(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        install = home / ".local/share/mise/installs/node"
        popen = subprocess.Popen

        def lookup(command, **kwargs):
            self.assertEqual(command, expected)
            self.assertEqual(kwargs["cwd"], "/")
            self.assertEqual(kwargs["env"], {"HOME": str(home), "PATH": os.defpath, "MISE_OFFLINE": "1"})
            return subprocess.CompletedProcess(command, 0, stdout=f"{binaries}/node\n")

        for engine, version in ((None, "26.13.1"), (">=22", "26.13.1"), ("24.21.0", "24.21.0")):
            with self.subTest(engine=engine), patch.object(alert_repair, "HOME", home):
                expected = ["/usr/bin/mise", "which", "node"]
                if engine == "24.21.0":
                    expected.extend(["--tool", "node@24.21.0"])
                binaries = install / version / "bin"
                binaries.mkdir(parents=True, exist_ok=True)
                for tool in ("node", "npm"):
                    executable = binaries / tool
                    executable.write_text("#!/bin/sh\nexit 0\n")
                    executable.chmod(0o700)
                manifest = {"engines": {"node": engine}} if engine else {}
                with (patch.object(subprocess, "run", side_effect=lookup),
                      patch.object(subprocess, "Popen", wraps=popen) as spawn):
                    alert_repair.resolve(graph.NPM, json.dumps(manifest), lock("6.7.0"), None, ["qs"])
                self.assertEqual(spawn.call_args.args[0][0], str(binaries / "npm"))
                self.assertFalse((install / "global").exists())

    def test_unavailable_exact_pin_does_not_fall_back(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stdout="")) as run:
            with self.assertRaises(alert_repair.ResolverUnavailable):
                alert_repair.node_binaries({"engines": {"node": "24.20.99"}})
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-2:], ["--tool", "node@24.20.99"])


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(repo=REPO)
        self.api.collection.return_value = []
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.batch = dict(plan(), phase="publishing", head=HEAD, branch="deps/security-fixture",
                          improved=[1], notices={}, security=True)
        self.db = self.enterContext(closing(dep.ledger(self.root / "db")))

    def test_cli_alert_only_and_dual_subscription(self):
        for repo, extra in ((REPO, ""), (dep.NUREVOLUTION, " StackDependabotUpdates")):
            encoded = base64.b64encode(f"{repo} {alerts.EVENT}{extra}".encode()).decode()
            with (patch.dict(os.environ, GITHUB_EVENT_SUBSCRIPTIONS_B64=encoded),
                  patch("sys.argv", ["dependabot.py", "--dry-run", "--resolve"]),
                  patch.object(alerts, "preview") as preview, patch.object(dep, "service_alerts") as service,
                  patch.object(dep, "scoped_client"), patch.object(dep, "fetch_sources", return_value=(7, BASE)),
                  patch.object(dep, "verified_sources", return_value=[])):
                dep.main()
                preview.assert_called_once_with(repo, bool(extra), True)
                service.assert_not_called()

    def test_standalone_old_pr_only_reserves_actually_fixed_ranges(self):
        self.api.get_object.return_value = {"id": 7, "default_branch": "master", "archived": False}
        with (patch.object(alerts, "open_sources", return_value={"6": HEAD}),
              patch.object(alerts, "alerts", return_value=[item(), item(2, "< 6.7.3")]),
              patch.object(alerts, "default_head", return_value=BASE),
              patch.object(dep, "github_ancestor", return_value=True),
              patch.object(alerts, "content", side_effect=[lock("6.7.0"), lock("6.11.0"), "{}"])):
            self.assertIsNone(alerts.discover(self.api, True))
            result = alerts.discover(self.api, False)
            self.assertEqual(result["covered"], [2])
            self.assertEqual(result["targets"], ["qs"])

    def test_clean_checkout_single_lock_commit(self):
        checkout = self.root / "work"
        checkout.mkdir()
        dep.git(checkout, "init", "-b", "master")
        (checkout / graph.NPM).write_text(lock("6.7.0"))
        dep.git(checkout, "add", graph.NPM)
        dep.git(checkout, "commit", "-m", "base")
        self.batch.update(base=dep.git_head(checkout))
        with patch.object(alert_repair, "resolve", return_value=lock("6.14.2")):
            alerts.prepare(self.api, self.batch, plan(), checkout)
        self.assertEqual(self.batch["improved"], [1])
        self.assertEqual(dep.git_head(checkout), self.batch["head"])

    def test_lost_create_response_reconciles_after_restart_without_second_push(self):
        writer = poll.GitHub(REPO, "fixture-publisher")
        writer.opener = Mock()
        writer.opener.open.side_effect = OSError("connection lost")
        with (patch.object(alerts, "client", return_value=writer), patch.object(alerts, "discover", return_value=plan()),
              patch.object(alerts, "default_head", return_value=BASE),
              patch.object(dep, "git", return_value=Mock(stdout="")) as git):
            with self.assertRaises(GitHubError):
                alerts.publish(self.db, self.api, self.batch, self.root, False)
            with closing(dep.ledger(self.root / "db")) as restarted:
                record = json.loads(restarted.execute("SELECT record FROM batches").fetchone()[0])
                self.assertTrue(record["creating_pr"])
                with self.assertRaises(InvalidRequest):
                    alerts.publish(restarted, self.api, record, self.root, False)
                self.api.collection.return_value = [pr()]
                self.api.get_object.return_value = pr()
                alerts.publish(restarted, self.api, record, self.root, False)
            self.assertEqual(record["pr"], 8)
            writer.opener.open.assert_called_once()
            self.assertEqual(sum(call.args[1] == "push" for call in git.call_args_list), 1)

    def test_deadline_before_pr_dispatch_keeps_publication_eligible(self):
        with patch.object(poll.time, "monotonic", return_value=100) as clock:
            self.check_unsent_pr_retries(poll.time_budget(1), lambda: setattr(clock, "return_value", 102),
                                         poll.PollDeadline)

    def test_late_credential_cooldown_keeps_publication_eligible(self):
        self.enterContext(patch.object(poll, "HOME", self.root))
        credential = poll.credential_key("fixture-publisher")

        def limited():
            # Simulate another worker setting the cooldown after the push and
            # final GitHub head check, before the POST enters the transport.
            path = poll.pause_file().with_name("schedule.sqlite3")
            with closing(poll.sqlite3.connect(path)) as scheduler:
                scheduler.execute("INSERT INTO cooldowns VALUES (?, ?)", (credential, 1120))
                scheduler.commit()

        with patch.object(poll.time, "time", return_value=1000) as clock:
            self.check_unsent_pr_retries(poll.scheduled_pass("dependabot"), limited, GitHubError,
                                         resume=lambda: setattr(clock, "return_value", 1120))

    def check_unsent_pr_retries(self, first_pass, stop, error, *, resume=lambda: None):
        writer = poll.GitHub(REPO, "fixture-publisher")
        writer.opener = Mock()
        reply = io.BytesIO(json.dumps(pr()).encode())
        reply.status = 201
        reply.headers = {}
        writer.opener.open.return_value = reply
        dep.save(self.db, self.batch)
        ref = f"refs/heads/{self.batch['branch']}"

        def final_head(*args):
            stop()
            return BASE

        with (patch.object(poll, "HOME", self.root),
              patch.object(alerts, "client", return_value=writer), patch.object(alerts, "discover", return_value=plan()),
              patch.object(alerts, "default_head", side_effect=final_head) as default_head,
              patch.object(dep, "git", side_effect=[Mock(stdout=""), Mock(), Mock(stdout=f"{HEAD}\t{ref}")]) as git):
            with first_pass, self.assertRaises(error):
                alerts.publish(self.db, self.api, self.batch, self.root, False)
            writer.opener.open.assert_not_called()
            resume()
            default_head.side_effect = None
            default_head.return_value = BASE
            with closing(dep.ledger(self.root / "db")) as restarted, poll.scheduled_pass("dependabot"):
                record = json.loads(restarted.execute("SELECT record FROM batches").fetchone()[0])
                self.assertNotIn("creating_pr", record)
                self.assertEqual(record["phase"], "publishing")
                alerts.publish(restarted, self.api, record, self.root, False)
                self.assertEqual((record["pr"], record["phase"]), (8, "review"))
            writer.opener.open.assert_called_once()
            self.assertEqual(writer.opener.open.call_args.args[0].get_method(), "POST")
            self.assertEqual(sum(call.args[1] == "push" for call in git.call_args_list), 1)

    def test_race_and_manual_head_change(self):
        with patch.object(alerts, "discover", return_value=dict(plan(), base=MERGE)), patch.object(dep, "git") as git:
            alerts.publish(self.db, self.api, self.batch, self.root, False)
            git.assert_not_called()
        changed = pr()
        changed["head"]["sha"] = MERGE
        with self.assertRaises(InvalidRequest):
            alerts.check_identity(self.api, self.batch, changed)

    def test_no_ci_and_dismissal_never_confirm_success(self):
        self.batch["pr"] = 8
        merged = dict(pr(), state="closed", merged=True, merge_commit_sha=MERGE, merged_at="2026-12-23T00:00:00Z")
        with (patch.object(alerts, "alerts", return_value=[]),
              patch.object(alerts, "content", side_effect=[lock("6.7.0"), lock("6.14.2")] * 2)):
            self.api.get_object.side_effect = [merged, dict(item(), state="dismissed"), merged, dict(item(), state="fixed")]
            alerts.observe(self.api, self.batch, self.root)
            self.assertEqual(self.batch["verification"][1], {"1": "dismissed"})
            self.assertEqual(self.batch["phase"], "verifying")
            alerts.observe(self.api, self.batch, self.root)
            self.assertEqual(self.batch["phase"], "manual")
        self.api.write.assert_not_called()

    def test_active_stack_and_security_pr_exclude_each_other(self):
        state = self.root / dep.DEPENDABOT_EVENT
        state.mkdir()
        with closing(dep.ledger(state / "batches.sqlite3")) as db:
            dep.save(db, {"id": "busy", "phase": "checks"})
        with patch.object(alerts, "client", return_value=self.api), patch.object(alerts, "discover") as discover:
            dep.service_alerts(REPO, None, state, True)
            discover.assert_not_called()
        with closing(dep.ledger(state / "batches.sqlite3")) as db:
            db.execute("DELETE FROM batches")
            db.commit()
        with closing(dep.ledger(self.root / alerts.EVENT / "alerts.sqlite3")) as db:
            dep.save(db, self.batch)
        with patch.object(dep, "fetch_sources") as fetch:
            dep.service_repo(self.api, None, state, 0, coordinate_alerts=True)
            fetch.assert_not_called()

    def test_only_verified_unmerged_closure_releases_a_changed_head(self):
        self.batch.update(phase="review", pr=8)
        self.check_verified_unmerged_closure()

    def test_lost_publication_recovers_verified_unmerged_closure(self):
        self.batch["creating_pr"] = True
        # The list has the tracked branch but can lag the PR detail.
        self.api.collection.return_value = [pr()]
        self.check_verified_unmerged_closure()
        self.api.get_object.assert_called_with("pulls/8")

    def check_verified_unmerged_closure(self):
        state = self.root / dep.DEPENDABOT_EVENT
        alert_state = self.root / alerts.EVENT
        alert_state.mkdir()
        dep.notice(self.batch, "review", "Pending review")
        self.enterContext(patch.object(dep, "HOME", self.root))
        worktree = dep.batch_checkout(self.api.repo, self.batch)
        worktree.mkdir(parents=True)
        local_edit = worktree / "local-edit"
        local_edit.write_text("maintainer's work")
        with closing(dep.ledger(alert_state / "alerts.sqlite3")) as db:
            dep.save(db, self.batch)
        changed = pr()
        changed["head"]["sha"] = MERGE
        closed = dict(changed, state="closed", merged=False)
        with (patch.object(alerts, "client", return_value=self.api),
              patch.object(alerts, "app_server") as connect,
              patch.object(alerts, "observe_ci") as ci,
              patch.object(dep, "fetch_sources", return_value=(7, BASE)) as fetch,
              patch.object(dep, "verified_sources", return_value=[])):
            for unverified in (changed, dict(closed, merged=True), dict(closed, merged=None),
                               dict(closed, number=9), dict(closed, body="unrelated PR")):
                self.api.get_object.return_value = unverified
                dep.service_alerts(self.api.repo, None, state, True)
                self.assertTrue(alerts.pending(alert_state))
                dep.service_repo(self.api, None, state, 0, coordinate_alerts=True)
                fetch.assert_not_called()
            self.api.get_object.return_value = closed
            dep.service_alerts(self.api.repo, None, state, True)
            self.assertFalse(alerts.pending(alert_state))
            dep.service_repo(self.api, None, state, 0, coordinate_alerts=True)
            fetch.assert_called_once_with(self.api)
            connect.assert_not_called()
            ci.assert_not_called()
        self.api.write.assert_not_called()
        self.assertEqual(local_edit.read_text(), "maintainer's work")

    def test_real_entry_point_replay_tracks_one_pr_and_one_notice(self):
        # Exercise the live CLI routing and durable ledger while keeping writes local.
        encoded = base64.b64encode(f"{REPO} {alerts.EVENT}".encode()).decode()
        writer = Mock()
        writer.write.return_value = pr()
        self.api.get_object.return_value = pr()
        app = Mock()
        app.call.side_effect = [{"thread": {"id": "01a268b6-29c7-7ff0-8991-c20be7d87675"}}, {"data": []}, {}, {}, {}]

        def prepared(api, batch, snapshot, worktree):
            (worktree / ".git").mkdir(parents=True)
            batch.update(head=HEAD, improved=[1], phase="publishing")

        def scoped(repo, perms):
            return writer if perms == poll.ALERT_PUBLISH else self.api

        with (patch.dict(os.environ, GITHUB_EVENT_SUBSCRIPTIONS_B64=encoded),
              patch("sys.argv", ["dependabot.py"]), patch.object(Path, "is_socket", return_value=True),
              patch.object(dep, "HOME", self.root), patch.object(poll, "HOME", self.root),
              patch.object(dep, "polling_paused", return_value=False),
              patch.object(alerts, "client", side_effect=scoped), patch.object(alerts, "discover", return_value=plan()),
              patch.object(alerts, "prepare", side_effect=prepared), patch.object(alerts, "default_head", return_value=BASE),
              patch.object(dep, "git", return_value=Mock(stdout="")), patch.object(poll, "unix_connect"),
              patch.object(poll, "AppServer", return_value=app)):
            dep.main()
            dep.main()
        self.assertEqual(writer.write.call_count, 1)
        methods = [call.args[0] for call in app.call.call_args_list]
        self.assertEqual(methods.count("thread/start"), 1)
        self.assertEqual(methods.count("turn/start"), 1)
        turn = next(call.args[1] for call in app.call.call_args_list if call.args[0] == "turn/start")
        self.assertFalse(turn["sandboxPolicy"]["networkAccess"])
        self.assertIn("Do not change files", turn["input"][0]["text"])

    def test_ci_evidence_is_bound_to_event_sha_and_repository(self):
        run = {"workflow_id": 5, "id": 2, "run_attempt": 1, "head_sha": HEAD, "event": "push",
               "head_branch": "master", "head_repository": {"full_name": REPO}, "conclusion": "success"}
        self.api.collection.return_value = [dict(run, head_sha=BASE), dict(run, event="pull_request")]
        self.assertFalse(alerts.observe_ci(self.api, self.batch, "push", "master", HEAD))
        self.api.collection.return_value = [dict(run, conclusion="cancelled")]
        self.assertFalse(alerts.observe_ci(self.api, self.batch, "push", "master", HEAD))
        self.assertFalse(self.batch["notices"])
        self.api.collection.return_value = [dict(run, conclusion="failure")]
        for _ in range(2):
            self.assertFalse(alerts.observe_ci(self.api, self.batch, "push", "master", HEAD))
        self.assertEqual(len(self.batch["notices"]), 1)
