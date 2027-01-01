# /// script
# requires-python = ">=3.11"
# dependencies = ["websockets==15.0.1", "PyYAML==6.0.3", "semantic-version==2.10.0"]
# ///
"""Plan a local, human-reviewed npm or pnpm alert repair against a frozen base."""

import argparse
import difflib
import json
import re
import sys
from contextlib import redirect_stdout
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, build_opener

from semantic_version import NpmSpec, Version

import alerts
from alert_graph import NAME, affected, content, graph, improvements, unique
from alert_paths import lock_paths, root_specs, trace_alerts
from alert_repair import resolve, validate_manifest
from alert_review import added_versions, reviewed_advisories_for_versions
from poll import ALERT_READ, GitHubError, InvalidRequest, NoRedirect, operation_timeout, time_budget, valid_repo


def published_version(name, version):
    request = Request(f"https://registry.npmjs.org/{quote(name, safe='')}/{version}",
                      headers={"Accept": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=operation_timeout(12)) as response:
            raw = response.read(262145)
    except (URLError, OSError) as exc:
        raise InvalidRequest(f"cannot verify npm release {name}@{version}") from exc
    if len(raw) > 262144:
        raise InvalidRequest(f"oversized npm release metadata for {name}")
    release = json.loads(raw, object_pairs_hook=unique)
    if release.get("name") != name or release.get("version") != str(version) or release.get("deprecated"):
        raise InvalidRequest(f"unsupported or deprecated npm release {name}@{version}")
    return release


def version_bumps(arguments):
    updates = {}
    for argument in arguments:
        name, separator, version = argument.partition("=")
        if (not separator or not NAME.fullmatch(name) or name in updates
                or not re.fullmatch(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)", version)):
            raise InvalidRequest("each bump must be a distinct npm package and an exact stable version")
        updates[name] = Version(version)
    return updates


def object_spans(text, start=0):
    """Find JSON object value spans so the proposal preserves unrelated formatting."""
    decoder = json.JSONDecoder()
    whitespace = re.compile(r"[ \t\r\n]*")

    def skip(offset):
        return whitespace.match(text, offset).end()

    spans, offset = {}, skip(start) + 1
    while text[skip(offset)] != "}":
        key, end = decoder.raw_decode(text, skip(offset))
        begin = skip(skip(end) + 1)
        _, end = decoder.raw_decode(text, begin)
        spans[key] = (begin, end)
        offset = skip(end)
        if text[offset] == "}":
            break
        offset += 1
    return spans


def replace_root_specs(text, declarations, updates, *, preserve_ranges):
    sections = object_spans(text)
    changes = []
    for name, version in updates.items():
        section, old = declarations[name]
        begin, end = object_spans(text, sections[section][0])[name]
        prefix = old[0] if preserve_ranges and old.startswith(("^", "~")) else ""
        changes.append((begin, end, json.dumps(prefix + str(version))))
    for begin, end, replacement in sorted(changes, reverse=True):
        text = text[:begin] + replacement + text[end:]
    return text


def proposed_manifest(state, manifest, lock, traces, updates, rationale):
    declarations = root_specs(manifest)
    eligible_roots = {path["root"] for alert in traces for instance in alert["instances"] for path in instance["paths"]}
    if not set(updates).issubset(lock.roots):
        raise InvalidRequest("a proposed bump must be a resolved direct dependency")
    if any(not instance["paths"] for alert in traces for instance in alert["instances"]):
        raise InvalidRequest("some selected vulnerable copies could not be traced to a direct dependency")
    engine = (manifest.get("engines") or {}).get("node", "")
    releases = {}
    for name, version in updates.items():
        old = min(lock.packages[node][1] for node in lock.roots[name])
        if version <= max(lock.packages[node][1] for node in lock.roots[name]):
            raise InvalidRequest(f"{name} must advance the locked direct version")
        if (old.major != version.major or (old.major == 0 and old.minor != version.minor)) and not rationale:
            raise InvalidRequest(f"{name} crosses a compatibility boundary; document the reason and validate its consumers")
        release = published_version(name, version)
        node_range = (release.get("engines") or {}).get("node")
        if node_range and re.fullmatch(r"\d+\.\d+\.\d+", engine) and not NpmSpec(node_range).match(Version(engine)):
            raise InvalidRequest(f"{name}@{version} does not support the project's pinned Node runtime")
        releases[name] = release
    for name, release in releases.items():
        for peer, requirement in release.get("peerDependencies", {}).items():
            if peer not in lock.roots:
                # The strict resolver validates any transitive or optional peer.
                continue
            versions = [updates[peer]] if peer in updates else [lock.packages[node][1] for node in lock.roots[peer]]
            if not all(NpmSpec(requirement).match(version) for version in versions):
                raise InvalidRequest(f"{name} requires a compatible {peer} peer ({requirement}); plan them together")
    # A direct peer can be upgraded alongside a root that actually reaches the selected alerts.
    related = set(eligible_roots)
    while True:
        peers = {peer for name, release in releases.items() for peer in release.get("peerDependencies", {})
                 if name in related or peer in related}
        extended = related | peers | {name for name, release in releases.items()
                                      if peers.intersection(release.get("peerDependencies", {}))}
        if extended == related:
            break
        related = extended
    if not set(updates).issubset(related):
        raise InvalidRequest("the proposed group includes unrelated direct dependencies")
    return (replace_root_specs(state["manifest"], declarations, updates, preserve_ranges=True),
            replace_root_specs(state["manifest"], declarations, updates, preserve_ranges=False))


def inspect_group(state, selection):
    records = state["alerts"]
    if selection and selection - {record["number"] for record in records}:
        raise InvalidRequest("selected alert is outside the current repository lockfile")
    selected = [item for item in records if not selection or item["number"] in selection]
    manifest = json.loads(state["manifest"], object_pairs_hook=unique)
    validate_manifest(manifest)
    lock = lock_paths(state["path"], state["lock"], manifest)
    return manifest, lock, selected, trace_alerts(lock, selected)


def assess_candidate(state, manifest_text, lock_text, before, selection, updates=None):
    path, all_records = state["path"], state["alerts"]
    after = graph(path, lock_text)
    overlaps = set(state["reserved"]) | set(state.get("competing", ()))
    if overlaps.intersection(updates or {}) or any(before.get(name) != after.get(name) for name in overlaps):
        raise InvalidRequest("candidate overlaps a package reserved or changed by an existing PR")
    fixed = set(improvements(all_records, before, after))
    still_affected = affected(all_records, after)
    # The exact root graph also checks that the manifest actually resolves the requested group.
    lock = lock_paths(path, lock_text, json.loads(manifest_text, object_pairs_hook=unique))
    for name, version in (updates or {}).items():
        if name not in lock.roots or {lock.packages[node][1] for node in lock.roots[name]} != {version}:
            raise InvalidRequest(f"the resolver did not select exact root {name}@{version}")
    changed = added_versions(before, after)
    pairs = reviewed_advisories_for_versions(changed) if changed else []
    return {
        "clears": sorted(fixed.intersection(selection)),
        "also_clears": sorted(fixed - selection),
        "residual": sorted(still_affected),
        "residual_group": trace_alerts(lock, [r for r in all_records if r["number"] in selection & still_affected]),
        "reviewed_added_versions": pairs,
    }


def compare_candidates(state, selection, updates, rationale=None):
    manifest, lock, selected, traces = inspect_group(state, selection)
    applicable = [record for record, trace in zip(selected, traces)
                  if trace["instances"] and record["number"] not in state["covered"]]
    selection = {item["number"] for item in applicable}
    names = {item["name"] for item in applicable if item["patched"]}
    report = {"base": state["base"], "lockfile": state["path"], "intended": sorted(selection), "paths": traces,
              "covered_by_open_pr": sorted(state["covered"]), "options": {}}
    if not selection or not names:
        report["blocker"] = "selected group has no uncovered affected alert with a published patch"
        return report, None
    before = graph(state["path"], state["lock"])
    choices = []

    def evaluate(kind, manifest_text, changes=None, pinned_manifest=None):
        try:
            targets = set(changes) if changes else names
            lock_text = resolve(state["path"], pinned_manifest or manifest_text, state["lock"], state["workspace"],
                                targets, reconcile_manifest=bool(changes))
            if pinned_manifest is not None and pinned_manifest != manifest_text:
                # Reconcile ranges using the freshly pinned lock. Both managers keep a compatible locked root.
                lock_text = resolve(state["path"], manifest_text, lock_text, state["workspace"], targets,
                                    reconcile_manifest=True)
            if lock_text == state["lock"] and manifest_text == state["manifest"]:
                raise InvalidRequest("resolver did not change the frozen lockfile")
            info = assess_candidate(state, manifest_text, lock_text, before, selection, changes)
        except (GitHubError, InvalidRequest, ValueError) as exc:
            report["options"][kind] = {"blocker": str(exc)}
            return
        if info["clears"] == sorted(selection):
            choices.append((kind, manifest_text, lock_text))
        report["options"][kind] = info

    evaluate("lock_only", state["manifest"])
    if updates:
        try:
            proposal, pins = proposed_manifest(state, manifest, lock, traces, updates, rationale)
        except (GitHubError, InvalidRequest, ValueError) as exc:
            report["options"]["root_upgrade"] = {"blocker": str(exc)}
        else:
            evaluate("root_upgrade", proposal, updates, pins)
        report["proposed_root_versions"] = {k: str(v) for k, v in sorted(updates.items())}
        if rationale:
            report["compatibility_rationale"] = rationale
    if not choices:
        return report, None
    kind, proposed, lock_text = choices[0]
    report["selected"] = kind
    return report, {"package.json": proposed, state["path"]: lock_text}


def check_current(initial, latest):
    fields = ("id", "base", "target", "repo_id", "sources", "alerts")
    if not latest or any(initial[key] != latest[key] for key in fields):
        raise InvalidRequest("base, advisories or overlapping pull requests changed during planning")


def protect_competing_manifests(api, state):
    original = root_specs(json.loads(state["manifest"], object_pairs_hook=unique))
    names = set(state["competing"])
    for head in state["sources"].values():
        proposed = root_specs(json.loads(content(api, "package.json", head), object_pairs_hook=unique))
        names.update(name for name in original.keys() | proposed.keys() if original.get(name) != proposed.get(name))
    state["competing"] = sorted(names)


def patch_text(state, files):
    originals = {"package.json": state["manifest"], state["path"]: state["lock"]}
    lines = []
    for path, proposed in files.items():
        changes = difflib.unified_diff(originals[path].splitlines(keepends=True), proposed.splitlines(keepends=True),
                                       f"a/{path}", f"b/{path}")
        for line in changes:
            lines.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--alert", type=int, action="append", default=[], help="target alert number, repeat for a group")
    parser.add_argument("--bump", action="append", default=[], help="proposed direct dependency as PACKAGE=VERSION")
    parser.add_argument("--rationale", help="compatibility rationale for a boundary-crossing direct upgrade")
    parser.add_argument("--trace", action="store_true", help="show current occurrences without invoking a resolver")
    parser.add_argument("--patch", help="write the proposed package.json and lockfile patch to a new file")
    args = parser.parse_args()
    if not valid_repo(args.repo) or any(number <= 0 for number in args.alert):
        parser.error("expected a repository and positive alert numbers")
    if args.trace and (args.bump or args.patch or args.rationale):
        parser.error("--trace only reports paths")
    if not args.trace and not args.alert:
        parser.error("select a related group with --alert, or use --trace")
    try:
        with time_budget(180):
            updates = version_bumps(args.bump)
            api = alerts.client(args.repo.lower(), ALERT_READ)
            with redirect_stdout(sys.stderr):
                state = alerts.discover(api, stacked=False, include_unpatched=True)
            if not state:
                raise InvalidRequest("no supported current alert discovery plan")
            if args.trace:
                _, _, _, paths = inspect_group(state, set(args.alert))
                print(json.dumps({"base": state["base"], "lockfile": state["path"], "paths": paths}, indent=2))
                return
            protect_competing_manifests(api, state)
            report, files = compare_candidates(state, set(args.alert), updates, args.rationale)
            with redirect_stdout(sys.stderr):
                check_current(state, alerts.discover(api, stacked=False, include_unpatched=True))
            if args.patch and files:
                with open(args.patch, "x", encoding="utf-8") as stream:
                    stream.write(patch_text(state, files))
            print(json.dumps(report, indent=2))
            if args.patch and not files:
                parser.exit(2, "No candidate cleared the selected group; the patch was not created.\n")
    except (GitHubError, InvalidRequest, OSError, ValueError) as exc:
        parser.exit(1, f"Planning stopped: {exc}\n")


if __name__ == "__main__":
    main()
