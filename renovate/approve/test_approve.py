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
        "head": {"sha": "head", "ref": "renovate/x", "repo": {"full_name": "o/r"}}, "labels": [{"name": "automerge"}], "body": body("patch-enabled"),
        "updated_at": "2026-01-02T11:00:00Z", **overrides,
    }


def commit(login=approve.AUTHOR, verified=True, committer="web-flow"):
    return {
        "sha": "abcdef1234", "author": login and {"login": login}, "committer": {"login": committer},
        "commit": {"verification": {"verified": verified}, "committer": {"date": "2026-01-02T11:00:00Z"}},
    }


class PresetTests(unittest.TestCase):
    def test_preset_and_action_allow_the_same_update_types(self):
        rules = json.loads((HERE.parent / "automerge.json").read_text())["packageRules"]
        [types] = [rule["matchUpdateTypes"] for rule in rules if rule.get("automerge")]
        self.assertEqual(tuple(types), approve.ALLOWED_UPDATE_TYPES)
        self.assertNotIn("major", types)


    def test_rebase_setting_is_in_the_rule_so_it_beats_renovates_default_for_pins(self):
        rules = json.loads((HERE.parent / "automerge.json").read_text())["packageRules"]
        [rule] = [rule for rule in rules if rule.get("automerge")]
        self.assertEqual(rule.get("rebaseWhen"), "conflicted")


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

    def test_rejects_a_forged_author_even_when_someone_else_signed_the_commit(self):
        self.assertIn("not a signed commit", approve.foreign_commit([commit(verified=False)]))
        self.assertIn("not a signed commit", approve.foreign_commit([commit(committer="someone")]))
        self.assertIn("not a signed commit", approve.foreign_commit([{**commit(), "committer": None}]))


class ForeignPushTests(unittest.TestCase):
    def check(self, expected, actor=approve.AUTHOR, after="head", **head):
        pr = pull(head={**pull()["head"], **head})
        reason = approve.foreign_push(pr, "o/r", [{"after": after, "actor": {"login": actor}}])
        self.assertIn(expected, reason) if expected else self.assertIsNone(reason)

    def test_accepts_only_a_last_push_by_renovate(self):
        self.check(None)
        self.check("last push by someone", actor="someone")

    def test_rejects_an_unknown_last_push_and_forks(self):
        self.check("not known yet", after="older")
        self.check("fork", repo={"full_name": "someone/r"})
        self.check("fork", repo=None)
        self.assertIn("not known yet", approve.foreign_push(pull(), "o/r", []))


def run(name, conclusion, started_at="2026-01-01T10:00:00Z"):
    return {"name": name, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion, "started_at": started_at}


def workflow(conclusion, number=1, workflow_id=1, event="pull_request"):
    return {
        "name": f"workflow {workflow_id}", "workflow_id": workflow_id, "event": event, "run_number": number,
        "status": "completed" if conclusion else "queued", "conclusion": conclusion,
    }


def status(state, context="ext", creator="someone"):
    return {"context": context, "state": state, "creator": {"login": creator}}


class ChecksStateTests(unittest.TestCase):
    def check(self, expected, workflows=(workflow("success"),), runs=(run("test", "success"),), statuses=(), required=()):
        state = approve.checks_state(list(workflows), list(runs), list(statuses), tuple(required))
        self.assertEqual(state[0], expected, state[1])

    def test_green_when_all_passed_counting_skipped_and_neutral(self):
        self.check("green", runs=[run("a", "success"), run("b", "skipped"), run("c", "neutral")], statuses=[status("success")])

    def test_pending_while_anything_runs(self):
        self.check("pending", runs=[run("a", "success"), run("b", None)])
        self.check("pending", statuses=[status("pending", "renovate/stability-days", approve.AUTHOR)])

    def test_pending_while_a_workflow_is_open_even_if_every_job_so_far_passed(self):
        self.check("pending", workflows=[workflow("success"), workflow(None, workflow_id=2)])

    def test_not_green_until_a_ci_workflow_has_passed(self):
        age = status("success", "renovate/stability-days", approve.AUTHOR)
        self.check("pending", workflows=[], runs=[], statuses=[age])
        self.check("pending", workflows=[], runs=[run("external", "success")])
        self.check("pending", workflows=[workflow("skipped")], runs=[run("test", "skipped")])
        self.check("pending", workflows=[workflow("success", event="dynamic")])

    def test_required_checks_must_be_there_and_pass(self):
        self.check("green", required=["test"])
        self.check("pending", required=["test", "e2e"])
        self.check("pending", runs=[run("test", "success"), run("e2e", "skipped")], required=["e2e"])

    def test_failing_when_anything_fails_required_or_not(self):
        self.check("failing", runs=[run("a", "success"), run("optional", "failure")])
        self.check("failing", runs=[run("a", "timed_out")])
        self.check("failing", statuses=[status("error")])

    def test_failing_when_a_workflow_ends_without_check_runs(self):
        for conclusion in ("cancelled", "startup_failure", "action_required", "failure"):
            with self.subTest(conclusion):
                self.check("failing", workflows=[workflow("success"), workflow(conclusion, workflow_id=2)])

    def test_a_newer_run_of_a_workflow_replaces_the_older_one(self):
        self.check("green", workflows=[workflow("success", number=2), workflow("cancelled", number=1)])
        self.check("failing", workflows=[workflow("success", number=1), workflow("cancelled", number=2)])

    def test_the_newest_status_of_a_context_counts(self):
        self.check("green", statuses=[status("success"), status("pending")])
        self.check("pending", statuses=[status("pending"), status("success")])

    def test_only_renovate_can_say_that_the_release_is_old_enough(self):
        self.check("failing", statuses=[status("success", "renovate/stability-days", "someone")])

    def test_forgives_a_cancelled_check_only_when_a_newer_one_passed(self):
        cancelled, newer = run("size", "cancelled"), "2026-01-01T10:00:05Z"
        self.check("green", runs=[cancelled, run("size", "success", newer)])
        self.check("failing", runs=[cancelled])
        self.check("failing", runs=[cancelled, run("size", "success", "2026-01-01T09:00:00Z")])
        self.check("failing", runs=[run("size", "failure"), run("size", "success", newer)])


def candidate(number, **overrides):
    ready = approve.Candidate(
        number=number, sha="head", checks="green", detail="passed", has_last_merge=True, approved=False,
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
        self.check(("wait", 2), candidate(2, approved=True), candidate(3))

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

    def test_an_approved_pr_holds_the_queue_until_it_closes(self):
        self.check(("wait", 2), candidate(2, approved=True, updated_at=OLD, committed_at=OLD), candidate(3))

    def test_a_stuck_pr_that_is_not_approved_does_not_hold_the_queue_forever(self):
        behind = candidate(3, has_last_merge=False)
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
    if isinstance(reply, dict) and "in order" in reply:
        with open(f"{root}/count", "a+") as log:
            log.write(path + "\\n")
            log.seek(0)
            seen = log.read().splitlines().count(path)
        reply = reply["in order"][min(seen, len(reply["in order"])) - 1]
    print(json.dumps([reply] if "--slurp" in args else reply))
"""


class MainTests(unittest.TestCase):
    def act(self, missing=(), commits=(commit(),), reread=None, dry_run="false", decision="REVIEW_REQUIRED", reviews=(), runs=None,
            pusher=approve.AUTHOR, editor="renovate", threads=(), body_text=None, required=""):
        checks = "repos/o/r/commits/head"
        reads = {
            "repos/o/r": {"default_branch": "main"},
            "repos/o/r/pulls": [pull(**({"body": body_text} if body_text else {})), pull(number=8, user={"login": "someone"})],
            "repos/o/r/pulls/7": pull(**(reread or {})),
            "repos/o/r/pulls/7/commits": list(commits),
            "repos/o/r/pulls/7/reviews": list(reviews),
            "graphql": {"data": {"repository": {"pullRequest": {
                "reviewDecision": decision, "editor": editor and {"login": editor},
                "reviewThreads": {"nodes": [{"isResolved": resolved} for resolved in threads]},
            }}}},
            "repos/o/r/activity": [{"after": "head", "actor": {"login": pusher}}],
            "repos/o/r/actions/runs": {"workflow_runs": [workflow("success")]},
            f"{checks}/check-runs": {"in order": [{"check_runs": [item]} for item in runs or [run("test", "success")]]},
            f"{checks}/statuses": [],
            "repos/o/r/compare/head...main": {"commits": list(missing)},
        }
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "reads").write_text(json.dumps(reads))
            (Path(root) / "gh").write_text(FAKE_GH)
            (Path(root) / "gh").chmod(0o755)
            env = {
                "PATH": f"{root}:{os.environ['PATH']}", "FAKE_GH_ROOT": root, "GITHUB_REPOSITORY": "o/r",
                "READ_TOKEN": "reader", "WRITE_TOKEN": "app", "DRY_RUN": dry_run, "REQUIRED_CHECKS": required,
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
        for reread in ({"state": "closed"}, {"labels": []}):
            with self.subTest(reread):
                writes, output = self.act(reread=reread)
                self.assertEqual(writes, [])
                self.assertIn("changed while it was evaluated", output)
        writes, output = self.act(commits=[commit(), commit("someone")])
        self.assertEqual(writes, [])
        self.assertIn("not a signed commit", output)

    def test_checks_are_read_again_right_before_the_approval(self):
        for conclusion in ("failure", None):
            with self.subTest(conclusion):
                writes, output = self.act(runs=[run("test", "success"), run("test", conclusion)])
                self.assertEqual(writes, [])
                self.assertIn("Next step: approve #7", output)
                self.assertIn("changed while it was evaluated", output)

    def test_an_approval_that_does_not_satisfy_the_rules_is_ignored(self):
        reader = {"state": "APPROVED", "commit_id": "head", "body": "LGTM", "submitted_at": "2026-01-02T11:00:00Z"}
        [[method, path, *_]], _ = self.act(reviews=[reader])
        self.assertEqual((method, path), ("POST", "repos/o/r/pulls/7/reviews"))

    def test_waits_for_the_merge_and_warns_when_it_does_not_come(self):
        review = {"state": "APPROVED", "commit_id": "head", "body": "", "submitted_at": "2026-01-02T11:00:00Z"}
        writes, output = self.act(decision="APPROVED", reviews=[review])
        self.assertEqual(writes, [])
        self.assertIn("Next step: wait #7", output)
        self.assertIn("::warning::#7", output)

    def test_does_not_repeat_an_approval_that_github_does_not_count(self):
        ours = {"state": "APPROVED", "commit_id": "head", "body": f"{approve.APPROVAL}: passed.", "submitted_at": "2026-01-02T11:00:00Z"}
        writes, output = self.act(reviews=[ours])
        self.assertEqual(writes, [])
        self.assertIn("does not count", output)
        [[method, *_]], _ = self.act(reviews=[{**ours, "commit_id": "older"}])
        self.assertEqual(method, "POST")

    def test_leaves_a_pr_that_someone_touched_to_a_person(self):
        cases = {
            "last push by someone": {"pusher": "someone"},
            "body edited by someone": {"editor": "someone"},
            "open review thread": {"threads": [True, False]},
        }
        for reason, state in cases.items():
            with self.subTest(reason):
                writes, output = self.act(**state)
                self.assertEqual(writes, [])
                self.assertIn(f"#7 skip: ", output)
                self.assertIn(reason, output)
        self.assertEqual(len(self.act(threads=[True], editor=None)[0]), 1)

    def test_waits_for_the_rebase_it_asked_for(self):
        ticked = body("patch-enabled").replace(approve.REBASE_UNCHECKED, approve.REBASE_CHECKED)
        writes, output = self.act(body_text=ticked, editor="our-app")
        self.assertEqual(writes, [])
        self.assertIn("#7 candidate", output)

    def test_reads_the_required_checks(self):
        self.assertEqual(self.act(required="test\nlint\n")[0], [])
        self.assertEqual(len(self.act(required="\n  test\n")[0]), 1)

    def test_leaves_a_pr_with_requested_changes_to_a_person(self):
        writes, output = self.act(decision="CHANGES_REQUESTED")
        self.assertEqual(writes, [])
        self.assertIn("a person requested changes", output)


if __name__ == "__main__":
    unittest.main()
