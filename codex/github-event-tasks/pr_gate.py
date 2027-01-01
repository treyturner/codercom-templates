"""Request and verify review for a GitHub conflict-resolution pull request."""

import argparse
import json
import os
import re
import subprocess
from urllib.parse import quote

REVIEWER = "chatgpt-codex-connector[bot]"
CLEAN_REVIEW = "Codex Review: Didn't find any major issues."
REVIEW_RECEIPT = "<!-- codex-review-receipt:v1 -->\n\n"
REVIEWED_COMMIT = re.compile(r"^\*\*Reviewed commit:\*\* `([0-9a-f]{7,40})`$", re.MULTILINE)
SHA = re.compile(r"[0-9a-f]{40}")
PR_FIELDS = (
    "state,isDraft,isCrossRepository,baseRefName,baseRefOid,headRefName,headRefOid,reviewDecision"
)


class Blocked(Exception):
    pass


def gh(*args):
    env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1")
    env.pop("GH_DEBUG", None)
    result = subprocess.run(["gh", *args], capture_output=True, text=True, env=env, timeout=30)
    if result.returncode:
        raise Blocked("GitHub refused the request or is unavailable. Check access and repository rules.")
    return json.loads(result.stdout)


def pages(endpoint, key=None):
    batches = gh("api", "--paginate", "--slurp", f"{endpoint}?per_page=100")
    return [item for page in batches for item in (page if key is None else page[key])]


def check_history(args):
    for commit in (args.fork, args.upstream):
        result = subprocess.run(
            ["git", "--no-replace-objects", "merge-base", "--is-ancestor", commit, args.head],
            capture_output=True, timeout=30,
        )
        if result.returncode:
            raise Blocked("The PR head must retain both the original fork and upstream commits. "
                          "Check the history in the resolution worktree.")


def check_pr(args):
    pr = gh("pr", "view", str(args.pr), "--repo", args.repo, "--json", PR_FIELDS)
    if (pr["state"] != "OPEN" or pr["isDraft"] or pr["isCrossRepository"]
            or pr["baseRefName"] != args.base or pr["headRefName"] != args.branch
            or pr["headRefOid"] != args.head):
        raise Blocked("The open pull request must match the expected repository, branches, and head.")
    # Read the branch itself as well as the PR view. An advancing base requires a new resolution.
    ref = gh("api", f"repos/{args.repo}/git/ref/heads/{quote(args.base, safe='/')}")
    if pr["baseRefOid"] != args.fork or ref["object"]["sha"] != args.fork:
        raise Blocked("The base branch advanced after the conflict request.")
    commit = f"repos/{args.repo}/commits/{args.head}"
    runs = pages(f"{commit}/check-runs", "check_runs")
    statuses = pages(f"{commit}/status", "statuses")
    if (any(run["status"] != "completed" or run["conclusion"] not in {"success", "neutral", "skipped"}
            for run in runs) or any(status["state"] != "success" for status in statuses)):
        raise Blocked("CI is pending or has an unsuccessful check. Inspect the checks for this head.")
    return pr


def codex_approved(head, request, comments, reviews, *, resolve_commit=None):
    approvals = []
    findings = []
    requested_at = request["created_at"]
    for review in reviews:
        if (review["user"]["login"] != REVIEWER or review["commit_id"] != head
                or not review["submitted_at"] or review["submitted_at"] < requested_at):
            continue
        if review["state"] == "APPROVED":
            approvals.append(review["submitted_at"])
        elif review["state"] in {"COMMENTED", "CHANGES_REQUESTED", "DISMISSED"}:
            findings.append(review["submitted_at"])
    for comment in comments:
        if (comment["user"]["login"] != REVIEWER or comment["created_at"] < requested_at
                or not comment["body"].removeprefix(REVIEW_RECEIPT).startswith(CLEAN_REVIEW)):
            continue
        reviewed_commit = REVIEWED_COMMIT.search(comment["body"])
        if reviewed_commit and (resolve_commit(reviewed_commit[1]) == head if resolve_commit
                                else head.startswith(reviewed_commit[1])):
            approvals.append(comment["created_at"])
    return bool(approvals) and (not findings or max(approvals) > max(findings))


def run(args):
    endpoint = f"repos/{args.repo}/pulls/{args.pr}"
    comments_endpoint = f"repos/{args.repo}/issues/{args.pr}/comments"
    marker = f"@codex review\n\n<!-- upstream-merge-review:{args.head} -->"
    check_pr(args)
    check_history(args)
    comments = pages(comments_endpoint)
    login = gh("api", "user")["login"]
    request = next((c for c in reversed(comments) if c["user"]["login"] == login and c["body"] == marker), None)
    if args.action == "review":
        if request is None:
            request = gh("api", "-X", "POST", comments_endpoint, "-f", f"body={marker}")
        print(f"Requested Codex review for {args.head}: {request['html_url']}")
        return
    if request is None:
        raise Blocked("Request Codex review for the current head before merging.")
    reviews = pages(f"{endpoint}/reviews")
    if not codex_approved(args.head, request, comments, reviews):
        raise Blocked("Waiting for a clean Codex review of this head. Inspect any review feedback.")
    pr = check_pr(args)
    if pr["reviewDecision"] == "CHANGES_REQUESTED":
        raise Blocked("Outstanding requested changes block the merge.")
    result = gh(
        "api", "-X", "PUT", f"{endpoint}/merge", "-f", "merge_method=merge", "-f", f"sha={args.head}",
    )
    if not result["merged"]:
        raise Blocked("GitHub did not complete the merge.")
    print(f"Merged https://github.com/{args.repo}/pull/{args.pr} as {result['sha']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["review", "merge"])
    parser.add_argument("repo")
    parser.add_argument("base")
    parser.add_argument("branch")
    parser.add_argument("fork")
    parser.add_argument("upstream")
    parser.add_argument("pr", type=int)
    parser.add_argument("head")
    args = parser.parse_args()
    if (not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", args.repo)
            or not re.fullmatch(r"feat/upstream-merge-[0-9a-f]{20}", args.branch)
            or args.pr <= 0 or not all(SHA.fullmatch(sha) for sha in (args.fork, args.upstream, args.head))):
        parser.error("expected the resolution repository, branch, PR number, and full commit SHAs")
    try:
        run(args)
    except (Blocked, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        parser.exit(1, f"{exc if isinstance(exc, Blocked) else 'Unable to read the GitHub response.'}\n")


if __name__ == "__main__":
    main()
