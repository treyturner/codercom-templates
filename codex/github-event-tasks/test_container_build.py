import hashlib
import io
import json
import sqlite3
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import poll
from poll import AppServer as RealAppServer, installation_github as real_installation_github


REPO = "treyturner/legacy"
HEAD = "8b2640a39a5a70411926a8c6273c52f2e4f801bb"
THREAD = "01a268b6-29c7-7ff0-8991-c20be7d87675"


# Unmodified payload from docker-xeRAbora #11, run 52743926449, artifact 18238725853.
PR11 = {
    "schema": "container-result.v1",
    "repository": "treyturner/docker-xeRAbora",
    "workflow_ref": "treyturner/docker-xeRAbora/.github/workflows/pull-request.yml@refs/pull/11/merge",
    "workflow_sha": "99657329aea6ea805db61ac022d4c6ca9c832d04",
    "event": "pull_request",
    "run_id": 52743926449,
    "attempt": 1,
    "job": "build-test",
    "pr": 11,
    "head_sha": "3bdf2ebe45fc6e2f7781052156ee35dd5b9da42d",
    "checkout_sha": "99657329aea6ea805db61ac022d4c6ca9c832d04",
    "role": "xerabora",
    "image": "xerabora:ci",
    "expected_version": "v3.0.0",
    "test_path": ".github/actions/build-test/smoke-test.sh",
    "platforms": {
        "linux/amd64": "passed",
        "linux/arm64": "passed"
    },
    "phase": "test",
    "outcome": "passed"
}


class ContainerBuildTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(poll, "HOME", self.home))
        self.source = poll.ContainerBuild(REPO, "main")
        self.repo = {"full_name": REPO, "default_branch": "main", "archived": False}
        self.pr = {"number": 10, "state": "open", "draft": False,
                   "head": {"ref": "automation/xerabora-v3.0.0", "sha": HEAD, "repo": self.repo},
                   "base": {"ref": "main", "repo": self.repo}}
        self.change = {"filename": "Dockerfile", "status": "modified", "additions": 1, "deletions": 1,
                       "patch": "@@ -1,4 +1,4 @@\n-ARG UPSTREAM_REF=v2.8.0\n+ARG UPSTREAM_REF=v3.0.0"}
        self.run_info = {"id": 51964500392, "run_attempt": 1, "head_branch": self.pr["head"]["ref"],
                         "head_repository": self.repo, "head_sha": HEAD, "event": "pull_request",
                         "path": ".github/workflows/pull-request.yml", "status": "completed", "conclusion": "failure",
                         "pull_requests": [{"number": 10, "base": {"ref": "main"}, "head": {"sha": HEAD}}]}
        self.runs = [self.run_info]
        self.job = {"id": 160665029678, "head_sha": HEAD, "name": "Build and test", "run_id": 51964500392,
                    "run_attempt": 1, "status": "completed", "conclusion": "failure",
                    "steps": [{"name": "Run ./.github/actions/build-test", "conclusion": "failure"}]}
        self.api = Mock(repo=REPO, token="test", collection=Mock(side_effect=self.collection))
        self.api.get_object.side_effect = lambda path="": self.pr if path else self.repo
        self.original_upstream = poll.current_upstream
        self.upstream = self.enterContext(patch.object(poll, "current_upstream", return_value=True))
        self.client = self.enterContext(patch.object(poll, "installation_github", return_value=self.api))
        self.app = Mock()
        self.server = self.enterContext(patch.object(poll, "AppServer", return_value=self.app))
        self.connect = self.enterContext(patch.object(poll, "unix_connect"))
        self.enterContext(patch.object(poll, "checkout_commit"))
        self.enterContext(patch.object(poll, "git", return_value=Mock(stdout="")))

    def collection(self, path, key=None):
        if path.startswith("pulls?"):
            return [self.pr]
        if path == "pulls/10/files":
            return [self.change]
        if path.startswith("actions/workflows/pull-request.yml/runs?"):
            return self.runs
        if path == f"actions/runs/51964500392/attempts/{self.run_info['run_attempt']}/jobs":
            return [self.job]
        self.fail(path)

    def candidates(self):
        return list(poll.container_candidates(self.api, self.source))

    def phases(self):
        state = self.home / ".local/state/github-event-tasks" / REPO / poll.CONTAINER_EVENT
        with closing(sqlite3.connect(state / "requests.sqlite3")) as db:
            return dict(db.execute("SELECT number, phase FROM requests"))

    def use_result(self):
        config = self.home / ".config/github-event-tasks/container-builds.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({poll.XERABORA: dict(result_contract="container-result.v1", result_role="xerabora",
                                                 producer_id="1878152", caller_revision="c" * 40)}))
        self.source = poll.container_source(poll.XERABORA, "main")
        self.repo.update(id=1475998998, full_name=PR11["repository"])
        self.api.repo = poll.XERABORA
        self.run_info["workflow_id"] = 434104758
        self.pr["base"]["sha"] = "48eff622154d153e47874697a69b4d736d76e6b4"
        self.pr.update(user={"id": 1878152}, merge_commit_sha="a" * 40)
        self.run_info.update(triggering_actor={"id": 1878152}, actor={"id": 1878152}, repository=self.repo)
        self.jobs = [self.job]
        self.tree = {"truncated": False, "tree": [
            {"path": ".github/actions/build-test", "type": "tree", "mode": "040000", "sha": "b" * 40},
            {"path": self.run_info["path"], "type": "blob", "mode": "100644", "sha": "f" * 40},
        ]}
        for path in (".github/workflows/update-check.yml", ".github/scripts/update-release.sh",
                     ".github/scripts/pending-delivery.py"):
            self.tree["tree"].append(dict(path=path, mode="100644", sha="e"*40, type="blob"))
        reviewed = {"truncated": False, "tree": [dict(item) for item in self.tree["tree"]]}
        self.parents = [{"sha": self.pr["base"]["sha"]}, {"sha": HEAD}]
        self.files = [self.change]

        def get_object(path=""):
            return {"": self.repo, "pulls/10": self.pr,
                    f"git/trees/{'a' * 40}?recursive=1": self.tree,
                    f"git/trees/{'c' * 40}?recursive=1": reviewed,
                    "git/commits/" + "a" * 40: {"parents": self.parents},
                    f"compare/{self.pr['base']['sha']}...{HEAD}": {"files": self.files}}[path]

        self.api.get_object.side_effect = get_object

        def collection(path, key=None):
            if path == "actions/runs/51964500392/artifacts":
                return self.artifacts
            if path.endswith("/jobs"):
                return self.jobs
            return self.collection(path, key)

        self.api.collection.side_effect = collection
        # Replay the historical pin PR using the pilot report shape. This
        # classified failure is synthetic. The original run predates v1.
        self.report = dict(PR11, pr=10, head_sha=HEAD, checkout_sha="a" * 40, workflow_sha="a" * 40,
                           workflow_ref=PR11["workflow_ref"].replace("/11/", "/10/"), run_id=51964500392,
                           phase="build", outcome="failed", failure_class="source",
                           platforms={"linux/amd64": "skipped", "linux/arm64": "skipped"})
        self.upload(self.report)
        self.request_fixture()
        return config

    def upload(self, report, *, run=None, filename="container-result-xerabora.json"):
        run = run or self.run_info
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(filename, report if isinstance(report, str) else json.dumps(report))
        self.api.get.return_value = buf.getvalue()
        link = dict(id=run["id"], head_sha=run["head_sha"], head_branch=run["head_branch"],
                    repository_id=self.repo["id"], head_repository_id=self.repo["id"])
        self.artifacts = [dict(id=18238725853, expired=False, workflow_run=link,
                               name=f"container-result-v1-xerabora-{run['id']}-1",
                               digest="sha256:" + hashlib.sha256(buf.getvalue()).hexdigest())]

    def request_fixture(self, claw=False):
        repo = self.repo
        base, head = self.pr["base"]["sha"], self.pr["head"]["sha"]
        self.updater = dict(id=52992272158, run_attempt=1, repository=repo, head_repository=repo,
                            workflow_id=434078946 if claw else 434127385,
                            path=".github/workflows/" + ("update-openclaw-release.yml" if claw else "update-check.yml"),
                            event="schedule", head_branch="main", head_sha=base,
                            actor=dict(id=1878152), triggering_actor=dict(id=1878152))
        self.prepare = dict(name="prepare", conclusion="success", started_at="10:00", completed_at="10:02")
        self.intent = dict(repository=str(repo["id"]), producer=base, base=base, head=head, event="schedule",
                           pr=self.pr["number"], run=self.updater["id"], attempt=1,
                           release=dict(id=123, tag=poll.release_tag(self.source, self.pr), commit="d"*40))
        if claw:
            self.intent.update(old="2026.12.23", new="2026.12.25", gateway_digest="sha256:" + "b"*64)
        self.requests = []
        self.blobs = {}
        self.record_request()
        get, collection = self.api.get_object.side_effect, self.api.collection.side_effect

        def read(path=""):
            if path in ("actions/runs/52992272158", "actions/runs/52992272158/attempts/1"):
                return self.updater
            if path == "git/commits/" + head:
                return {"parents": [dict(sha=base)]}
            if not claw and path in (f"git/trees/{base}?recursive=1", f"git/trees/{head}?recursive=1"):
                return self.tree
            return get(path)

        def items(path, key=None):
            if path.startswith("actions/artifacts?name="):
                return self.requests
            if path == "actions/runs/52992272158/attempts/1/jobs":
                return [self.prepare, dict(name="merge", conclusion="failure")]
            return collection(path, key)

        self.api.get_object.side_effect = read
        self.api.collection.side_effect = items
        self.api.get.side_effect = lambda path, **kw: self.blobs.get(path, self.api.get.return_value)

    def record(self, run, name, filename, payload):
        idx = len(self.blobs) + 1
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(filename, json.dumps(payload))
        link = dict(id=run["id"], head_sha=run["head_sha"], head_branch=run["head_branch"],
                    repository_id=self.repo["id"], head_repository_id=self.repo["id"])
        self.blobs[f"actions/artifacts/{idx}/zip"] = buf.getvalue()
        return dict(id=idx, expired=False, workflow_run=link, created_at="10:01", name=name,
                    digest="sha256:" + hashlib.sha256(buf.getvalue()).hexdigest())

    def record_request(self):
        name = f"container-request-v1-pr-{self.pr['number']}-{self.pr['head']['sha']}"
        self.requests.append(self.record(self.updater, name, "request.json", self.intent))

    def test_stable_release_and_peeled_commit(self):
        release = dict(tag="v2026.12.25", id=1, commit="a"*40)
        with patch.object(poll, "GitHub") as public:
            metadata = dict(tag_name=release["tag"], id=1, draft=False, prerelease=False)
            annotated = dict(object=dict(type="tag", sha="b"*40))
            commit = dict(object=dict(type="commit", sha=release["commit"]))
            for change, ok in (({}, True), (dict(id=2), False), (dict(prerelease=True), False)):
                public.return_value.get_object.side_effect = [dict(metadata, **change), annotated, commit]
                self.assertEqual(self.original_upstream(poll.OPENCLAW, release), ok)
            public.return_value.get_object.side_effect = [metadata, dict(object=dict(type="commit", sha="e"*40))]
            self.assertFalse(self.original_upstream(poll.OPENCLAW, release))
            public.assert_called_with("openclaw/openclaw")

    def test_request_and_reviewed_producer_required(self):
        self.use_result()
        for obj, change in ((self.prepare, dict(conclusion="failure")), (self.requests[0], dict(created_at="11:00")),
                            (self.updater, dict(triggering_actor=dict(id=3))), (self.updater, dict(workflow_id=19)),
                            (self.updater, dict(event="push")), (self.requests[0], dict(digest="bad"))):
            with patch.dict(obj, change):
                self.assertFalse(self.candidates())
        self.record_request()
        self.upstream.side_effect = poll.GitHubError("deleted release", status=404)
        self.assertFalse(self.candidates())
        self.upstream.side_effect = poll.GitHubError("rate limited", status=429)
        with self.assertRaises(poll.GitHubError):
            self.candidates()
        self.upstream.side_effect = None
        self.upstream.return_value = False
        self.assertFalse(self.candidates())
        self.upstream.return_value = True
        self.assertEqual(len(self.candidates()), 1)
        self.intent["release"]["commit"] = "f"*40
        self.record_request()
        self.assertFalse(self.candidates())
        self.requests.clear()
        self.assertFalse(self.candidates())

    def test_never_fall_back_to_legacy_matching(self):
        for repo in (poll.OPENCLAW, poll.XERABORA):
            with self.assertRaises(poll.InvalidRequest):
                poll.container_source(repo, "main")

    def claw(self, gateway="assertion", browser="source"):
        # PR #52 identities, synthetic open linkage, request and result artifacts.
        base = "6a03c1d164b3fa6b171ff49b22e7413826f8d01b"
        head = "00703463ed1c9b49a3ef4d5b10a590358484ce15"
        branch = "ci/openclaw-2026.12.25"
        config = self.home / ".config/github-event-tasks/container-builds.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({poll.OPENCLAW: dict(
            result_contract="container-result.v1", result_role="openclaw", producer_id="1878152",
            caller_revision="c"*40, workflow=".github/workflows/build-push.yml", branch_prefix="ci/openclaw-")}))
        self.source = poll.container_source(poll.OPENCLAW, "main")
        self.api.repo = poll.OPENCLAW
        self.repo.update(id=1186495339, full_name=poll.OPENCLAW)
        self.pr.update(number=52, user=dict(id=1878152), merge_commit_sha="a"*40)
        self.pr["base"].update(sha=base)
        self.pr["head"].update(sha=head, ref=branch)
        self.run_info.update(id=52992297569, workflow_id=393701525, triggering_actor=dict(id=1878152),
                             head_sha=head, head_branch=branch, actor=dict(id=1878152), repository=self.repo,
                             pull_requests=[dict(number=52, head=dict(sha=head), base=dict(ref="main"))])
        self.change.update(filename=poll.PIN, patch="@@ -1 +1 @@\n-2026.12.23\n+2026.12.25")
        entries = [dict(path=path, type="tree", mode="040000", sha="a"*40)
                   for path in (".github/actions/build-pr-candidate", ".github/actions/resolve/base",
                                ".github/actions/test", "tests", "config", "sandbox", "scripts")]
        entries += [dict(path=path, type="blob", mode="100644", sha="b"*40)
                    for path in (self.run_info["path"], ".github/scripts/release.py", ".dockerignore",
                                 ".github/workflows/update-openclaw-release.yml", "Dockerfile.gateway",
                                 "Dockerfile.sandbox-browser", "Dockerfile.sandbox", "compose.inner.yaml", "compose.yaml")]

        def tree(version):
            blob = hashlib.sha1(b"blob 11\0" + version.encode() + b"\n").hexdigest()
            return dict(truncated=False, tree=[dict(i) for i in entries] + [
                dict(path=poll.PIN, type="blob", mode="100644", sha=blob)])

        self.current, self.merged = tree("2026.12.23"), tree("2026.12.25")
        objects = {"": self.repo, "pulls/52": self.pr, f"git/trees/{base}?recursive=1": self.current,
                   f"git/trees/{head}?recursive=1": self.merged, f"git/trees/{'a'*40}?recursive=1": self.merged,
                   f"git/trees/{'c'*40}?recursive=1": tree("2026.12.23"),
                   "git/commits/" + "a"*40: dict(parents=[dict(sha=base), dict(sha=head)]),
                   f"compare/{base}...{head}": dict(files=[self.change])}
        self.api.get_object.side_effect = lambda path="": objects[path]
        self.jobs, self.artifacts = [], []

        def items(path, key=None):
            if path == "actions/runs/52992297569/artifacts":
                return self.artifacts
            if path == "actions/runs/52992297569/attempts/1/jobs":
                return self.jobs
            return self.collection(path, key)

        self.api.collection.side_effect = items
        self.request_fixture(claw=True)
        for role, failure in [("gateway", gateway), ("sandbox-browser", browser)]:
            status = "failure" if failure else "success"
            build = failure == "source"
            steps = [dict(name=f"Build {role} candidate", conclusion="failure" if build else "success"),
                     dict(name=f"Smoke test {role} candidate", conclusion="skipped" if build else status),
                     dict(name=f"Record {role} qualification", conclusion="success")]
            self.jobs.append(dict(self.job, id=500+len(self.jobs), name=poll.ROLES[role], steps=steps,
                                  head_sha=head, run_id=52992297569, conclusion=status))
            source = dict(commit="d"*40)
            if role == "gateway":
                source.update(base="ghcr.io/openclaw/openclaw:2026.12.25@" + self.intent["gateway_digest"])
            else:
                source.update(blob="c"*40)
                if not build:
                    source.update(base="debian:bookworm-slim@sha256:" + "e"*64, contract="test")
            report = dict(PR11, repository=poll.OPENCLAW, pr=52, head_sha=head, checkout_sha="a"*40,
                          workflow_sha="a"*40, run_id=52992297569, source=source, role=role,
                          workflow_ref=f"{poll.OPENCLAW}/{self.run_info['path']}@refs/pull/52/merge",
                          phase="build" if build else "test", outcome="failed" if failure else "passed",
                          image=f"openclaw-{role}:pr-52", expected_version="2026.12.25", test_path="tests/image-smoke.sh",
                          platforms={"linux/amd64": "skipped" if build else "failed" if failure else "passed"})
            if failure:
                report.update(failure_class=failure)
            self.artifacts.append(self.record(self.run_info, f"container-result-v1-{role}-52992297569-1",
                                              f"container-result-{role}.json", report))
        return config

    def test_matrix_dispatch_once(self):
        config = self.claw()
        with patch("sys.argv", ["poll.py", "--preview-container-builds", "--container-policy", str(config),
                                "--repo", poll.OPENCLAW]), patch.object(poll, "log") as log:
            poll.main()
        self.assertEqual(len(log.call_args.kwargs["matches"]), 1)
        self.assertFalse((self.home / ".local/state").exists())
        self.app.call.side_effect = [{"thread": {"id": THREAD}}, TimeoutError()]
        poll.run_container_subscription(poll.OPENCLAW, None)
        prompt = self.app.call.call_args.args[1]["input"][0]["text"]
        for item in ("container-result-v1-gateway-", "container-result-v1-sandbox-browser-", "Do not push"):
            self.assertIn(item, prompt)
        turn = {"id": "turn-1", "status": "completed", "items": [
            {"type": "userMessage", "content": [{"text": prompt}]}]}
        self.app.call.side_effect = [{"thread": {"turns": [turn]}}]
        poll.run_container_subscription(poll.OPENCLAW, None)
        poll.run_container_subscription(poll.OPENCLAW, None)
        self.assertEqual([call.args[0] for call in self.app.call.call_args_list],
                         ["thread/start", "turn/start", "thread/read"])

    def test_matrix_nonmatches(self):
        self.claw()
        candidate, = self.candidates()
        self.assertEqual(candidate["job_id"], 500)
        for obj, change in ((self.jobs[1], dict(run_attempt=2)), (self.jobs[0], dict(id=501)),
                            (self.jobs[0], dict(name=poll.ROLES["sandbox-browser"])),
                            (self.jobs[0]["steps"][1], dict(name="Smoke test sandbox candidate")),
                            (self.jobs[0]["steps"][1], dict(name="Exercise nested gateway and sandbox creation")),
                            (self.merged["tree"][-1], dict(mode="100755")), (self.current["tree"][-1], dict(sha="f"*40)),
                            (self.current["tree"][1], dict(sha="f"*40)), (self.run_info, dict(pull_requests=[])),
                            (self.run_info, dict(conclusion="success")), (self.pr["head"], dict(ref="ci/openclaw-2026.12.025")),
                            (self.change, dict(filename="Dockerfile"))):
            with self.subTest(change=change), patch.dict(obj, change):
                self.assertFalse(self.candidates())
        self.runs.append(dict(self.run_info, run_attempt=2, conclusion="success"))
        self.assertFalse(self.candidates())
        self.runs.pop()
        self.artifacts.append(self.artifacts[1])
        self.assertFalse(self.candidates())
        self.artifacts[:] = self.artifacts[:1]
        self.assertFalse(self.candidates())
        self.claw(None, "assertion")
        self.assertEqual(self.candidates()[0]["job_id"], 501)
        self.claw("assertion", None)
        self.assertEqual(self.candidates()[0]["job_id"], 500)
        self.intent["gateway_digest"] = "sha256:" + "f"*64
        self.requests.clear()
        self.record_request()
        self.assertFalse(self.candidates())
        # #37 shape: browser green, gateway base unavailable. Even
        # a claimed source rejection on the gateway cannot qualify.
        self.claw("source", None)
        self.assertFalse(self.candidates())

    def test_real_pr11_report_is_diagnostic(self):
        self.use_result()
        run = dict(self.run_info, id=PR11["run_id"], head_sha=PR11["head_sha"],
                   head_branch="feat/shared-container-build-test", conclusion="success")
        self.upload(PR11, run=run)
        self.api.collection.side_effect = None
        self.api.collection.return_value = self.artifacts
        report = poll.container_report(self.api, self.source, run)
        self.assertEqual(report, PR11)
        self.assertNotEqual(report["head_sha"], report["checkout_sha"])
        self.assertFalse(poll.repairable_result(report, self.source, self.pr, run))

    def test_classified_failures_and_dispatch_recheck(self):
        self.use_result()
        candidate, = self.candidates()
        self.assertEqual(candidate["key"], f"{poll.XERABORA}:10:{HEAD}")
        self.api.get.assert_any_call("actions/artifacts/18238725853/zip", limit=16384, download=True)
        with patch.object(poll, "log") as log:
            poll.run_container_subscription(poll.XERABORA, None, dry_run=True)
        log.assert_called_once_with("container_build_preview", repo=poll.XERABORA, matches=[candidate])
        self.assertFalse((self.home / ".local/state").exists())
        self.upload(dict(self.report, phase="test", failure_class="assertion",
                         platforms={"linux/amd64": "passed", "linux/arm64": "failed"}))
        self.assertEqual(self.candidates(), [candidate])
        self.artifacts.clear()
        poll.process_container(None, self.api, self.source, self.home, dict(candidate, phase="queued"), None)
        self.connect.assert_not_called()
        self.app.call.assert_not_called()

    def test_same_head_different_base_or_extra_files(self):
        self.use_result()
        candidate, = self.candidates()
        with patch.dict(self.parents[0], sha="d" * 40):
            self.assertEqual(self.candidates(), [])
        self.files.append({"filename": ".github/actions/build-test/smoke-test.sh"})
        self.assertEqual(self.candidates(), [])
        self.files.pop()
        get_object = self.api.get_object.side_effect
        for update in ({"merge_commit_sha": "d" * 40}, {"base": dict(self.pr["base"], sha="e" * 40)}):
            with self.subTest(update=update):
                snapshots = iter([self.pr, dict(self.pr, **update)])
                self.api.get_object.side_effect = lambda path: next(snapshots) if path == "pulls/10" else get_object(path)
                poll.process_container(None, self.api, self.source, self.home, dict(candidate, phase="queued"), None)
                self.connect.assert_not_called()

    def test_no_fallback_for_unclassified_or_inconsistent_failure(self):
        self.use_result()
        for change in ({"failure_class": "transport"}, {"phase": "setup"}, {"failure_class": "assertion"},
                       {"platforms": {"linux/amd64": "skipped"}}, {"schema": "container-result.v2"},
                       {"outcome": "passed"}, {"job": "publish"}, {"workflow_sha": HEAD}, {"checkout_sha": HEAD},
                       {"pr": 11}, {"head_sha": PR11["head_sha"]}, {"attempt": True}, {"attempt": 2},
                       {"run_id": PR11["run_id"]}, {"expected_version": "v2.8.0"}, {"role": "other"},
                       {"source": {"commit": "e"*40}}, {"source_commits": {"linux/amd64": "e"*40}}):
            with self.subTest(change=change):
                self.upload(dict(self.report, **change))
                self.assertEqual(self.candidates(), [])
        self.report.pop("failure_class")
        self.upload(self.report)
        self.assertEqual(self.candidates(), [])

    def test_unrelated_workflow_change_preserves_eligibility(self):
        self.use_result()
        self.tree["tree"].append({"path": ".github/workflows/promote.yml", "type": "blob", "sha": "d" * 40})
        self.assertEqual(len(self.candidates()), 1)
        with patch.dict(self.tree["tree"][1], sha="d" * 40):
            self.assertEqual(self.candidates(), [])
        with patch.dict(self.tree, truncated=True):
            self.assertEqual(self.candidates(), [])
        self.tree["tree"].pop(0)
        self.assertEqual(self.candidates(), [])

    def test_ambiguous_or_untrusted_producer(self):
        config = self.use_result()
        for obj, change in ((self.run_info, {"actor": {"id": 42}}), (self.pr, {"user": {"id": 42}}),
                            (self.run_info, {"triggering_actor": {"id": 42}}),
                            (self.tree["tree"][0], {"sha": "d" * 40}), (self.pr, {"merge_commit_sha": None}),
                            (self.run_info, {"pull_requests": self.run_info["pull_requests"] * 2}),
                            (self.job, {"steps": self.job["steps"] * 2}),
                            (self.artifacts[0]["workflow_run"], {"head_sha": PR11["head_sha"]}),
                            (self.artifacts[0], {"expired": True}), (self.artifacts[0], {"digest": ""})):
            with self.subTest(change=change), patch.dict(obj, change):
                self.assertEqual(self.candidates(), [])
        for items in (self.jobs, self.artifacts):
            items.append(items[0])
            self.assertEqual(self.candidates(), [])
            items.pop()
        config.write_text(json.dumps({poll.XERABORA: {"result_contract": "container-result.v1"}}))
        with self.assertRaises(poll.InvalidRequest):
            poll.container_source(poll.XERABORA, "main")

    def test_bad_report_payload(self):
        self.use_result()
        self.upload(self.report, filename="../container-result-xerabora.json")
        self.assertEqual(self.candidates(), [])
        for data in ("{", "x" * 4097, "[]", '{"pr":42,' + json.dumps(self.report)[1:]):
            self.upload(data)
            self.assertEqual(self.candidates(), [])

    def test_moving_pin_is_not_an_in_place_upgrade(self):
        for gap in (" FROM alpine AS runtime\n", "@@ -50,2 +49,3 @@\n", "+ARG OTHER=x\n"):
            with self.subTest(gap=gap):
                self.change["patch"] = f"@@ -1,3 +1,3 @@\n-ARG UPSTREAM_REF=v2.8.0\n{gap}+ARG UPSTREAM_REF=v3.0.0"
                self.assertEqual(self.candidates(), [])

    def test_same_repo_current_pin_only(self):
        self.assertEqual(self.candidates()[0]["tag"], "v3.0.0")
        for obj, changes in (
            (self.pr, {"draft": True}), (self.pr, {"state": "closed"}),
            (self.pr["head"], {"repo": {"full_name": "fork/docker-xerabora"}}),
            (self.pr["base"], {"ref": "dev"}), (self.pr["head"], {"ref": "feature/v3.0.0"}),
            (self.change, {"filename": "README.md"}), (self.change, {"additions": 2}),
            (self.change, {"patch": "-ARG UPSTREAM_REF=v4.0.0\n+ARG UPSTREAM_REF=v3.0.0"}),
            (self.change, {"patch": "-ARG UPSTREAM_REF=v2.8.0\n+ARG UPSTREAM_REF=v3.0.1"}),
        ):
            with self.subTest(changes=changes), patch.dict(obj, changes):
                self.assertEqual(self.candidates(), [])

    def test_only_failure_of_configured_step_in_current_attempt(self):
        for obj, changes in (
            (self.run_info, {"head_sha": "b" * 40}), (self.run_info, {"event": "push"}),
            (self.run_info, {"path": ".github/workflows/update-check.yml"}),
            (self.run_info, {"pull_requests": []}), (self.run_info, {"conclusion": "cancelled"}),
            (self.run_info, {"head_repository": {"full_name": "fork/project"}}),
            (self.job, {"name": "Deploy"}), (self.job, {"run_attempt": 2}),
            (self.job["steps"][0], {"name": "Run actions/checkout@abc"}),
            (self.job["steps"][0], {"conclusion": "skipped"}),
        ):
            with self.subTest(changes=changes), patch.dict(obj, changes):
                self.assertEqual(self.candidates(), [])
        for newer in (dict(self.run_info, run_attempt=2, conclusion="success"),
                      dict(self.run_info, id=51964500393, status="in_progress", conclusion=None)):
            self.runs = [newer, self.run_info]
            self.assertEqual(self.candidates(), [])

    def test_configurable_wrapper_and_step(self):
        config = self.home / ".config/github-event-tasks/container-builds.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({REPO: {"branch_prefix": "updates/", "version_arg": "VERSION",
                                             "step": "Build image"}}))
        self.source = poll.container_source(REPO, "main")
        self.pr["head"]["ref"] = self.run_info["head_branch"] = "updates/v3.0.0"
        self.change["patch"] = self.change["patch"].replace("UPSTREAM_REF", "VERSION")
        self.job["steps"][0]["name"] = "Build image"
        self.assertEqual(len(self.candidates()), 1)

    def test_preview_and_restart_after_lost_turn_response(self):
        with patch.object(poll, "installation_github", return_value=self.api) as client, \
                patch("sys.argv", ["github-event-tasks", "--preview-container-builds", "--repo", REPO]):
            poll.main()
        client.assert_called_once_with(REPO, poll.CONTAINER_READ)
        self.assertFalse((self.home / ".local/state").exists())
        self.app.call.assert_not_called()
        self.app.call.side_effect = [{"thread": {"id": THREAD}}, TimeoutError()]
        poll.run_container_subscription(REPO, None)
        prompt = self.app.call.call_args.args[1]["input"][0]["text"]
        self.assertIn("actions/runs/51964500392/job/160665029678", prompt)
        self.assertIn(HEAD, prompt)
        self.assertIn("Do not push", prompt)
        turn = {"id": "turn-1", "status": "completed", "items": [
            {"type": "userMessage", "content": [{"text": prompt}]}]}
        self.app.call.side_effect = [{"thread": {"turns": [turn]}}]
        self.run_info["run_attempt"] = self.job["run_attempt"] = 2
        poll.run_container_subscription(REPO, None)
        poll.run_container_subscription(REPO, None)
        self.assertEqual([call.args[0] for call in self.app.call.call_args_list],
                         ["thread/start", "turn/start", "thread/read"])

    def test_changed_head_prevents_dispatch(self):
        self.api.get_object.side_effect = [self.repo, dict(self.pr, head=dict(self.pr["head"], sha="f" * 40))]
        poll.run_container_subscription(REPO, None)
        self.app.call.assert_not_called()

    def test_denied_cleanup_uses_no_workspace_credential_or_local_cleanup(self):
        merged = dict(self.pr, state="closed", merged=True, merge_commit_sha="f" * 40)
        self.api.get_object.side_effect = None
        self.api.get_object.return_value = merged
        request = {"key": "fixture", "number": 10, "branch": self.pr["head"]["ref"],
                   "phase": "completed", "thread_id": THREAD}
        denial = poll.GitHubError("GitHub API HTTP 403", status=403)
        with (patch.object(poll, "installation_github", side_effect=denial) as credential,
              patch.object(poll, "workspace_github") as workspace, patch.object(poll, "cleanup_task") as cleanup,
              patch.object(poll, "trunk_ci_green", return_value=True), patch.object(poll, "transition") as transition):
            with self.assertRaisesRegex(poll.GitHubError, "403"):
                poll.process_container(None, self.api, self.source, self.home, request, None)
        credential.assert_called_once_with(REPO, poll.CONTENTS_WRITE)
        workspace.assert_not_called()
        cleanup.assert_not_called()
        transition.assert_not_called()

    def test_draft_before_dispatch_can_become_ready_on_the_same_head(self):
        draft = dict(self.pr, draft=True)
        with patch.object(self.api, "get_object", side_effect=[self.repo, self.pr, draft]):
            poll.run_container_subscription(REPO, None)
        with patch.dict(self.pr, draft=True):
            poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "queued"})
        self.app.call.assert_not_called()
        self.app.call.side_effect = [{"thread": {"id": THREAD}}, {"turn": {"id": "t"}}, {}]
        poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "running"})

    def test_disconnect_does_not_strand_next_request(self):
        first, = self.candidates()
        second = dict(first, number=11, key=f"{REPO}:11:{HEAD}")
        self.api.get_object.side_effect = lambda path="": (
            dict(self.pr, number=int(path.split("/")[1])) if path else self.repo)
        self.app.call.side_effect = poll.WebSocketException("disconnected")
        with patch.object(poll, "container_candidates", return_value=[first, second]), \
                patch.object(poll, "release_bump", return_value=True), \
                patch.object(poll, "container_failure", return_value=(51964500392, 1, 160665029678)):
            self.server.side_effect = [self.app, ConnectionRefusedError()]
            poll.run_container_subscription(REPO, None)
            self.assertEqual(self.phases(), {10: "creating_thread", 11: "queued"})
            self.assertEqual(self.connect.call_count, 2)
            self.assertEqual(self.app.call.call_count, 1)
            self.server.side_effect = None
            self.app.find_thread.return_value = THREAD
            self.app.call.side_effect = [
                {"data": [THREAD]}, {"turn": {"id": "first"}}, {},
                {"thread": {"id": "b" * 8 + THREAD[8:]}}, {"turn": {"id": "second"}}, {}]
            poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "running", 11: "running"})
        starts = [call for call in self.app.call.call_args_list if call.args[0] == "thread/start"]
        self.assertEqual(len(starts), 2)
        self.assertNotEqual(starts[0].args[1]["cwd"], starts[1].args[1]["cwd"])

    def rejected_start(self, *, turn=False, code=-32001):
        ws = Mock()
        replies = [{"id": 1, "result": {}}]
        if turn:
            replies.append({"id": 2, "result": {"thread": {"id": THREAD}}})
        replies.append({"id": len(replies) + 1, "error": {"code": code, "message": "sensitive detail"}})
        ws.recv.side_effect = map(json.dumps, replies)
        self.server.return_value = RealAppServer(ws)
        with patch.object(poll, "log") as log:
            poll.run_container_subscription(REPO, None)
        self.assertNotIn("sensitive detail", str(log.call_args_list))
        self.server.return_value = self.app
        return json.loads(ws.send.call_args.args[0])["method"]

    def test_rejected_thread_backs_off_across_restarts_and_rechecks_failure(self):
        with patch.object(poll.time, "time", return_value=10000) as clock:
            self.assertEqual(self.rejected_start(), "thread/start")
            self.assertEqual(self.phases(), {10: "queued"})
            poll.run_container_subscription(REPO, None)
            self.assertEqual(self.connect.call_count, 1)
            clock.return_value += 900
            self.assertEqual(self.rejected_start(), "thread/start")
            clock.return_value += 899
            poll.run_container_subscription(REPO, None)
            self.assertEqual(self.connect.call_count, 2)
            clock.return_value += 901
            with patch.dict(self.run_info, conclusion="success"):
                poll.run_container_subscription(REPO, None)
            self.assertEqual(self.connect.call_count, 2)
            self.run_info["run_attempt"] = self.job["run_attempt"] = 2
            self.app.call.side_effect = [{"thread": {"id": THREAD}}, {"turn": {"id": "t"}}, {}]
            poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "running"})
        self.assertIn("attempt 2", self.app.call.call_args_list[1].args[1]["input"][0]["text"])
        self.app.find_thread.assert_not_called()

    def test_rejected_turn_waits_for_ready_pr_and_reuses_confirmed_thread(self):
        with patch.object(poll.time, "time", return_value=10000) as clock:
            self.assertEqual(self.rejected_start(turn=True), "turn/start")
            self.assertEqual(self.phases(), {10: "thread_ready"})
            poll.run_container_subscription(REPO, None)
            clock.return_value += 900
            with patch.dict(self.pr, draft=True):
                poll.run_container_subscription(REPO, None)
            self.assertEqual(self.connect.call_count, 1)
            self.app.call.side_effect = [{"data": []}, {}, {"turn": {"id": "t"}}, {}]
            poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "running"})
        self.assertEqual([call.args[0] for call in self.app.call.call_args_list],
                         ["thread/loaded/list", "thread/resume", "turn/start", "thread/name/set"])
        self.assertEqual(self.app.call.call_args_list[2].args[1]["threadId"], THREAD)

    def test_unconfirmed_rpc_error_still_requires_reconciliation(self):
        self.rejected_start(code=-32000)
        self.app.find_thread.return_value = None
        poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "creating_thread"})
        self.app.find_thread.assert_called_once()
        self.app.call.assert_not_called()

    def test_partial_discovery_cannot_dispatch_a_queued_request(self):
        with patch.object(self.api, "get_object", side_effect=[self.repo, dict(self.pr, draft=True)]):
            poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "queued"})

        def partial_page():
            yield self.pr
            raise poll.GitHubError("GitHub API HTTP 503", status=503)

        self.api.collection.side_effect = lambda path, key=None: (
            partial_page() if path.startswith("pulls?") else self.collection(path, key))
        poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "queued"})
        self.connect.assert_not_called()

    def test_github_outage_reconciles_native_state_without_authorizing_a_turn(self):
        self.app.call.side_effect = TimeoutError()
        poll.run_container_subscription(REPO, None)
        self.app.find_thread.return_value = THREAD
        unavailable = poll.GitHubError("GitHub API HTTP 503", status=503)
        with patch.object(self.api, "get_object", side_effect=unavailable):
            poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "thread_ready"})
        self.assertEqual(self.app.call.call_count, 1)
        with patch.dict(self.pr, draft=True):
            poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "thread_ready"})
        self.app.call.side_effect = [{"data": [THREAD]}, TimeoutError()]
        poll.run_container_subscription(REPO, None)
        prompt = self.app.call.call_args.args[1]["input"][0]["text"]
        turn = {"id": "t", "status": "inProgress", "items": [
            {"type": "userMessage", "content": [{"text": prompt}]}]}
        self.app.call.side_effect = None
        self.app.call.return_value = {"thread": {"turns": [turn]}}
        with patch.object(self.api, "collection", side_effect=unavailable):
            poll.run_container_subscription(REPO, None)
            self.assertEqual(self.phases(), {10: "running"})
            turn["status"] = "completed"
            poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "completed"})
        self.assertEqual([call.args[0] for call in self.app.call.call_args_list],
                         ["thread/start", "thread/loaded/list", "turn/start", "thread/read", "thread/read"])

    def use_installation_credentials(self):
        config = self.home / ".config/github-event-tasks"
        config.mkdir(parents=True)
        for name, content in (("dependabot-app-id", "123"), ("dependabot-app.pem", "test fixture")):
            path = config / name
            path.write_text(content)
            path.chmod(0o600)
        self.client.side_effect = real_installation_github

    def test_installation_lookup_outage_still_reconciles_accepted_turn(self):
        self.app.call.side_effect = [{"thread": {"id": THREAD}}, TimeoutError()]
        poll.run_container_subscription(REPO, None)
        self.assertEqual(self.phases(), {10: "starting_turn"})
        prompt = self.app.call.call_args.args[1]["input"][0]["text"]
        turn = {"id": "accepted", "status": "completed", "items": [
            {"type": "userMessage", "content": [{"text": prompt}]}]}
        self.app.call.side_effect = None
        self.app.call.return_value = {"thread": {"turns": [turn]}}
        self.use_installation_credentials()
        with (patch.object(poll.subprocess, "run", return_value=Mock(returncode=0, stdout=b"signature")),
              patch.object(poll, "build_opener") as opener, patch.object(poll, "log") as log):
            opener.return_value.open.side_effect = HTTPError("", 503, "", {}, io.BytesIO())
            poll.poll_subscriptions({REPO: {poll.CONTAINER_EVENT}}, None, None)
        self.assertEqual(self.phases(), {10: "completed"})
        self.assertEqual([call.args[0] for call in self.app.call.call_args_list],
                         ["thread/start", "turn/start", "thread/read"])
        self.assertTrue(opener.return_value.open.call_args.args[0].full_url.endswith(f"/repos/{REPO}/installation"))
        log.assert_any_call("github_discovery_failed", repo=REPO, reason="GitHub API HTTP 503")

    def test_signing_timeout_does_not_stop_later_subscriptions(self):
        self.use_installation_credentials()
        merge_handler = Mock()
        subscriptions = {REPO: {poll.CONTAINER_EVENT}, "z/next": {poll.MERGE_EVENT}}
        with (patch.dict(poll.HANDLERS, {poll.MERGE_EVENT: merge_handler}),
              patch.object(poll.subprocess, "run", side_effect=subprocess.TimeoutExpired("openssl", 15)),
              patch.object(poll, "log") as log):
            poll.poll_subscriptions(subscriptions, None, "fixture")
        merge_handler.assert_called_once()
        self.assertEqual(merge_handler.call_args.args[0].repo, "z/next")
        log.assert_any_call("subscription_failed", repo=REPO, event_type=poll.CONTAINER_EVENT,
                            reason="GitHub App JWT signing timed out")
