import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from semantic_version import Version

import alert_plan as plan
import alert_review
from alert_graph import NPM, PNPM
from alert_paths import lock_paths, trace_alerts
from poll import InvalidRequest


BASE = "a" * 40
MANIFEST = '{"devDependencies": {"runner" : "1.0.0", "cover": "1.0.0", "unrelated": "1.0.0"}, "private": true}'
ALERT = {"number": 9, "ghsa": "GHSA-fixture", "name": "leaf", "path": NPM, "range": "<1.0.2", "patched": "1.0.2"}


def npm_lock(runner="1.0.0", cover="1.0.0", leaf="1.0.1", nested="1.0.1"):
    return json.dumps({"lockfileVersion": 3, "packages": {
        "": {"devDependencies": {"runner": runner, "cover": cover, "unrelated": "1.0.0"}},
        "node_modules/runner": {"version": runner, "dependencies": {"leaf": "^1.0.0"}},
        "node_modules/runner/node_modules/leaf": {"version": nested},
        "node_modules/cover": {"version": cover, "dependencies": {"leaf": "^1.0.0", "runner": "*"}},
        "node_modules/leaf": {"version": leaf},
        "node_modules/unrelated": {"version": "1.0.0"},
    }})


def discover_state(**overrides):
    return {"id": "fixture", "base": BASE, "target": "main", "repo_id": 4, "sources": {},
            "path": NPM, "manifest": MANIFEST, "lock": npm_lock(), "workspace": None,
            "alerts": [ALERT], "reserved": [], "covered": [], "competing": [], **overrides}


def registry(name, version):
    return {"name": name, "version": str(version),
            "peerDependencies": {"runner": str(version)} if name == "cover" else {}}


def changed_advisories(changed):
    return sorted((name, str(version)) for name, versions in changed.items() for version in versions)


class LockPathTests(unittest.TestCase):
    def test_traces_hoisted_and_nested_npm_copies_separately(self):
        lock = lock_paths(NPM, npm_lock(), json.loads(MANIFEST))
        trace, = trace_alerts(lock, [ALERT])
        instances = {instance["lock_key"]: instance for instance in trace["instances"]}
        self.assertEqual(instances["node_modules/leaf"]["parents"], ["cover@1.0.0"])
        self.assertEqual(instances["node_modules/leaf"]["paths"],
                         [{"root": "cover", "chain": ["cover@1.0.0", "leaf@1.0.1"]}])
        nested = instances["node_modules/runner/node_modules/leaf"]["paths"]
        self.assertEqual({path["root"] for path in nested}, {"cover", "runner"})

    def test_legacy_npm_uses_requires_and_resolves_hoisted_modules(self):
        manifest = {"dependencies": {"runner": "^1.0.0", "cover": "^1.0.0"}}
        lock = json.dumps({"lockfileVersion": 1, "dependencies": {
            "runner": {"version": "1.0.0", "requires": {"leaf": "^1.0.0"},
                       "dependencies": {"leaf": {"version": "1.0.0"}}},
            "cover": {"version": "1.0.0", "requires": {"leaf": "^1.0.0"}},
            "leaf": {"version": "1.0.1"},
        }})
        trace, = trace_alerts(lock_paths(NPM, lock, manifest), [ALERT])
        self.assertEqual([i["paths"][0]["root"] for i in trace["instances"]], ["cover", "runner"])

    def test_npm_rejects_missing_required_edge_but_allows_omitted_optional_edge(self):
        source = json.loads(npm_lock())
        runner = source["packages"]["node_modules/runner"]
        runner["dependencies"]["missing"] = "1.0.1"
        with self.assertRaisesRegex(InvalidRequest, "unresolved npm dependency missing"):
            lock_paths(NPM, json.dumps(source), json.loads(MANIFEST))
        runner["optionalDependencies"] = {"missing": "1.0.1"}
        lock = lock_paths(NPM, json.dumps(source), json.loads(MANIFEST))
        self.assertEqual(lock.edges["node_modules/runner"], ["node_modules/runner/node_modules/leaf"])

    def test_pnpm_traces_peer_instances_in_project_document_and_omits_toolchain_roots(self):
        lock = """---
lockfileVersion: '9.0'
importers: {'.': {packageManagerDependencies: {pnpm: {specifier: 12.3.4, version: 12.3.4}}}}
packages: {pnpm@12.3.4: {resolution: {integrity: fixture}}}
snapshots: {pnpm@12.3.4: {}}
---
lockfileVersion: '9.0'
importers:
  .:
    devDependencies:
      runner: {specifier: 1.0.0, version: 1.0.0}
      cover: {specifier: 1.0.0, version: '1.0.0(runner@1.0.0)'}
packages:
  runner@1.0.0: {resolution: {integrity: fixture}}
  cover@1.0.0: {resolution: {integrity: fixture}}
  leaf@1.0.1: {resolution: {integrity: fixture}}
snapshots:
  runner@1.0.0:
    dependencies: {leaf: 1.0.1}
  'cover@1.0.0(runner@1.0.0)':
    dependencies: {runner: 1.0.0}
  leaf@1.0.1: {}
"""
        manifest = {"devDependencies": {"runner": "1.0.0", "cover": "1.0.0"}}
        graph = lock_paths(PNPM, lock, manifest)
        self.assertEqual(set(graph.roots), {"runner", "cover"})
        alert, = trace_alerts(graph, [dict(ALERT, path=PNPM)])
        self.assertEqual(alert["instances"][0]["paths"][0]["chain"], ["cover@1.0.0", "runner@1.0.0", "leaf@1.0.1"])
        with self.assertRaisesRegex(InvalidRequest, "declared dependency"):
            lock_paths(PNPM, lock, {"devDependencies": {"runner": "1.0.1"}})

    def test_pnpm_transitive_aliases_trace_the_actual_package_identity(self):
        lock = """
lockfileVersion: '9.0'
importers: {'.': {dependencies: {runner: {specifier: 1.0.0, version: 1.0.0}}}}
packages:
  runner@1.0.0: {resolution: {integrity: fixture}}
  string-width@4.2.3: {resolution: {integrity: fixture}}
  '@scope/format@1.0.0': {resolution: {integrity: fixture}}
  peer@1.0.1: {resolution: {integrity: fixture}}
snapshots:
  runner@1.0.0:
    dependencies:
      string-width-cjs: string-width@4.2.3
      format-cjs: 'npm:@scope/format@1.0.0(peer@1.0.1)'
  string-width@4.2.3: {}
  '@scope/format@1.0.0(peer@1.0.1)':
    dependencies: {peer: 1.0.1}
  peer@1.0.1: {}
"""
        manifest = {"dependencies": {"runner": "1.0.0"}}
        graph = lock_paths(PNPM, lock, manifest)
        records = [dict(ALERT, number=10, name="string-width", range="<4.2.4", path=PNPM),
                   dict(ALERT, number=11, name="peer", path=PNPM)]
        first, second = trace_alerts(graph, records)
        self.assertEqual(first["instances"][0]["paths"][0]["chain"], ["runner@1.0.0", "string-width@4.2.3"])
        self.assertEqual(second["instances"][0]["paths"][0]["chain"],
                         ["runner@1.0.0", "@scope/format@1.0.0", "peer@1.0.1"])


class CandidatePlannerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(plan, "published_version", side_effect=registry))
        self.advisories = self.enterContext(
            patch.object(plan, "reviewed_advisories_for_versions", side_effect=changed_advisories))
        self.resolver = self.enterContext(patch.object(plan, "resolve", side_effect=self.resolve))
        self.updates = {"runner": Version("1.0.2"), "cover": Version("1.0.2")}
        self.state = discover_state()

    def resolve(self, path, manifest, original, workspace, names, *, reconcile_manifest=False):
        self.assertEqual(path, NPM)
        self.assertEqual(original, self.state["lock"])
        return npm_lock("1.0.2", "1.0.2", "1.0.2", "1.0.2") if reconcile_manifest else original

    def test_paired_parent_update_selects_two_reviewable_files(self):
        report, files = plan.compare_candidates(self.state, {9}, self.updates)
        self.assertEqual(report["selected"], "root_upgrade")
        self.assertIn("blocker", report["options"]["lock_only"])
        self.assertEqual(report["options"]["root_upgrade"]["clears"], [9])
        self.assertEqual(files["package.json"],
                         MANIFEST.replace('"runner" : "1.0.0"', '"runner" : "1.0.2"')
                         .replace('"cover": "1.0.0"', '"cover": "1.0.2"'))
        self.assertEqual(set(files), {"package.json", NPM})
        self.assertEqual([call.kwargs["reconcile_manifest"] for call in self.resolver.call_args_list], [False, True])
        self.assertIn("\\ No newline at end of file", plan.patch_text(self.state, files))

    def test_group_order_does_not_change_review_patch_or_outcome(self):
        first_report, first_files = plan.compare_candidates(self.state, {9}, self.updates)
        second_report, second_files = plan.compare_candidates(self.state, {9}, dict(reversed(self.updates.items())))
        self.assertEqual(first_report, second_report)
        self.assertEqual(plan.patch_text(self.state, first_files), plan.patch_text(self.state, second_files))

    def test_non_latest_exact_group_seeds_the_lock_before_restoring_declared_ranges(self):
        self.state["manifest"] = MANIFEST.replace('"runner" : "1.0.0"', '"runner" : "^1.0.0"').replace(
            '"cover": "1.0.0"', '"cover": "~1.0.0"')
        pinned = npm_lock("1.0.2", "1.0.2", "1.0.2", "1.0.2")

        def resolve(path, manifest, original, workspace, names, *, reconcile_manifest):
            if not reconcile_manifest:
                return original
            spec = json.loads(manifest)["devDependencies"]["runner"]
            if spec == "1.0.2":
                return pinned
            if original != pinned:
                return npm_lock("1.1.0", "1.0.2", "1.0.2", "1.0.2")
            return pinned

        self.resolver.side_effect = resolve
        report, files = plan.compare_candidates(self.state, {9}, self.updates)
        self.assertEqual(report["selected"], "root_upgrade")
        self.assertEqual(files[NPM], pinned)
        self.assertEqual(json.loads(files["package.json"])["devDependencies"],
                         {"runner": "^1.0.2", "cover": "~1.0.2", "unrelated": "1.0.0"})
        self.assertEqual([call.args[2] for call in self.resolver.call_args_list],
                         [self.state["lock"], self.state["lock"], pinned])

    def test_lock_only_wins_if_it_clears_the_same_group(self):
        def resolve(path, manifest, original, workspace, names, *, reconcile_manifest):
            if reconcile_manifest:
                return self.resolve(path, manifest, original, workspace, names, reconcile_manifest=True)
            return npm_lock(leaf="1.0.2", nested="1.0.2")

        self.resolver.side_effect = resolve
        report, files = plan.compare_candidates(self.state, {9}, self.updates)
        self.assertEqual(report["selected"], "lock_only")
        self.assertEqual(files["package.json"], MANIFEST)
        self.assertEqual(report["options"]["root_upgrade"]["clears"], [9])

    def test_peer_mismatch_and_unrelated_updates_hold(self):
        report, _ = plan.compare_candidates(self.state, {9}, {"cover": Version("1.0.2")})
        self.assertIn("plan them together", report["options"]["root_upgrade"]["blocker"])
        report, _ = plan.compare_candidates(self.state, {9}, dict(self.updates, unrelated=Version("1.0.2")))
        self.assertIn("unrelated", report["options"]["root_upgrade"]["blocker"])

    def test_boundary_crossing_needs_rationale(self):
        report, _ = plan.compare_candidates(self.state, {9}, {"runner": Version("2.0.0")})
        self.assertIn("compatibility boundary", report["options"]["root_upgrade"]["blocker"])

    def test_single_remaining_copy_is_reported_without_a_patch(self):
        self.resolver.side_effect = None
        self.resolver.return_value = npm_lock(leaf="1.0.2")
        report, files = plan.compare_candidates(self.state, {9}, {})
        self.assertIsNone(files)
        outcome = report["options"]["lock_only"]
        self.assertEqual(outcome["clears"], [])
        self.assertEqual(outcome["residual"], [9])
        self.assertEqual(outcome["residual_group"][0]["instances"][0]["version"], "1.0.1")

    def test_unpatched_and_covered_alerts_do_not_run_resolver(self):
        for state in (discover_state(alerts=[dict(ALERT, patched=None)]), discover_state(covered=[9])):
            with self.subTest(state=state):
                report, files = plan.compare_candidates(state, {9}, self.updates)
                self.assertIn("blocker", report)
                self.assertIsNone(files)
        self.resolver.assert_not_called()

    def test_overlap_and_new_advisory_refuse_candidate(self):
        self.state["competing"] = ["runner"]
        report, files = plan.compare_candidates(self.state, {9}, self.updates)
        self.assertIsNone(files)
        self.assertIn("overlaps", report["options"]["root_upgrade"]["blocker"])
        self.state["competing"] = []
        self.advisories.side_effect = InvalidRequest("changed version matches reviewed advisory GHSA-new")
        report, files = plan.compare_candidates(self.state, {9}, self.updates)
        self.assertIsNone(files)
        self.assertIn("GHSA-new", report["options"]["root_upgrade"]["blocker"])

    def test_new_planner_detects_human_prs_with_root_dependency_changes(self):
        api = Mock()
        pr = {"number": 4, "user": {"login": "maintainer", "type": "User"},
              "head": {"repo": {"id": 7}, "ref": "bump", "sha": BASE}}
        api.collection.side_effect = [[pr], [pr], [{"filename": "package.json"}]]
        self.assertEqual(plan.alerts.open_sources(api, 7, "main"), {})
        self.assertEqual(plan.alerts.open_sources(api, 7, "main", include_dependency_prs=True), {"4": BASE})
        api.collection.side_effect = [[pr], [{"filename": "moved-path", "previous_filename": NPM}]]
        with self.assertRaisesRegex(InvalidRequest, "open fork PR"):
            plan.alerts.open_sources(api, 10, "main", include_dependency_prs=True)
        api.collection.side_effect = [[pr], [{"filename": "pnpm-workspace.yaml"}]]
        with self.assertRaisesRegex(InvalidRequest, "workspace policy"):
            plan.alerts.open_sources(api, 7, "main", include_dependency_prs=True)

    def test_removed_alerted_package_requires_separate_review(self):
        new = json.loads(npm_lock())
        for key in list(new["packages"]):
            if key.endswith("/leaf"):
                del new["packages"][key]
        self.resolver.side_effect = None
        self.resolver.return_value = json.dumps(new)
        report, files = plan.compare_candidates(self.state, {9}, {})
        self.assertIsNone(files)
        self.assertIn("disappeared", report["options"]["lock_only"]["blocker"])

    def test_stale_default_or_overlap_change_leaves_no_patch(self):
        for changed in (dict(self.state, base="b" * 40), dict(self.state, sources={"13": "c" * 40})):
            with self.subTest(latest=changed), tempfile.TemporaryDirectory() as temp:
                patch_file = Path(temp) / "candidate.patch"
                argv = ["alert_plan", "--repo", "safe/example", "--alert", "9",
                        "--bump", "runner=1.0.2", "--bump", "cover=1.0.2", "--patch", str(patch_file)]
                with (patch("sys.argv", argv), patch("sys.stderr", io.StringIO()),
                      patch.object(plan.alerts, "client", return_value=Mock()),
                      patch.object(plan.alerts, "discover", side_effect=[copy.deepcopy(self.state), changed])):
                    with self.assertRaises(SystemExit):
                        plan.main()
                self.assertFalse(patch_file.exists())

    def test_cli_emits_frozen_review_patch_without_writes_to_github(self):
        with tempfile.TemporaryDirectory() as temp:
            patch_file = Path(temp) / "candidate.patch"
            argv = ["alert_plan", "--repo", "safe/example", "--alert", "9",
                    "--bump", "runner=1.0.2", "--bump", "cover=1.0.2", "--patch", str(patch_file)]
            api = Mock()
            output = io.StringIO()
            with (patch("sys.argv", argv), patch("sys.stdout", output),
                  patch.object(plan.alerts, "client", return_value=api),
                  patch.object(plan.alerts, "discover", side_effect=[copy.deepcopy(self.state), self.state])):
                plan.main()
            self.assertEqual(json.loads(output.getvalue())["selected"], "root_upgrade")
            self.assertIn("+++ b/package.json", patch_file.read_text())
            self.assertIn("+++ b/package-lock.json", patch_file.read_text())
            api.write.assert_not_called()

    def test_official_advisory_query_uses_exact_new_versions(self):
        client = Mock()
        client.collection.return_value = [
            {"ghsa_id": "GHSA-old", "vulnerabilities": [
                {"package": {"ecosystem": "npm", "name": "leaf"}, "vulnerable_version_range": "<1.0.2"}]},
            {"ghsa_id": "GHSA-new", "vulnerabilities": [
                {"package": {"ecosystem": "npm", "name": "leaf"}, "vulnerable_version_range": ">=1.0.2, <1.1.0"}]},
        ]
        with patch.object(alert_review, "GitHub", return_value=client):
            with self.assertRaisesRegex(InvalidRequest, "GHSA-new"):
                alert_review.reviewed_advisories_for_versions({"leaf": {Version("1.0.2")}})
        self.assertIn("affects=leaf%401.0.2", client.collection.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
