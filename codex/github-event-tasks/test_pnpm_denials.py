import json
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

import dependabot as dep


OLD, NEW = "3.51.0", "3.52.0"
BRANCH = "dependabot/npm_and_yarn/minor-and-patch-8b43f974a6"
WORKSPACE = """strictPeerDependencies: true

allowBuilds:
  core-js@3.51.0: false
  esbuild@0.28.2: true
  unrs-resolver@1.12.2: true

packageExtensions:
  '@nuxt/cli@3.37.0':
    dependencies:
      cac: 6.7.14
"""


def lockfile(name, version, *, resolved=None, extra=None, package=True):
    base = {"lockfileVersion": "9.0", "importers": {".": {}}, "packages": {}, "snapshots": {}}
    bootstrap = dict(base, importers={".": {"packageManagerDependencies": {
        "pnpm": {"specifier": "12.3.4", "version": "12.3.4"}}}})
    importer = {name: {"specifier": version, "version": resolved or version}}
    registry = {"resolution": {"integrity": "sha512-fixture"}}
    key = f"{name}@{version}"
    packages, snapshots = ({key: registry}, {key: {}}) if package else ({}, {})
    if extra:
        packages[f"{name}@{extra}"] = {"resolution": {"integrity": "sha512-other"}}
        snapshots[f"{name}@{extra}"] = {}
    app = dict(base, importers={".": {"dependencies": importer}}, packages=packages, snapshots=snapshots)
    return yaml.safe_dump_all([bootstrap, app], sort_keys=False, explicit_start=True)


class BuildDenialTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(dep, "HOME", self.home))
        self.worktree = dep.batch_checkout(dep.NUREVOLUTION, {"id": "fixture"})
        self.worktree.mkdir(parents=True)
        dep.git(self.worktree, "init", "-b", "main")
        self.base = self.commit(WORKSPACE, OLD)

    def commit(self, workspace, version, *, name="core-js", lock=None, manifest=None):
        (self.worktree / "pnpm-workspace.yaml").write_text(workspace)
        (self.worktree / "package.json").write_text(
            manifest or json.dumps({"packageManager": "pnpm@12.3.4", "dependencies": {name: version}}) + "\n")
        (self.worktree / dep.PNPM).write_text(lock or lockfile(name, version))
        dep.git(self.worktree, "add", ".")
        dep.git(self.worktree, "commit", "-m", "Fixture version")
        return dep.git_head(self.worktree)

    def eligible(self, base=None):
        return dep.routine_diff(self.worktree, base or self.base, dep.NUREVOLUTION)

    def test_allows_the_waiting_batch_shape_and_scoped_exact_keys(self):
        self.commit(WORKSPACE.replace(OLD, NEW), NEW)
        self.assertTrue(self.eligible())
        self.assertFalse(dep.routine_diff(self.worktree, self.base, dep.LDP))
        scoped = WORKSPACE.replace(f"core-js@{OLD}", f"'@scope/pkg@{OLD}'")
        base = self.commit(scoped, OLD, name="@scope/pkg")
        self.commit(scoped.replace(OLD, NEW), NEW, name="@scope/pkg")
        self.assertTrue(self.eligible(base))

    def test_denies_approval_scope_changes_and_ambiguous_yaml(self):
        new = WORKSPACE.replace(OLD, NEW)
        invalid = {
            "approval for the new version": new.replace(f"{NEW}: false", f"{NEW}: true"),
            "unrelated approval": new.replace("esbuild@0.28.2: true", "esbuild@0.28.2: false"),
            "removed denial": new.replace(f"  core-js@{NEW}: false\n", ""),
            "additional denial instead of a replacement": WORKSPACE.replace(
                "allowBuilds:", f"allowBuilds:\n  core-js@{NEW}: false"),
            "added approval": new.replace("allowBuilds:", "allowBuilds:\n  added@1.0.0: true"),
            "range": new.replace(NEW, f"^{NEW}"),
            "wildcard": new.replace(NEW, "3.52.*"),
            "unqualified package": new.replace(f"@{NEW}", ""),
            "unrelated package": new.replace(f"core-js@{NEW}", f"another@{NEW}"),
            "unrelated version": new.replace(NEW, "3.53.0"),
            "string false": new.replace(f"{NEW}: false", f"{NEW}: 'false'"),
            "duplicate map key": new.replace("allowBuilds:", f"allowBuilds:\n  core-js@{NEW}: true"),
            "tag": new.replace(f"{NEW}: false", f"{NEW}: !!bool false"),
            "anchor and alias": new.replace("allowBuilds:", "allowBuilds: &rules") + "\nother: *rules\n",
            "second document": new + "\n---\nallowBuilds: {}\n",
            "workspace setting": new.replace("strictPeerDependencies: true", "strictPeerDependencies: false"),
            "package extension": new.replace("cac: 6.7.14", "cac: 7.0.0"),
        }
        for case, workspace in invalid.items():
            with self.subTest(case=case):
                dep.git(self.worktree, "checkout", "--detach", self.base)
                self.commit(workspace, NEW)
                self.assertFalse(self.eligible())

    def test_requires_consistent_changed_root_pins_and_rejects_a_retained_old_version(self):
        new = WORKSPACE.replace(OLD, NEW)
        for case, version, lock in (
            ("unchanged manifest and lock", OLD, None),
            ("unchanged lock", NEW, lockfile("core-js", OLD)),
            ("manifest disagrees", "3.53.0", lockfile("core-js", NEW)),
            ("importer disagrees", NEW, lockfile("core-js", NEW, resolved=OLD)),
            ("missing package and snapshot", NEW, lockfile("core-js", NEW, package=False)),
            ("old version still installed", NEW, lockfile("core-js", NEW, extra=OLD)),
            ("duplicate lockfile key", NEW, lockfile("core-js", NEW).replace(
                f"    specifier: {NEW}", f"    specifier: {NEW}\n        specifier: {NEW}")),
        ):
            with self.subTest(case=case):
                dep.git(self.worktree, "checkout", "--detach", self.base)
                self.commit(new, version, lock=lock)
                self.assertFalse(self.eligible())

    def test_lockfile_package_and_snapshot_records_must_be_mappings(self):
        changed = WORKSPACE.replace(OLD, NEW)
        for version in (OLD, NEW):
            key = f"core-js@{version}"
            for field in ("packages", "snapshots"):
                for value in (key, [key], None):
                    for replace_entry in (False, True):
                        with self.subTest(version=version, field=field, value=value, entry=replace_entry):
                            docs = list(yaml.safe_load_all(lockfile("core-js", version)))
                            if replace_entry:
                                docs[-1][field][key] = value
                            else:
                                docs[-1][field] = value
                            malformed = yaml.safe_dump_all(docs)
                            dep.git(self.worktree, "checkout", "--detach", self.base)
                            if version == OLD:
                                base = self.commit(WORKSPACE, OLD, lock=malformed)
                                self.commit(changed, NEW)
                            else:
                                base = self.base
                                self.commit(changed, NEW, lock=malformed)
                            self.assertFalse(self.eligible(base))

    def test_denial_keys_cannot_trade_locations_in_the_mapping(self):
        extra = "  extra@1.0.0: false\n  # Another entry\n  extra@: false\n"
        base = self.commit(WORKSPACE.replace("allowBuilds:\n", "allowBuilds:\n" + extra), OLD)
        moved = "  extra@: false\n  # Another entry\n  extra@1.0.0: false\n"
        changed = WORKSPACE.replace(OLD, NEW).replace("allowBuilds:\n", "allowBuilds:\n" + moved)
        self.commit(changed, NEW)
        self.assertFalse(self.eligible(base))

    def test_verifies_the_proposed_commit_when_checkout_head_changes(self):
        changed = WORKSPACE.replace(OLD, NEW)
        good = self.commit(changed, NEW)
        bad = self.commit(changed.replace(f"{NEW}: false", f"{NEW}: true"), NEW)
        self.assertTrue(dep.routine_diff(self.worktree, self.base, dep.NUREVOLUTION, head=good))
        dep.git(self.worktree, "checkout", "--detach", good)
        self.assertFalse(dep.routine_diff(self.worktree, self.base, dep.NUREVOLUTION, head=bad))

    def test_existing_checks_batch_pushes_once_and_reconciles_after_restart(self):
        dep.git(self.worktree, "checkout", "-b", BRANCH)
        source = self.commit(WORKSPACE, NEW)
        bare = self.home / "bare.git"
        dep.git(self.home, "init", "--bare", str(bare))
        ref = f"refs/heads/{BRANCH}"
        dep.git(self.worktree, "push", str(bare), f"{source}:{ref}")
        repair = self.commit(WORKSPACE.replace(OLD, NEW), NEW)
        batch = {"id": "fixture", "base": self.base, "head": source,
                 "phase": "checks", "since": 100, "direct": True, "pr": 114, "branch": BRANCH,
                 "sources": [{"number": 114, "sha": source}],
                 "notices": {"start": {"state": "sent"}, f"review-{repair}": {"state": "sent"}}}
        state = self.home / "state"
        state.mkdir()
        db_path = state / "batches.sqlite3"
        with closing(dep.ledger(db_path)) as db:
            dep.save(db, batch)

        real_git = dep.git
        api = Mock(repo=dep.NUREVOLUTION)
        writer = Mock(token="scoped-test-token")
        writer.write.return_value = {"merged": True}
        pushes = []

        def get(path=""):
            if not path:
                return {"archived": False, "default_branch": "main", "id": 7}
            if path == "git/ref/heads/main":
                return {"object": {"sha": self.base}}
            self.assertEqual(path, "pulls/114")
            return {"number": 114, "state": "open", "draft": False, "mergeable": True,
                    "user": {"login": dep.BOT, "type": "Bot"},
                    "base": {"ref": "main", "repo": {"id": 7}},
                    "head": {"ref": BRANCH, "repo": {"id": 7},
                             "sha": real_git(bare, "rev-parse", ref).stdout.strip()}}

        def git(path, *args, **kwargs):
            if args[0] == "push":
                self.assertEqual(args[1:], (f"--force-with-lease={ref}:{source}",
                                            "https://github.com/treyturner/nurevolution.net.git", f"{repair}:{ref}"))
                self.assertEqual(kwargs["token"], writer.token)
                pushes.append(args)
                return real_git(path, args[0], args[1], str(bare), args[3])
            return real_git(path, *args, **kwargs)

        api.get_object.side_effect = get
        with (patch.object(dep, "git", side_effect=git), patch.object(dep, "scoped_client", return_value=writer),
              patch.object(dep, "app_server", return_value=nullcontext(Mock())),
              patch.object(dep, "check_pr_ci", return_value=False) as ci):
            dep.service_repo(api, None, state, 101)
            ci.assert_not_called()
            with closing(dep.ledger(db_path)) as db:
                saved = json.loads(db.execute("SELECT record FROM batches").fetchone()[0])
                self.assertEqual((saved["phase"], saved["head"], saved["pending_head"]), ("checks", source, repair))
            self.assertEqual(real_git(bare, "rev-parse", ref).stdout.strip(), repair)
            dep.service_repo(api, None, state, 102)
            pending_checks = ci.call_args.args[1]
            self.assertEqual((pending_checks["pr"], pending_checks["head"]), (114, repair))
            self.assertNotIn("pending_head", pending_checks)
            writer.write.assert_not_called()
            ci.return_value = True
            dep.service_repo(api, None, state, 103)
            writer.write.assert_called_once_with("PUT", "pulls/114/merge", {"sha": repair, "merge_method": "merge"})
        self.assertEqual(len(pushes), 1)
