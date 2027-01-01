"""Resolve compatible registry updates without running code from a checkout."""

import json
import os
import re
import signal
import subprocess
import tempfile
from pathlib import Path

import yaml

from alert_graph import DEPENDENCIES, LockLoader, NAME, NPM, graph, improvements, unique
from poll import HOME, InvalidRequest, operation_timeout


class ResolverUnavailable(InvalidRequest):
    """A later poll can retry after a toolchain or registry failure."""


def validate_manifest(manifest):
    if manifest.get("workspaces") or manifest.get("overrides") or manifest.get("pnpm"):
        raise InvalidRequest("workspace or custom resolution policy requires review")
    for section in (*DEPENDENCIES, "peerDependencies"):
        for name, spec in manifest.get(section, {}).items():
            if not NAME.fullmatch(name) or not re.fullmatch(r"[~^]?[0-9]+\.[0-9]+\.[0-9]+", spec):
                raise InvalidRequest("unsupported root package specifier")


def node_binaries(manifest):
    # The worker may run inside an unrelated checkout. Consult only workspace
    # configuration, without inheriting project files, PATH or mise overrides.
    command = ["/usr/bin/mise", "which", "node"]
    engine = (manifest.get("engines") or {}).get("node", "")
    if isinstance(engine, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", engine):
        command.extend(["--tool", f"node@{engine}"])
    try:
        result = subprocess.run(command, cwd="/", env={"HOME": str(HOME), "PATH": os.defpath, "MISE_OFFLINE": "1"},
                                capture_output=True, text=True, timeout=operation_timeout(10))
    except subprocess.TimeoutExpired as exc:
        raise ResolverUnavailable("mise runtime lookup timed out") from exc
    except OSError as exc:
        raise ResolverUnavailable("check the workspace mise installation") from exc
    node = Path(result.stdout.strip())
    if (result.returncode or not node.is_absolute() or node.name != "node"
            or not node.is_file() or not os.access(node, os.X_OK)):
        raise ResolverUnavailable("install the declared or globally configured Node runtime in mise")
    return node.parent


def resolve(path, manifest_text, original, workspace, names, *, reconcile_manifest=False):
    manifest = json.loads(manifest_text, object_pairs_hook=unique)
    validate_manifest(manifest)
    before = graph(path, original)
    if not names or not all(NAME.fullmatch(name) and name in before for name in names):
        raise InvalidRequest("invalid update targets")
    binaries = node_binaries(manifest)
    with tempfile.TemporaryDirectory(prefix="alert-resolve-") as scratch:
        root = Path(scratch)
        env = {"HOME": scratch, "CI": "1", "PATH": f"{binaries}:{os.defpath}",
               "npm_config_ignore_scripts": "true", "npm_config_registry": "https://registry.npmjs.org/"}
        (root / "package.json").write_text(manifest_text)
        (root / path).write_text(original)
        if path == NPM:
            if not re.fullmatch(r"npm(@[0-9]+\.[0-9]+\.[0-9]+)?", manifest.get("packageManager", "npm")):
                raise InvalidRequest("package manager does not match npm lock")
            if not os.access(binaries / "npm", os.X_OK):
                raise ResolverUnavailable("install npm alongside the selected Node runtime")
            version = json.loads(original)["lockfileVersion"]
            command = [str(binaries / "npm"), "install" if reconcile_manifest else "update",
                       "--ignore-scripts", "--no-audit", "--no-fund",
                       "--package-lock-only", f"--lockfile-version={version}"]
            if reconcile_manifest:
                command.append("--strict-peer-deps")
        else:
            manager = re.fullmatch(r"pnpm@(\d+\.\d+\.\d+)", manifest.get("packageManager", ""))
            if not manager:
                raise InvalidRequest("pnpm requires a pinned packageManager")
            executable = HOME / ".cache/node/corepack/v1/pnpm" / manager[1] / "bin/pnpm.mjs"
            if not executable.is_file():
                raise ResolverUnavailable("cache the declared pnpm version with Corepack")
            if workspace:
                settings = yaml.load(workspace, Loader=LockLoader)
                if set(settings) - {"strictPeerDependencies", "allowBuilds", "packageExtensions"}:
                    raise InvalidRequest("custom pnpm configuration requires review")
                for extension in settings.get("packageExtensions", {}).values():
                    if set(extension) - set(DEPENDENCIES):
                        raise InvalidRequest("custom package extension requires review")
                    validate_manifest(extension)
                (root / "pnpm-workspace.yaml").write_text(workspace)
            command = [str(binaries / "node"), str(executable)]
            command.extend(["install", "--no-frozen-lockfile", "--strict-peer-dependencies"] if reconcile_manifest
                           else ["update", "--depth", str(len(before))])
            command.extend(["--lockfile-only", "--ignore-scripts"])
        run_resolver(command if reconcile_manifest else [*command, *sorted(names)], root, env)
        if json.loads((root / "package.json").read_text()) != manifest:
            raise InvalidRequest("manifest changes require review")
        return (root / path).read_text()


def run_resolver(command, root, env):
    # Use only the isolated registry configuration and bound the subprocess
    # group so a child cannot outlive its scratch directory after timeout.
    timeout = operation_timeout(60)
    with subprocess.Popen(command, cwd=root, env=env, start_new_session=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise ResolverUnavailable("lockfile resolver timed out, check registry access and toolchain") from exc
    if code:
        raise ResolverUnavailable(f"lockfile resolver failed ({code}), check registry access and toolchain")


def candidate(plan):
    path = plan["path"]
    text = resolve(path, plan["manifest"], plan["lock"], plan["workspace"], plan["targets"])
    after = graph(path, text)
    before = graph(path, plan["lock"])
    if not all(name in after for section in DEPENDENCIES
               for name in json.loads(plan["manifest"]).get(section, {})):
        raise InvalidRequest("incomplete root dependency graph")
    for name in plan["reserved"]:
        if before.get(name) != after.get(name):
            raise InvalidRequest("update overlaps an existing dependency PR")
    fixed = improvements(plan["alerts"], before, after)
    if not set(fixed) - set(plan["covered"]):
        raise InvalidRequest("no compatible lock-only fix, review parent or major updates")
    return text, fixed
