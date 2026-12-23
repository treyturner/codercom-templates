"""Read GitHub npm advisories and compare locked versions, including transitive copies."""

import base64
import json
import re
from collections import defaultdict
from urllib.parse import parse_qs, urlencode, urlsplit

import yaml
from semantic_version import Version

from poll import InvalidRequest, github_json, positive_id


NPM = "package-lock.json"
PNPM = "pnpm-lock.yaml"
NAME = re.compile(r"(?:@[a-z0-9._-]+/)?[a-z0-9][a-z0-9._-]*")
DEPENDENCIES = ("dependencies", "devDependencies", "optionalDependencies")


def alerts(api):
    params = {"state": "open", "per_page": 100}
    cursors = set()
    while True:
        data, _, link = api.request("dependabot/alerts?" + urlencode(params))
        page = github_json(data)
        if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
            raise InvalidRequest("unexpected Dependabot alerts response")
        yield from page
        match = re.search(r'<([^>]+)>;\s*rel="next"', link)
        if not match:
            return
        # Unlike the other endpoints this API rejects page numbers.
        after = parse_qs(urlsplit(match[1]).query).get("after", [])
        if len(after) != 1 or after[0] in cursors:
            raise InvalidRequest("invalid Dependabot alerts cursor")
        cursors.add(after[0])
        params["after"] = after[0]


def vulnerable(version, expression):
    matches = []
    for term in expression.split(","):
        match = re.fullmatch(r"\s*(<=|>=|<|>|=)\s*([^\s]+)\s*", term)
        if not match:
            raise ValueError("unsupported advisory range")
        operator, bound = match.groups()
        other = Version(bound)
        matches.append({"<": version < other, "<=": version <= other, "=": version == other,
                        ">": version > other, ">=": version >= other}[operator])
    return all(matches)


def advisory(item):
    dependency = item["dependency"]
    package = dependency["package"]
    vulnerability = item["security_vulnerability"]
    name = package["name"]
    path = dependency["manifest_path"]
    number = item["number"]
    if (item["state"] != "open" or not positive_id(number) or path not in (NPM, PNPM)
            or package["ecosystem"] != "npm" or not NAME.fullmatch(name)
            or vulnerability["package"]["name"] != name or vulnerability["package"]["ecosystem"] != "npm"):
        raise ValueError("unsupported dependency")
    expression = vulnerability["vulnerable_version_range"]
    vulnerable(Version("0.0.0"), expression)
    return {"number": number, "name": name, "path": path, "range": expression,
            "ghsa": item["security_advisory"]["ghsa_id"],
            "patched": (vulnerability.get("first_patched_version") or {}).get("identifier")}


def content(api, path, sha):
    obj = api.get_object(f"contents/{path}?ref={sha}")
    if obj.get("type") != "file" or obj.get("encoding") != "base64" or not obj.get("content"):
        raise InvalidRequest("cannot verify repository file at frozen commit")
    return base64.b64decode(obj["content"]).decode()


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidRequest("ambiguous dependency metadata")
        result[key] = value
    return result


class LockLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return unique(self.construct_pairs(node, deep=deep))


def npm_graph(lock):
    graph = defaultdict(set)

    def add(name, item):
        resolved = item.get("resolved", "")
        if resolved and not resolved.startswith("https://registry.npmjs.org/"):
            raise InvalidRequest("non-registry npm dependency")
        graph[item.get("name", name)].add(Version(item["version"]))

    def nested(deps):
        for name, item in deps.items():
            add(name, item)
            nested(item.get("dependencies", {}))

    if lock["lockfileVersion"] == 1:
        nested(lock["dependencies"])
    elif lock["lockfileVersion"] in (2, 3):
        for path, item in lock["packages"].items():
            if not path:
                continue
            if not path.startswith("node_modules/") or item.get("link"):
                raise InvalidRequest("unsupported workspace dependency")
            add(path.rsplit("node_modules/", 1)[1], item)
    else:
        raise InvalidRequest("unsupported npm lock format")
    return graph


def pnpm_graph(text):
    graph = defaultdict(set)
    for doc in yaml.load_all(text, Loader=LockLoader):
        if doc["lockfileVersion"] != "9.0" or set(doc["importers"]) != {"."}:
            raise InvalidRequest("expected a single root pnpm v9 importer")
        packages = doc["packages"]
        if not packages or {key.split("(", 1)[0] for key in doc["snapshots"]} != set(packages):
            raise InvalidRequest("inconsistent pnpm package snapshots")
        for key, item in packages.items():
            name, version = key.rsplit("@", 1)
            if set(item["resolution"]) != {"integrity"}:
                raise InvalidRequest("non-registry pnpm dependency")
            graph[name].add(Version(version))
    return graph


def graph(path, text):
    try:
        result = npm_graph(json.loads(text, object_pairs_hook=unique)) if path == NPM else pnpm_graph(text)
        if not result:
            raise InvalidRequest("empty dependency graph")
        return dict(result)
    except (AttributeError, KeyError, TypeError, ValueError, yaml.YAMLError, RecursionError) as exc:
        raise InvalidRequest("unsupported lockfile graph or version") from exc


def affected(records, versions):
    return {item["number"] for item in records
            if any(vulnerable(v, item["range"]) for v in versions.get(item["name"], ()))}


def improvements(records, before, after):
    for item in records:
        name = item["name"]
        if name in before and name not in after:
            raise InvalidRequest("alerted package disappeared from the graph, review required")
    old = affected(records, before)
    new = affected(records, after)
    if new - old:
        raise InvalidRequest("candidate introduces a vulnerable dependency")
    return sorted(old - new)
