import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import dependabot as dep


BASE = "a" * 40
HEAD = "b" * 40
LDP_CI = ("ci.yml", "codeql.yml")


class PolicyTests(unittest.TestCase):
    def test_pr_path_filters_use_the_frozen_head(self):
        batch = {"base": BASE, "head": HEAD}
        cases = {
            "uv.lock": True,
            "pyproject.toml": True,
            ".github/workflows/infrastructure.yml": True,
            "infra/opentofu/bootstrap-state/.terraform.lock.hcl": True,
            "scripts/assert_opentofu_plan.py": True,
            "tools/m3-archive-qualification/Dockerfile.minio-tests": True,
            ".pre-commit-config.yaml": False,
            ".github/workflows/codeql.yml": False,
            "services/control-plane/pyproject.toml": False,
            "infra/opentofu-other/versions.tf": False,
        }
        for path, needs_plan in cases.items():
            with self.subTest(path=path), patch.object(dep, "git", return_value=Mock(stdout=path + "\0")) as git:
                expected = (*LDP_CI, "infrastructure.yml") if needs_plan else LDP_CI
                self.assertEqual(dep.pr_workflows(dep.LDP, batch, Path("/fixture")), expected)
                git.assert_called_once_with(Path("/fixture"), "diff", "--name-only", "--no-renames", "-z",
                                            f"{BASE}...{HEAD}")
        with patch.object(dep, "git") as git:
            self.assertEqual(dep.pr_workflows("treyturner/nurevolution.net", batch, Path("/fixture")),
                             ("verify.yml", "codeql.yml"))
            git.assert_not_called()

    def test_speculative_plan_blocks_merge_only_when_applicable(self):
        api = Mock(repo=dep.LDP)
        batch = {"base": BASE, "head": HEAD, "branch": "dependabot/uv/wcmatch-13.0",
                 "pr": 309, "since": 0, "notices": {}}
        pr = {"mergeable": True}
        plan_result = None
        plan_job = "success"
        production_job = "skipped"

        def collection(path, key):
            if path.startswith("actions/workflows/"):
                workflow = path.split("/")[2]
                if workflow == "infrastructure.yml" and plan_result is None:
                    return iter([])
                conclusion = plan_result if workflow == "infrastructure.yml" else "success"
                return iter([{"id": 11, "run_attempt": 1, "event": "pull_request",
                              "head_branch": batch["branch"], "head_sha": HEAD,
                              "head_repository": {"full_name": dep.LDP}, "status": "completed",
                              "conclusion": conclusion}])
            if path.startswith("actions/runs/"):
                return iter([
                    {"name": "Speculative pull-request plan", "status": "completed", "conclusion": plan_job},
                    {"name": "Production plan", "status": "completed", "conclusion": production_job},
                    {"name": "Production apply", "status": "completed", "conclusion": "skipped"},
                ])
            return iter([])

        api.collection.side_effect = collection
        api.write.return_value = {"merged": True}
        with (patch.object(dep, "git") as git, patch.object(dep, "git_head", return_value=HEAD),
              patch.object(dep, "source_is_current", return_value=True),
              patch.object(dep, "capture_failure")):
            git.side_effect = lambda cwd, *args: Mock(stdout="uv.lock\0" if args[0] == "diff" else "")
            dep.merge_checked_pr(api, batch, pr, Path("/fixture"), 100, False)
            api.write.assert_not_called()
            plan_result = "failure"
            dep.merge_checked_pr(api, batch, pr, Path("/fixture"), 101, False)
            api.write.assert_not_called()
            plan_result = "success"
            plan_job = "skipped"
            dep.merge_checked_pr(api, batch, pr, Path("/fixture"), 102, False)
            api.write.assert_not_called()
            plan_job = "success"
            production_job = "success"
            dep.merge_checked_pr(api, batch, pr, Path("/fixture"), 102, False)
            api.write.assert_not_called()
            production_job = "skipped"
            dep.merge_checked_pr(api, batch, pr, Path("/fixture"), 102, False)
            api.write.assert_called_once_with("PUT", "pulls/309/merge", {"sha": HEAD, "merge_method": "merge"})
            api.write.reset_mock()
            api.collection.reset_mock()
            git.side_effect = lambda cwd, *args: Mock(stdout=".pre-commit-config.yaml\0" if args[0] == "diff" else "")
            dep.merge_checked_pr(api, batch, pr, Path("/fixture"), 103, False)
            api.write.assert_called_once()
            self.assertFalse(any("infrastructure.yml" in call.args[0] for call in api.collection.call_args_list))

    def test_main_monitor_ignores_manual_and_scheduled_workflows(self):
        api = Mock(repo=dep.LDP)
        batch = {"merge_sha": HEAD, "since": 0, "notices": {}}
        with patch.object(dep, "check_runs", return_value={
            workflow: {"status": "completed", "conclusion": "success"} for workflow in LDP_CI
        }) as check:
            self.assertTrue(dep.monitor(api, batch, Path("/fixture"), 100))
        check.assert_called_once_with(api, batch, Path("/fixture"), LDP_CI, event="push",
                                      branch="main", sha=HEAD, now=100, report=True)

    def test_task_prompt_keeps_ldp_dormant(self):
        batch = {"id": "fixture", "sources": [{"number": 309}], "direct": True, "pr": 309}
        prompt = dep.batch_prompt(Mock(repo=dep.LDP), batch, "start", "Check CI")
        self.assertIn(dep.LDP_TASK_SCOPE, prompt)
        self.assertNotIn(dep.LDP_TASK_SCOPE,
                         dep.batch_prompt(Mock(repo="treyturner/nurevolution.net"), batch, "start", "Check CI"))


class DependencyDiffTests(unittest.TestCase):
    def test_range_minimums_cannot_decrease_but_upper_limits_may_increase(self):
        template = '[dependency-groups]\ndev = ["ruff{}"]\n'
        for previous, updated, allowed in (
            (">=0.16.3,<0.17", ">=0,<99", False),
            (">=0.16.3,<0.17", ">=0.16.3,<0.18", True),
            (">=0.16.3,<0.17", ">=0.16.4,<0.18", True),
            (">1.10,<2", ">1.9,<3", False),
            (">=1.9,<2", ">=1.10,<3", True),
            (">=1.0.0,<2", "<3,>=1", True),
            ("~=1.3.0", "~=1.2.0", False),
            ("==1.3.*", "==1.2.*", False),
            ("==1.3.*", "==1.4.*", True),
            (">=1.0rc1,<2", ">=1.0rc1,<3", True),
            (">=1.0,<2", ">=1.0rc1,<3", False),
        ):
            with self.subTest(previous=previous, updated=updated):
                self.assertEqual(dep.ldp_versions_only("pyproject.toml", template.format(previous),
                                                       template.format(updated)), allowed)
        self.assertTrue(dep.pyproject_versions_only(template.format(">=0.16.3,<0.17"), template.format(">=0,<99")))

    def test_opentofu_range_minimums_cannot_decrease(self):
        provider = ('terraform {\n  required_providers {\n    digitalocean = {\n'
                    '      source  = "digitalocean/digitalocean"\n'
                    '      version = ">= 2.100.0, < 3.0.0"\n    }\n  }\n}\n')
        lock = ('provider "registry.opentofu.org/digitalocean/digitalocean" {\n'
                '  version     = "2.106.0"\n  constraints = ">= 2.100.0, < 3.0.0"\n'
                f'  hashes = [\n    "zh:{"a"*64}",\n  ]\n}}\n')
        for path, before in (
            ("infra/opentofu/environments/production/versions.tf", provider),
            ("infra/opentofu/environments/production/.terraform.lock.hcl", lock),
        ):
            with self.subTest(path=path):
                self.assertFalse(dep.ldp_versions_only(path, before, before.replace("2.100.0, < 3.0.0", "0, < 99")))
                self.assertTrue(dep.ldp_versions_only(path, before, before.replace("< 3.0.0", "< 4.0.0")))
                self.assertTrue(dep.ldp_versions_only(path, before, before.replace("2.100.0", "2.101.0")))
                compatible = before.replace(">= 2.100.0, < 3.0.0", "~> 2.100.0")
                self.assertFalse(dep.ldp_versions_only(path, compatible, compatible.replace("2.100.0", "2.99.0")))

    def test_python_dependency_constraints_keep_their_operator_shape(self):
        path = "tools/m3-qualification/pyproject.toml"
        template = '[project]\nname = "qualification"\ndependencies = ["rfc8785{}"]\n'
        for old, new, allowed in (
            ("==0.1.4", "==0.1.5", True),
            ("==0.1.4", "", False),
            ("==0.1.4", ">=0", False),
            ("==0.1.4", "==0.1.*", False),
            ("==0.1.*", "==0.*", False),
            (">=0.1,<1", "<2,>=0.2", True),
            (">=0.1,<1", ">=0.2", False),
            ("~=0.1.4", "~=0.2", False),
            ("~=0.1.4", "~=0.2.0", True),
        ):
            with self.subTest(old=old, new=new):
                self.assertEqual(dep.ldp_versions_only(path, template.format(old), template.format(new)), allowed)
        before, after = template.format("==0.1.4"), template.format("")
        self.assertTrue(dep.pyproject_versions_only(before, after))
        for table in ("[project.optional-dependencies]", "[dependency-groups]"):
            before = f'{table}\nchecks = ["rfc8785==0.1.4"]\n'
            self.assertFalse(dep.ldp_versions_only(path, before, before.replace("==0.1.4", "")))
            self.assertTrue(dep.ldp_versions_only(path, before, before.replace("0.1.4", "0.1.5")))

    def test_opentofu_exact_and_range_constraints_preserve_shape(self):
        path = "infra/opentofu/environments/production/versions.tf"
        template = ('terraform {{\n  required_providers {{\n    cloudflare = {{\n'
                    '      source  = "cloudflare/cloudflare"\n      version = "{}"\n    }}\n  }}\n}}\n')
        for old, new, allowed in (
            ("5.29.0", "5.30.0", True),
            ("= 5.29.0", "5.30.0", True),
            ("5.29.0", ">= 0", False),
            (">= 5.29.0, < 6.0.0", ">= 5.30.0, < 6.0.0", True),
            (">= 5.29.0, < 6.0.0", ">= 5.30.0", False),
            ("~> 5.29.0", "~> 5.30", False),
        ):
            with self.subTest(old=old, new=new):
                self.assertEqual(dep.ldp_versions_only(path, template.format(old), template.format(new)), allowed)
        lock = ('provider "registry.opentofu.org/cloudflare/cloudflare" {\n'
                '  version     = "5.29.0"\n  constraints = "5.29.0"\n'
                f'  hashes = [\n    "zh:{"a"*64}",\n  ]\n}}\n')
        lock_path = "infra/opentofu/environments/production/.terraform.lock.hcl"
        self.assertTrue(dep.ldp_versions_only(lock_path, lock, lock.replace("5.29.0", "5.30.0")))
        self.assertFalse(dep.ldp_versions_only(lock_path, lock, lock.replace('constraints = "5.29.0"', 'constraints = ">= 0"')))
        self.assertFalse(dep.ldp_versions_only(lock_path, lock, lock.replace('  constraints = "5.29.0"\n', "")))

    def test_nested_manifest_is_ldp_only_and_requires_an_ordinary_file(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            dep.git(root, "init", "-b", "main")
            path = root / "services/control-plane/pyproject.toml"
            path.parent.mkdir(parents=True)
            path.write_text('[project]\nname = "control-plane"\ndependencies = ["fastapi>=0.140.8,<0.141"]\n')
            dep.git(root, "add", ".")
            dep.git(root, "commit", "-m", "Base")
            base = dep.git_head(root)
            path.write_text(path.read_text().replace("<0.141", "<0.142"))
            dep.git(root, "commit", "-am", "Update dependency")
            self.assertTrue(dep.routine_diff(root, base, dep.LDP))
            self.assertFalse(dep.routine_diff(root, base, "treyturner/nurevolution.net"))
            path.chmod(0o755)
            dep.git(root, "commit", "-am", "Change executable mode")
            self.assertFalse(dep.routine_diff(root, base, dep.LDP))

    def test_observed_dependency_only_updates_and_unsafe_variants(self):
        # Minimal excerpts from LDP PRs 77, 285, 194, 286 and 196.
        manifest = '[project]\nname = "lowerduckpond-control-plane"\ndependencies = ["fastapi>=0.140.8,<0.141"]\n'
        actions = f"    - uses: jdx/mise-action@{BASE} # v5.2.3\n    - run: just check\n"
        precommit = f"repos:\n  - repo: https://github.com/DavidAnson/markdownlint-cli2\n    rev: {BASE} # v0.23.2\n    hooks:\n      - id: markdownlint-cli2\n"
        tofu = 'terraform {\n  required_providers {\n    digitalocean = {\n      source  = "digitalocean/digitalocean"\n      version = "2.106.0"\n    }\n  }\n}\n'
        lock = f'provider "registry.opentofu.org/digitalocean/digitalocean" {{\n  version     = "2.106.0"\n  constraints = "2.106.0"\n  hashes = [\n    "zh:{"a"*64}",\n  ]\n}}\n'
        docker = f"FROM python@sha256:{'a'*64}\nRUN python -m pip install pytest\n"
        cases = (
            ("services/control-plane/pyproject.toml", manifest, manifest.replace("<0.141", "<0.142"),
             (manifest.replace("fastapi", "other"), manifest + '\n[tool.ruff]\nlint.select = ["E"]\n')),
            (".github/workflows/ci.yml", actions, actions.replace(BASE, HEAD).replace("v5.2.3", "v5.3.0"),
             (actions.replace(BASE, "v5"), actions.replace("jdx/mise-action", "other/mise-action"),
              actions.replace("just check", "just deploy"))),
            (".pre-commit-config.yaml", precommit, precommit.replace(BASE, HEAD).replace("v0.23.2", "v0.24.0"),
             (precommit.replace(BASE, "v0.24.0"), precommit.replace("id: markdownlint-cli2", "id: other"),
              precommit.replace("DavidAnson", "other"))),
            ("infra/opentofu/bootstrap-state/versions.tf", tofu, tofu.replace("2.106.0", "2.109.0"),
             (tofu.replace("digitalocean/digitalocean", "other/digitalocean"),
              tofu + '\nresource "digitalocean_droplet" "new" {}\n')),
            ("infra/opentofu/bootstrap-state/.terraform.lock.hcl", lock,
             lock.replace("2.106.0", "2.109.0", 1).replace("a"*64, "b"*64),
             (lock.replace("digitalocean/digitalocean", "other/digitalocean"), lock + lock.replace("digitalocean", "other"))),
            ("tools/m3-archive-qualification/Dockerfile.minio-tests", docker, docker.replace("a"*64, "b"*64),
             (docker.replace("python@", "alpine@"), docker.replace("@sha256:" + "a"*64, ":3.14"),
              docker.replace("install pytest", "install other"))),
        )
        for path, before, after, unsafe in cases:
            with self.subTest(path=path):
                self.assertTrue(dep.ldp_versions_only(path, before, after))
                for changed in unsafe:
                    self.assertFalse(dep.ldp_versions_only(path, before, changed))
        self.assertFalse(dep.ldp_versions_only("infra/opentofu/environments/production/main.tf", tofu,
                                              tofu.replace("2.106.0", "2.109.0")))

    def test_uv_lock_309_and_registry_policy(self):
        before = f'''version = 1
revision = 5
requires-python = "==3.14.*"
[[package]]
name = "wcmatch"
version = "11.2"
source = {{ registry = "https://pypi.org/simple" }}
dependencies = [{{ name = "bracex" }}]
sdist = {{ url = "https://files.pythonhosted.org/packages/old/wcmatch-11.2.tar.gz", hash = "sha256:{'a'*64}" }}
'''
        after = before.replace("11.2", "13.0").replace("a"*64, "b"*64).replace("packages/old", "packages/new")
        self.assertTrue(dep.ldp_versions_only("uv.lock", before, after))
        self.assertFalse(dep.ldp_versions_only("uv.lock", before, after.replace("pypi.org", "example.org")))
        self.assertFalse(dep.ldp_versions_only("uv.lock", before, after.replace("files.pythonhosted.org", "example.org")))
        self.assertFalse(dep.ldp_versions_only("uv.lock", before, after.replace("==3.14.*", "==3.15.*")))
        # LDP's PRs 254, 255 and 257 upgraded uv metadata revision 3 to 5.
        old_revision = before.replace("revision = 5", "revision = 3")
        self.assertTrue(dep.ldp_versions_only("uv.lock", old_revision, after))
        self.assertTrue(dep.ldp_versions_only("uv.lock", old_revision, before))
        self.assertFalse(dep.ldp_versions_only("uv.lock", before, old_revision))
        for revision in ('"5"', "5.0", "true"):
            self.assertFalse(dep.ldp_versions_only("uv.lock", old_revision, after.replace("revision = 5", f"revision = {revision}")))
        self.assertFalse(dep.ldp_versions_only("uv.lock", old_revision, after.replace("version = 1", "version = 2")))
        self.assertFalse(dep.ldp_versions_only("uv.lock", old_revision, after.replace("revision = 5\n", "")))


class InstallationTests(unittest.TestCase):
    def test_org_installation_token_is_scoped_to_ldp_and_minimum_permissions(self):
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            config = home / ".config/github-event-tasks"
            config.mkdir(parents=True)
            for filename, content in (("dependabot-app-id", "123"), ("dependabot-app.pem", "fixture")):
                path = config / filename
                path.write_text(content)
                path.chmod(0o600)
            with (patch.object(dep, "HOME", home), patch.object(dep.subprocess, "run",
                  return_value=Mock(returncode=0, stdout=b"signature")), patch.object(dep, "GitHub") as github):
                app = github.return_value
                app.get_object.return_value = {"id": 204, "account": {"login": "lowerduckpond-net", "type": "Organization"}}
                for preview, permissions in ((False, dep.LDP_APP_PERMISSIONS), (True, dep.LDP_PREVIEW_PERMISSIONS)):
                    app.write.return_value = {"token": "scoped-token", "permissions": permissions}
                    self.assertEqual(dep.app_token(dep.LDP, preview=preview), "scoped-token")
                    app.get_object.assert_called_with(f"repos/{dep.LDP}/installation")
                    app.write.assert_called_with("POST", "app/installations/204/access_tokens",
                                                 {"repositories": ["lowerduckpond.net"], "permissions": permissions})
                app.get_object.return_value["account"]["login"] = "other"
                with self.assertRaises(dep.InvalidRequest):
                    dep.app_token(dep.LDP)
