"""Trace locked npm and pnpm occurrences to their declared root dependencies."""

import json
from collections import defaultdict, deque
from dataclasses import dataclass

import yaml
from semantic_version import NpmSpec, Version

from alert_graph import DEPENDENCIES, NAME, NPM, PNPM, LockLoader, graph, unique, vulnerable
from poll import InvalidRequest


@dataclass
class LockPaths:
    packages: dict
    edges: dict
    roots: dict


def root_specs(manifest):
    result = {}
    for section in DEPENDENCIES:
        for name, spec in manifest.get(section, {}).items():
            if name in result:
                raise InvalidRequest(f"ambiguous direct dependency {name}")
            result[name] = (section, spec)
    return result


def npm_v1_entries(tree, parent=""):
    for name, entry in tree.items():
        path = f"{parent}node_modules/{name}"
        yield path, entry
        yield from npm_v1_entries(entry.get("dependencies", {}), f"{path}/")


def npm_paths(lock, declared):
    legacy = lock["lockfileVersion"] == 1
    entries = dict(npm_v1_entries(lock["dependencies"])) if legacy else {
        path: entry for path, entry in lock["packages"].items() if path
    }
    packages = {path: (entry.get("name", path.rsplit("node_modules/", 1)[1]), Version(entry["version"]))
                for path, entry in entries.items()}

    def dependency(parent, name):
        while parent:
            key = f"{parent}/node_modules/{name}"
            if key in entries:
                return key
            parent = parent[:parent.rfind("node_modules/")].rstrip("/")
        key = f"node_modules/{name}"
        return key if key in entries else None

    edges = {}
    for path, entry in entries.items():
        if legacy:
            names = set(entry.get("requires", {})) | set(entry.get("dependencies", {}))
            # A v1 requires map does not distinguish omitted optional packages.
            required = set()
        else:
            optional = set(entry.get("optionalDependencies", {}))
            required = set(entry.get("dependencies", {})) - optional
            names = required | optional | set(entry.get("peerDependencies", {}))
        children = {name: child for name in names if (child := dependency(path, name))}
        if missing := required - children.keys():
            raise InvalidRequest(f"unresolved npm dependency {sorted(missing)[0]} under {path}")
        edges[path] = sorted(set(children.values()))
    roots = {}
    for name, (section, spec) in declared.items():
        node = dependency("", name)
        if node is None and section == "optionalDependencies":
            continue
        if node not in packages or not NpmSpec(spec).match(packages[node][1]):
            raise InvalidRequest(f"lockfile does not resolve declared dependency {name}")
        roots[name] = (node,)
    return LockPaths(packages, edges, roots)


def pnpm_paths(text, declared):
    packages, edges, roots = {}, {}, defaultdict(list)
    for index, document in enumerate(yaml.load_all(text, Loader=LockLoader)):
        snapshots = document["snapshots"]
        prefix = f"{index}:"

        def dependency(name, reference):
            if not isinstance(reference, str):
                raise InvalidRequest("invalid pnpm dependency reference")
            alias = reference.removeprefix("npm:")
            identity, separator, _ = alias.split("(", 1)[0].rpartition("@")
            qualified = separator and NAME.fullmatch(identity)
            key = alias if qualified else f"{name}@{reference}"
            return prefix + key if key in snapshots else None

        for key, fields in snapshots.items():
            name, version = key.split("(", 1)[0].rsplit("@", 1)
            if not NAME.fullmatch(name):
                raise InvalidRequest("invalid pnpm package name")
            node = prefix + key
            packages[node] = name, Version(version)
            children = set()
            for section in ("dependencies", "optionalDependencies"):
                for child, reference in fields.get(section, {}).items():
                    target = dependency(child, reference)
                    if target is None and section == "dependencies":
                        raise InvalidRequest(f"unresolved pnpm dependency {child} under {name}")
                    if target is not None:
                        children.add(target)
            edges[node] = sorted(children)
        importer = document["importers"]["."]
        for name, (section, spec) in declared.items():
            entry = importer.get(section, {}).get(name)
            if entry is None:
                continue
            node = dependency(name, entry["version"])
            if node is None and section == "optionalDependencies":
                continue
            if (node not in packages or entry.get("specifier") != spec
                    or not NpmSpec(spec).match(packages[node][1])):
                raise InvalidRequest(f"lockfile does not resolve declared dependency {name}")
            roots[name].append(node)
    if missing := {name for name, (section, _) in declared.items()
                   if section != "optionalDependencies" and name not in roots}:
        raise InvalidRequest(f"lockfile does not resolve declared dependency {sorted(missing)[0]}")
    return LockPaths(packages, edges, dict(roots))


def lock_paths(path, text, manifest):
    # Keep the existing resolver's format, workspace and registry trust boundaries.
    graph(path, text)
    try:
        declared = root_specs(manifest)
        if path == NPM:
            return npm_paths(json.loads(text, object_pairs_hook=unique), declared)
        if path == PNPM:
            return pnpm_paths(text, declared)
        raise InvalidRequest("unsupported lockfile for planning")
    except (AttributeError, KeyError, TypeError, ValueError, yaml.YAMLError, RecursionError) as exc:
        raise InvalidRequest("cannot trace exact lockfile dependencies") from exc


def paths_from_roots(lock, targets):
    """One shortest trace per root and resolved instance, plus immediate parents."""
    traces, parents = defaultdict(list), defaultdict(set)
    for node, children in lock.edges.items():
        for target in targets.intersection(children):
            parents[target].add(node)
    for root, starts in sorted(lock.roots.items()):
        previous = dict.fromkeys(starts)
        queue = deque(starts)
        while queue:
            node = queue.popleft()
            for child in lock.edges[node]:
                if child not in previous:
                    previous[child] = node
                    queue.append(child)
        for target in sorted(targets.intersection(previous)):
            chain, node = [], target
            while node is not None:
                chain.append(node)
                node = previous[node]
            traces[target].append((root, list(reversed(chain))))
    return traces, parents


def trace_alerts(lock, records):
    def label(node):
        name, version = lock.packages[node]
        return f"{name}@{version}"

    matches = {}
    for item in records:
        matches[item["number"]] = [node for node, (name, version) in lock.packages.items()
                                   if name == item["name"] and vulnerable(version, item["range"])]
    traces, parents = paths_from_roots(lock, {node for nodes in matches.values() for node in nodes})
    return [{
        "alert": item["number"],
        "advisory": item["ghsa"],
        "package": item["name"],
        "patched": item["patched"],
        "instances": [{
            "lock_key": node,
            "version": str(lock.packages[node][1]),
            "parents": sorted({label(parent) for parent in parents[node]}),
            "paths": [{"root": root, "chain": [label(edge) for edge in chain]}
                      for root, chain in traces[node]],
        } for node in sorted(matches[item["number"]])],
    } for item in records]
