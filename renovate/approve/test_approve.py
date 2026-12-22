"""Files in testdata are real Renovate PR bodies from public Stacklok repos."""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import approve

HERE = Path(__file__).parent
NOW = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
RECENT, OLD = NOW - timedelta(hours=1), NOW - timedelta(hours=36)
NO_UPDATE_COLUMN = "This PR contains the following updates:\n\n| Package | Change |\n|---|---|\n| foo | `1.0.0` → `1.0.1` |\n"


def body(name, enabled=True):
    text = (HERE / "testdata" / f"{name}.md").read_text()
    return re.sub(r"\*\*Automerge\*\*: Disabled.*", "**Automerge**: Enabled.", text) if enabled else text


def pull(**overrides):
    return {
        "number": 7, "state": "open", "user": {"login": approve.AUTHOR}, "draft": False, "base": {"ref": "main"},
        "head": {"sha": "head"}, "labels": [{"name": "automerge"}], "body": body("patch-enabled"),
        "updated_at": "2026-01-02T11:00:00Z", **overrides,
    }


def commit(login=approve.AUTHOR, verified=True):
    return {
        "sha": "abcdef1234", "author": login and {"login": login},
        "commit": {"verification": {"verified": verified}, "committer": {"date": "2026-01-02T11:00:00Z"}},
    }


class PresetTests(unittest.TestCase):
    def test_preset_and_action_allow_the_same_update_types(self):
        rules = json.loads((HERE.parent / "automerge.json").read_text())["packageRules"]
        [types] = [rule["matchUpdateTypes"] for rule in rules if rule.get("automerge")]
        self.assertEqual(tuple(types), approve.ALLOWED_UPDATE_TYPES)
        self.assertNotIn("major", types)


class BodyTests(unittest.TestCase):
    def test_reads_one_update_type_per_row(self):
        expected = {
            "patch-enabled": ["patch"], "group-mixed": ["minor", "patch", "patch"], "lockfile": ["lockFileMaintenance"],
            "digest": ["digest"], "major": ["major"],
        }
        for name, types in expected.items():
            with self.subTest(name):
                self.assertEqual(approve.update_types(body(name)), types)

    def test_ignores_tables_inside_the_release_notes(self):
        self.assertEqual(approve.update_types(body("notes-table")), ["minor"])

    def test_no_types_without_a_table_or_an_update_column(self):
        for text in (NO_UPDATE_COLUMN, "Fixes the build", None):
            with self.subTest(text):
                self.assertEqual(approve.update_types(text), [])

    def test_reads_automerge_from_the_configuration_section_only(self):
        self.assertTrue(approve.automerge_enabled(body("patch-enabled", enabled=False)))
        disabled = body("patch-disabled", enabled=False)
        self.assertFalse(approve.automerge_enabled(disabled))
        quoted = disabled.replace("### Release Notes", "### Release Notes\n\n**Automerge**: Enabled.\n")
        self.assertNotEqual(quoted, disabled)
        self.assertFalse(approve.automerge_enabled(quoted))


class RejectionTests(unittest.TestCase):
    def reject(self, **overrides):
        return approve.rejection(pull(**overrides), "main")

    def test_accepts_patch_minor_digest_and_lock_file_prs(self):
        for name in ("patch-enabled", "group-mixed", "notes-table", "digest", "lockfile"):
            with self.subTest(name):
                self.assertIsNone(self.reject(body=body(name)))

    def test_rejects_a_major_alone_or_in_a_group_even_labelled_by_hand(self):
        self.assertIn("not allowed: major", self.reject(body=body("major")))
        self.assertIn("not allowed: major", self.reject(body=body("group-mixed").replace("| minor |", "| major |")))

    def test_rejects_everything_else(self):
        cases = {
            "author is dependabot[bot]": {"user": {"login": "dependabot[bot]"}},
            "draft": {"draft": True},
            "targets release/1.0": {"base": {"ref": "release/1.0"}},
            "no automerge label": {"labels": [{"name": "dependencies"}]},
            "automerge disabled": {"body": body("patch-disabled", enabled=False)},
            "no Update column": {"body": f"{NO_UPDATE_COLUMN}\n### Configuration\n\n**Automerge**: Enabled.\n"},
        }
        for reason, overrides in cases.items():
            with self.subTest(reason):
                self.assertIn(reason, self.reject(**overrides))


class ForeignCommitTests(unittest.TestCase):
    def test_accepts_only_signed_commits_by_renovate(self):
        self.assertIsNone(approve.foreign_commit([commit()]))
        self.assertIn("abcdef1", approve.foreign_commit([commit(), commit("github-actions[bot]", verified=False)]))
        self.assertIn("not a signed commit", approve.foreign_commit([commit("someone")]))
        self.assertIn("not a signed commit", approve.foreign_commit([commit(None)]))
        self.assertEqual(approve.foreign_commit([]), "no commits")

    def test_rejects_a_forged_author(self):
        self.assertIn("not a signed commit", approve.foreign_commit([commit(verified=False)]))


def run(name, conclusion, started_at="2026-01-01T10:00:00Z"):
    return {"name": name, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion, "started_at": started_at}


def suite(conclusion, slug="github-actions"):
    return {"app": {"slug": slug}, "status": "completed" if conclusion else "queued", "conclusion": conclusion}


class ChecksStateTests(unittest.TestCase):
    def check(self, expected, suites=(suite("success"),), runs=(run("test", "success"),), statuses=()):
        self.assertEqual(approve.checks_state(list(suites), list(runs), list(statuses))[0], expected)

    def test_green_when_all_passed_counting_skipped_and_neutral(self):
        self.check("green", runs=[run("a", "success"), run("b", "skipped"), run("c", "neutral")], statuses=[{"context": "x", "state": "success"}])

    def test_pending_until_something_reports_and_while_anything_runs(self):
        self.check("pending", runs=[])
        self.check("pending", runs=[run("a", "success"), run("b", None)])
        self.check("pending", statuses=[{"context": "renovate/stability-days", "state": "pending"}])

    def test_pending_while_a_workflow_is_open_even_if_every_job_so_far_passed(self):
        self.check("pending", suites=[suite("success"), suite(None)])

    def test_ignores_suites_other_apps_leave_queued(self):
        self.check("green", suites=[suite("success"), suite(None, "codecov")])

    def test_failing_when_anything_fails_required_or_not(self):
        self.check("failing", runs=[run("a", "success"), run("optional", "failure")])
        self.check("failing", runs=[run("a", "timed_out")])
        self.check("failing", statuses=[{"context": "x", "state": "error"}])
        self.check("failing", suites=[suite("startup_failure")])

    def test_forgives_a_cancelled_run_only_when_a_newer_one_passed(self):
        cancelled, newer = run("size", "cancelled"), "2026-01-01T10:00:05Z"
        self.check("green", runs=[cancelled, run("size", "success", newer)])
        self.check("failing", runs=[cancelled])
        self.check("failing", runs=[cancelled, run("size", "success", "2026-01-01T09:00:00Z")])
        self.check("failing", runs=[run("size", "failure"), run("size", "success", newer)])


def candidate(number, **overrides):
    ready = approve.Candidate(
        number=number, sha="head", checks="green", detail="passed", has_last_merge=True, approved_at=None,
        rebase_requested=False, updated_at=RECENT, committed_at=RECENT,
    )
    return replace(ready, **overrides)


class NextStepTests(unittest.TestCase):
    def check(self, expected, *candidates):
        action, target, _ = approve.next_step(list(candidates), NOW)
        self.assertEqual((action, target and target.number), expected)

    def test_approves_only_the_oldest_ready_pr(self):
        self.check(("approve", 2), candidate(3), candidate(2))

    def test_waits_while_an_approved_pr_has_not_merged(self):
        self.check(("wait", 2), candidate(2, approved_at=RECENT), candidate(3))

    def test_rebases_only_the_oldest_pr_that_lacks_the_last_merge(self):
        self.check(("rebase", 2), candidate(3, has_last_merge=False), candidate(2, has_last_merge=False))

    def test_waits_for_the_rebase_and_its_checks_before_the_next_pr(self):
        behind = candidate(3, has_last_merge=False)
        self.check(("wait", 2), candidate(2, has_last_merge=False, rebase_requested=True), behind)
        self.check(("wait", 2), candidate(2, checks="pending"), behind)

    def test_goes_past_failing_prs_and_never_rebases_them(self):
        self.check(("rebase", 3), candidate(2, checks="failing"), candidate(3, has_last_merge=False))
        self.check(("none", None), candidate(2, checks="failing", has_last_merge=False))
        self.check(("none", None))

    def test_a_stuck_pr_does_not_hold_the_queue_forever(self):
        behind = candidate(3, has_last_merge=False)
        self.check(("approve", 3), candidate(2, approved_at=OLD), candidate(3))
        self.check(("rebase", 3), candidate(2, has_last_merge=False, rebase_requested=True, updated_at=OLD), behind)
        self.check(("rebase", 3), candidate(2, checks="pending", committed_at=OLD), behind)

    def test_a_batch_of_20_takes_at_most_one_extra_ci_run_per_pr(self):
        queue = {number: candidate(number) for number in range(1, 21)}
        merged, ci_runs = [], len(queue)
        while queue:
            action, target, _ = approve.next_step(list(queue.values()), NOW)
            if action == "rebase":
                queue[target.number] = replace(target, has_last_merge=True)
                ci_runs += 1
            else:
                self.assertEqual(action, "approve")
                merged.append(target.number)
                del queue[target.number]
                queue = {number: replace(pr, has_last_merge=False) for number, pr in queue.items()}
        self.assertEqual(merged, list(range(1, 21)))
        self.assertEqual(ci_runs, 39)


# Stands in for `gh`: logs each write with its token and serves reads from a file.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
path, args = sys.argv[2], sys.argv[3:]
root = os.environ["FAKE_GH_ROOT"]
if "--input" in args:
    with open(f"{root}/writes", "a") as log:
        method = "PATCH" if "PATCH" in args else "POST"
        log.write(json.dumps([method, path, os.environ["GH_TOKEN"], json.load(sys.stdin)]) + "\\n")
    print("{}")
else:
    reply = json.load(open(f"{root}/reads"))[path.split("?")[0]]
    print(json.dumps([reply] if "--slurp" in args else reply))
"""


class MainTests(unittest.TestCase):
    def act(self, missing=(), commits=(commit(),), reread=None, dry_run="false"):
        checks = "repos/o/r/commits/head"
        reads = {
            "repos/o/r": {"default_branch": "main"},
            "repos/o/r/pulls": [pull(), pull(number=8, user={"login": "someone"})],
            "repos/o/r/pulls/7": pull(**(reread or {})),
            "repos/o/r/pulls/7/commits": list(commits),
            "repos/o/r/pulls/7/reviews": [],
            f"{checks}/check-suites": {"check_suites": [suite("success")]},
            f"{checks}/check-runs": {"check_runs": [run("test", "success")]},
            f"{checks}/status": {"statuses": []},
            "repos/o/r/compare/head...main": {"commits": list(missing)},
        }
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "reads").write_text(json.dumps(reads))
            (Path(root) / "gh").write_text(FAKE_GH)
            (Path(root) / "gh").chmod(0o755)
            env = {
                "PATH": f"{root}:{os.environ['PATH']}", "FAKE_GH_ROOT": root, "GITHUB_REPOSITORY": "o/r",
                "READ_TOKEN": "reader", "WRITE_TOKEN": "app", "DRY_RUN": dry_run,
            }
            output = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(output):
                approve.main()
            log = Path(root) / "writes"
            writes = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return writes, output.getvalue()

    def test_approves_at_the_checked_commit_with_the_app_token(self):
        [[method, path, token, payload]], _ = self.act()
        self.assertEqual((method, path, token), ("POST", "repos/o/r/pulls/7/reviews", "app"))
        self.assertEqual((payload["event"], payload["commit_id"]), ("APPROVE", "head"))

    def test_only_ticks_the_rebase_checkbox_when_the_last_merge_is_missing(self):
        [[method, path, token, payload]], _ = self.act(missing=[commit("someone"), commit()])
        self.assertEqual((method, path, token), ("PATCH", "repos/o/r/pulls/7", "app"))
        self.assertEqual(payload, {"body": body("patch-enabled").replace("- [ ] <!-- rebase-check", "- [x] <!-- rebase-check")})

    def test_other_peoples_merges_do_not_ask_for_a_rebase(self):
        [[method, *_]], _ = self.act(missing=[commit("someone"), commit(None)])
        self.assertEqual(method, "POST")

    def test_dry_run_only_logs_the_step(self):
        for value in ("true", "", "False"):
            with self.subTest(value):
                writes, output = self.act(dry_run=value)
                self.assertEqual(writes, [])
                self.assertIn("Dry run, next step: approve #7", output)

    def test_writes_nothing_when_the_pr_changed_or_someone_else_pushed(self):
        writes, output = self.act(reread={"head": {"sha": "newer"}})
        self.assertEqual(writes, [])
        self.assertIn("changed while it was evaluated", output)
        writes, output = self.act(commits=[commit(), commit("someone")])
        self.assertEqual(writes, [])
        self.assertIn("not a signed commit", output)


if __name__ == "__main__":
    unittest.main()
