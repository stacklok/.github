#!/usr/bin/env python3
"""Takes the next step for a repo's routine Renovate PRs.

Approves one green PR, or asks Renovate to rebase the next one, so that Renovate
PRs merge one at a time and each is tested on top of the one before it. GitHub
auto-merge does the merge. Standard library only; GitHub calls go through `gh`.
"""
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

AUTHOR = "renovate[bot]"
# Added by the preset. Removing it from a PR keeps that PR with a human.
LABEL = "automerge"
# Keep in sync with renovate/automerge.json.
ALLOWED_UPDATE_TYPES = ("patch", "minor", "digest", "pin", "pinDigest", "lockFileMaintenance")
# GitHub signs the commits an app makes through the API as this committer.
GITHUB_SIGNER = "web-flow"
# Opens every approval, so that a later run recognizes it.
APPROVAL = "Routine Renovate update, approved automatically"
# How long a PR being rebased or tested holds the queue before the next one goes
# ahead, and how long an approved PR may take to merge before a warning.
MAX_WAIT = timedelta(hours=6)

PASSING = {"success", "neutral", "skipped"}
TABLE_INTRO = "This PR contains the following updates:"
REBASE_UNCHECKED = "- [ ] <!-- rebase-check -->"
REBASE_CHECKED = "- [x] <!-- rebase-check -->"


# Readers for the PR body. Release notes inside it are upstream text, so each
# reader anchors on a part Renovate writes itself.


def update_types(body: str | None) -> list[str]:
    """The Update column of the updates table, one entry per row."""
    _, found, rest = (body or "").partition(TABLE_INTRO)
    table = re.match(r"\s*((?:\|.*(?:\n|$))+)", rest) if found else None
    if table is None:
        return []
    rows = [[cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip())[1:-1]] for line in table[1].splitlines()]
    if "Update" not in rows[0]:
        return []
    column = rows[0].index("Update")
    return [row[column] if column < len(row) else "" for row in rows[2:]]


def automerge_enabled(body: str | None) -> bool:
    """Renovate turns automerge off for a group when one update is not allowed."""
    _, found, configuration = (body or "").rpartition("### Configuration")
    return bool(found) and "**Automerge**: Enabled." in configuration


# Rules for one PR.


def rejection(pr: dict, default_branch: str) -> str | None:
    """Why a PR may not be approved whatever its checks say.

    The label alone is not enough: anyone with triage access can add it, and
    Renovate adds it to a whole group when one update in the group is allowed.
    """
    if pr["state"] != "open":
        return "closed"
    if pr["user"]["login"] != AUTHOR:
        return f"author is {pr['user']['login']}"
    if pr["draft"]:
        return "draft"
    if pr["base"]["ref"] != default_branch:
        return f"targets {pr['base']['ref']}"
    if LABEL not in [label["name"] for label in pr["labels"]]:
        return f"no {LABEL} label"
    if not automerge_enabled(pr["body"]):
        return "Renovate has automerge disabled for this PR"
    types = update_types(pr["body"])
    if not types:
        return "no Update column in the PR body"
    not_allowed = sorted(set(types) - set(ALLOWED_UPDATE_TYPES))
    return f"update types not allowed: {', '.join(not_allowed)}" if not_allowed else None


def by_renovate(commit: dict) -> bool:
    return (commit["author"] or {}).get("login") == AUTHOR


def signed_by_github(commit: dict) -> bool:
    return commit["commit"]["verification"]["verified"] and (commit["committer"] or {}).get("login") == GITHUB_SIGNER


def foreign_commit(commits: list[dict]) -> str | None:
    """Why the PR's commits rule it out.

    Anyone can write Renovate's name as the author and sign with their own key,
    and GitHub shows that commit as verified. Only GitHub can sign as itself, and
    it does so for commits Renovate makes through the API. Without this check,
    anyone who can push to a Renovate branch would get their code approved.
    """
    if not commits:
        return "no commits"
    for commit in commits:
        if not (by_renovate(commit) and signed_by_github(commit)):
            return f"commit {commit['sha'][:7]} is not a signed commit by {AUTHOR}"
    return None


def checks_state(suites: list[dict], runs: list[dict], statuses: list[dict]) -> tuple[str, str]:
    """Folds everything reported on a commit into green, pending or failing.

    Required or not makes no difference.
    """
    if not runs and not statuses:
        return "pending", "no checks reported yet"

    def superseded(run: dict) -> bool:
        """A run cancelled by a newer run of the same check is not a failure."""
        return run["conclusion"] == "cancelled" and any(
            other["name"] == run["name"] and other["conclusion"] in PASSING and other["started_at"] > run["started_at"]
            for other in runs
        )

    # Other apps leave empty suites queued forever, so only Actions suites count.
    workflows = [suite for suite in suites if suite["app"]["slug"] == "github-actions"]
    failing = [
        f"{run['name']}: {run['conclusion']}"
        for run in runs
        if run["status"] == "completed" and run["conclusion"] not in PASSING and not superseded(run)
    ]
    failing += [f"{status['context']}: {status['state']}" for status in statuses if status["state"] in ("failure", "error")]
    # These two conclusions leave no check run behind.
    failing += [
        f"workflow: {suite['conclusion']}" for suite in workflows if suite["conclusion"] in ("startup_failure", "action_required")
    ]
    if failing:
        return "failing", ", ".join(failing)

    running = {run["name"] for run in runs if run["status"] != "completed"}
    running |= {status["context"] for status in statuses if status["state"] == "pending"}
    # A job behind `needs` has no check run until the jobs before it finish, but
    # its workflow's suite stays open.
    running |= {"a workflow" for suite in workflows if suite["status"] != "completed"}
    if running:
        return "pending", f"still running: {', '.join(sorted(running))}"
    return "green", f"{len(runs)} check runs and {len(statuses)} statuses passed"


# The queue.


@dataclass(frozen=True)
class Candidate:
    number: int
    sha: str
    checks: str
    detail: str
    has_last_merge: bool
    approved: bool
    rebase_requested: bool
    updated_at: datetime
    committed_at: datetime


def next_step(candidates: list[Candidate], now: datetime) -> tuple[str, Candidate | None, str]:
    """The single next step for a repo.

    approve: the oldest green PR that has the last Renovate merge
    wait:    a PR is on its way (approved, being rebased, or being tested)
    rebase:  the oldest green PR that lacks the last Renovate merge

    An approved PR can merge at any moment, so it holds the queue until it closes.
    """

    def recent(moment: datetime) -> bool:
        return now - moment < MAX_WAIT

    queue = sorted(candidates, key=lambda pr: pr.number)
    for pr in queue:
        if pr.approved:
            return "wait", pr, "approved, waiting for the merge"
    for pr in queue:
        if pr.has_last_merge and pr.checks == "green" and not pr.rebase_requested:
            return "approve", pr, pr.detail
    for pr in queue:
        if pr.rebase_requested and recent(pr.updated_at):
            return "wait", pr, "waiting for Renovate to rebase it"
    for pr in queue:
        if pr.has_last_merge and pr.checks == "pending" and recent(pr.committed_at):
            return "wait", pr, pr.detail
    for pr in queue:
        if not pr.has_last_merge and pr.checks == "green" and not pr.rebase_requested:
            return "rebase", pr, "green, but lacks the last Renovate merge"
    return "none", None, "no PR is ready"


# GitHub.


def gh(path: str, token: str, *args: str, payload: dict | None = None):
    result = subprocess.run(
        ["gh", "api", path, *args, *(["--input", "-"] if payload else [])],
        input=json.dumps(payload) if payload else None,
        env={**os.environ, "GH_TOKEN": token},
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def gh_list(path: str, token: str, key: str | None = None) -> list[dict]:
    """Every page of a list. key: the field that holds the list, if wrapped."""
    pages = gh(f"{path}{'&' if '?' in path else '?'}per_page=100", token, "--paginate", "--slurp")
    return [item for page in pages for item in (page[key] if key else page)]


def review_state(repo: str, pr: dict, token: str) -> tuple[bool, str | None]:
    """Whether the PR has the review it needs, and why it may not get ours.

    GitHub decides which approvals count: one from a person who cannot write to
    the repo does not.
    """
    owner, name = repo.split("/")
    query = f'{{repository(owner:"{owner}",name:"{name}"){{pullRequest(number:{pr["number"]}){{reviewDecision}}}}}}'
    decision = gh("graphql", token, "-f", f"query={query}")["data"]["repository"]["pullRequest"]["reviewDecision"]
    if decision == "CHANGES_REQUESTED":
        return False, "a person requested changes"
    approvals = [
        review
        for review in gh_list(f"repos/{repo}/pulls/{pr['number']}/reviews", token)
        if review["state"] == "APPROVED" and review["commit_id"] == pr["head"]["sha"]
    ]
    if decision == "APPROVED":
        latest = max((datetime.fromisoformat(review["submitted_at"]) for review in approvals), default=None)
        if latest and datetime.now(timezone.utc) - latest > MAX_WAIT:
            print(f"::warning::#{pr['number']} is approved but has not merged, and holds the queue. Merge it, close it or remove its {LABEL} label.")
        return True, None
    if any((review["body"] or "").startswith(APPROVAL) for review in approvals):
        return False, "GitHub does not count this action's approval, so it needs a person"
    return False, None


def load_candidate(repo: str, pr: dict, default_branch: str, token: str) -> Candidate | str:
    """The PR's place in the queue, or why it is not in the queue."""
    reason = rejection(pr, default_branch)
    if reason:
        return reason
    sha = pr["head"]["sha"]
    commits = gh_list(f"repos/{repo}/pulls/{pr['number']}/commits", token)
    reason = foreign_commit(commits)
    if reason:
        return reason
    approved, reason = review_state(repo, pr, token)
    if reason:
        return reason
    checks, detail = checks_state(
        gh_list(f"repos/{repo}/commits/{sha}/check-suites", token, "check_suites"),
        gh_list(f"repos/{repo}/commits/{sha}/check-runs?filter=latest", token, "check_runs"),
        gh_list(f"repos/{repo}/commits/{sha}/status", token, "statuses"),
    )
    # Commits on the default branch that the PR's branch lacks.
    missing = gh_list(f"repos/{repo}/compare/{sha}...{default_branch}", token, "commits")
    return Candidate(
        number=pr["number"],
        sha=sha,
        checks=checks,
        detail=detail,
        has_last_merge=not any(by_renovate(commit) for commit in missing),
        approved=approved,
        rebase_requested=REBASE_CHECKED in pr["body"],
        updated_at=datetime.fromisoformat(pr["updated_at"]),
        committed_at=datetime.fromisoformat(commits[-1]["commit"]["committer"]["date"]),
    )


def take(action: str, number: int, repo: str, default_branch: str, read_token: str, write_token: str) -> None:
    path = f"repos/{repo}/pulls/{number}"
    # Read everything again: a push, an edit or a check that finished since the
    # listing can void the decision, and an approval can merge at once.
    pr = gh(path, read_token)
    fresh = load_candidate(repo, pr, default_branch, read_token)
    if isinstance(fresh, str) or next_step([fresh], datetime.now(timezone.utc))[0] != action:
        print(f"#{number} changed while it was evaluated; the next run decides again.")
    elif action == "approve":
        body = f"{APPROVAL}: {fresh.detail}."
        gh(f"{path}/reviews", write_token, payload={"event": "APPROVE", "commit_id": fresh.sha, "body": body})
    elif REBASE_UNCHECKED not in pr["body"]:
        raise SystemExit(f"#{number} has no rebase checkbox")
    else:
        # "Update branch" would add a commit Renovate did not make, and Renovate
        # then stops updating the branch.
        body = pr["body"].replace(REBASE_UNCHECKED, REBASE_CHECKED, 1)
        gh(path, write_token, "--method", "PATCH", payload={"body": body})


def main() -> None:
    repo, read_token = os.environ["GITHUB_REPOSITORY"], os.environ["READ_TOKEN"]
    dry_run = os.environ["DRY_RUN"] != "false"
    default_branch = gh(f"repos/{repo}", read_token)["default_branch"]

    candidates = []
    for pr in gh_list(f"repos/{repo}/pulls?state=open", read_token):
        if pr["user"]["login"] != AUTHOR:
            continue
        candidate = load_candidate(repo, pr, default_branch, read_token)
        if isinstance(candidate, str):
            print(f"#{pr['number']} skip: {candidate}")
            continue
        candidates.append(candidate)
        place = "has" if candidate.has_last_merge else "lacks"
        print(f"#{candidate.number} candidate: checks {candidate.checks} ({candidate.detail}), {place} the last Renovate merge")

    action, target, detail = next_step(candidates, datetime.now(timezone.utc))
    step = f"{action} #{target.number}" if target else action
    print(f"{'Dry run, next step' if dry_run else 'Next step'}: {step} ({detail})", flush=True)
    if target and not dry_run and action in ("approve", "rebase"):
        take(action, target.number, repo, default_branch, read_token, os.environ["WRITE_TOKEN"])


if __name__ == "__main__":
    main()
