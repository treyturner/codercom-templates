"""Resolve compatible registry updates without running code from a checkout."""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import yaml

from alert_graph import DEPENDENCIES, LockLoader, NAME, NPM, graph, improvements, unique
from poll import HOME, InvalidRequest


class ResolverUnavailable(InvalidRequest):
    """A later poll can retry after a toolchain or registry failure."""


def validate_manifest(manifest):
    if manifest.get("workspaces") or manifest.get("overrides") or manifest.get("pnpm"):
        raise InvalidRequest("workspace or custom resolution policy requires review")
    for section in (*DEPENDENCIES, "peerDependencies"):
        for name, spec in manifest.get(section, {}).items():
            if not NAME.fullmatch(name) or not re.fullmatch(r"[~^]?[0-9]+\.[0-9]+\.[0-9]+", spec):
                raise InvalidRequest("unsupported root package specifier")


def resolve(path, manifest_text, original, workspace, names):
    manifest = json.loads(manifest_text, object_pairs_hook=unique)
    validate_manifest(manifest)
    before = graph(path, original)
    if not names or not all(NAME.fullmatch(name) and name in before for name in names):
        raise InvalidRequest("invalid update targets")
    node = HOME / ".local/share/mise/installs/node"
    runtime = (manifest.get("engines") or {}).get("node", "global")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", runtime):
        runtime = "global"
    binaries = node / runtime / "bin"
    if not (binaries / "node").is_file():
        raise ResolverUnavailable("install the declared Node runtime in mise")
    with tempfile.TemporaryDirectory(prefix="alert-resolve-") as scratch:
        root = Path(scratch)
        env = {"HOME": scratch, "CI": "1", "PATH": f"{binaries}:{os.defpath}",
               "npm_config_ignore_scripts": "true", "npm_config_registry": "https://registry.npmjs.org/"}
        (root / "package.json").write_text(manifest_text)
        (root / path).write_text(original)
        if path == NPM:
            if not re.fullmatch(r"npm(@[0-9]+\.[0-9]+\.[0-9]+)?", manifest.get("packageManager", "npm")):
                raise InvalidRequest("package manager does not match npm lock")
            version = json.loads(original)["lockfileVersion"]
            command = [str(binaries / "npm"), "update", "--ignore-scripts", "--no-audit", "--no-fund",
                       "--package-lock-only", f"--lockfile-version={version}"]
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
            command = [str(binaries / "node"), str(executable), "update", "--depth", str(len(before)),
                       "--lockfile-only", "--ignore-scripts"]
        # The Coder script owns the overall deadline. Never pass repository config,
        # GitHub credentials or the workspace environment through to the resolver.
        result = subprocess.run([*command, *sorted(names)], cwd=root, env=env, capture_output=True)
        if result.returncode:
            raise ResolverUnavailable(f"lockfile resolver failed ({result.returncode}), check registry access and toolchain")
        if json.loads((root / "package.json").read_text()) != manifest:
            raise InvalidRequest("manifest changes require review")
        return (root / path).read_text()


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
