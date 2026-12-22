// Fixtures are real Renovate PR bodies from public Stacklok repos.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";
import { automergeEnabled, tickRebase, updateTypes } from "../lib/body.js";
import { checksState, foreignCommit, hasLastMerge, nextStep, rejection } from "../lib/decide.js";

const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const fixture = (name) => read(`fixtures/${name}.md`);
const enable = (body) => body.replace(/\*\*Automerge\*\*: Disabled[^\n]*/, "**Automerge**: Enabled.");
const NO_UPDATE_COLUMN = "This PR contains the following updates:\n\n| Package | Change |\n|---|---|\n| foo | `1.0.0` → `1.0.1` |\n";

const config = {
  author: "renovate[bot]",
  label: "automerge",
  allowedUpdateTypes: ["patch", "minor", "digest", "pin", "pinDigest", "lockFileMaintenance"],
  defaultBranch: "main",
  maxWaitHours: 6,
};

describe("preset and action", () => {
  it("allow the same update types", () => {
    const rule = JSON.parse(read("../automerge.json")).packageRules.find(({ automerge }) => automerge);
    const [, types] = read("../approve/action.yml").match(/allowed-update-types:[\s\S]*?default: (.+)/);
    assert.deepEqual(types.split(","), rule.matchUpdateTypes);
    assert.ok(!rule.matchUpdateTypes.includes("major"));
  });
});

describe("updateTypes", () => {
  it("reads one type per row of the updates table", () => {
    assert.deepEqual(updateTypes(fixture("patch-enabled")), ["patch"]);
    assert.deepEqual(updateTypes(fixture("group-mixed")), ["minor", "patch", "patch"]);
    assert.deepEqual(updateTypes(fixture("lockfile")), ["lockFileMaintenance"]);
    assert.deepEqual(updateTypes(fixture("digest")), ["digest"]);
    assert.deepEqual(updateTypes(fixture("major")), ["major"]);
  });

  it("ignores tables inside the release notes", () => {
    assert.deepEqual(updateTypes(fixture("notes-table")), ["minor"]);
  });

  it("returns null without an updates table or an Update column", () => {
    assert.equal(updateTypes(NO_UPDATE_COLUMN), null);
    assert.equal(updateTypes("Fixes the build"), null);
    assert.equal(updateTypes(null), null);
  });
});

describe("automergeEnabled", () => {
  it("reads Renovate's Configuration section", () => {
    assert.equal(automergeEnabled(fixture("patch-enabled")), true);
    assert.equal(automergeEnabled(fixture("patch-disabled")), false);
  });

  it("is not fooled by release notes that quote the Automerge line", () => {
    const body = fixture("patch-disabled").replace("### Release Notes", "### Release Notes\n\n🚦 **Automerge**: Enabled.\n");
    assert.notEqual(body, fixture("patch-disabled"));
    assert.equal(automergeEnabled(body), false);
  });
});

describe("tickRebase", () => {
  it("ticks the rebase checkbox, or returns null when there is none", () => {
    assert.ok(tickRebase(fixture("patch-enabled")).includes("- [x] <!-- rebase-check -->"));
    assert.equal(tickRebase("no checkbox"), null);
  });
});

describe("checksState", () => {
  const run = (name, conclusion, started_at = "2026-01-01T10:00:00Z") => ({ name, status: conclusion ? "completed" : "in_progress", conclusion, started_at });
  const suite = (conclusion, slug = "github-actions") => ({ app: { slug }, status: conclusion ? "completed" : "queued", conclusion });
  const state = ({ suites = [suite("success")], checkRuns = [run("test", "success")], statuses = [] } = {}) =>
    checksState({ suites, checkRuns, statuses }).state;

  it("is green when all passed, counting skipped and neutral as passing", () => {
    assert.equal(state({ checkRuns: [run("a", "success"), run("b", "skipped"), run("c", "neutral")], statuses: [{ context: "x", state: "success" }] }), "green");
  });

  it("is pending until something reports and while anything runs", () => {
    assert.equal(state({ checkRuns: [] }), "pending");
    assert.equal(state({ checkRuns: [run("a", "success"), run("b", null)] }), "pending");
    assert.equal(state({ statuses: [{ context: "renovate/stability-days", state: "pending" }] }), "pending");
  });

  it("is pending while a workflow is open, even when every job so far passed", () => {
    assert.equal(state({ suites: [suite("success"), suite(null)] }), "pending");
  });

  it("ignores the suites other apps leave queued", () => {
    assert.equal(state({ suites: [suite("success"), suite(null, "codecov")] }), "green");
  });

  it("is failing when any check, status or workflow start fails, required or not", () => {
    assert.equal(state({ checkRuns: [run("a", "success"), run("optional", "failure")] }), "failing");
    assert.equal(state({ checkRuns: [run("a", "timed_out")] }), "failing");
    assert.equal(state({ statuses: [{ context: "x", state: "error" }] }), "failing");
    assert.equal(state({ suites: [suite("startup_failure")] }), "failing");
  });

  it("forgives a cancelled run only when a newer run of the same check passed", () => {
    const cancelled = run("size", "cancelled", "2026-01-01T10:00:00Z");
    assert.equal(state({ checkRuns: [cancelled, run("size", "success", "2026-01-01T10:00:05Z")] }), "green");
    assert.equal(state({ checkRuns: [cancelled] }), "failing");
    assert.equal(state({ checkRuns: [cancelled, run("size", "success", "2026-01-01T09:00:00Z")] }), "failing");
    assert.equal(state({ checkRuns: [run("size", "failure"), run("size", "success", "2026-01-01T10:00:05Z")] }), "failing");
  });
});

describe("rejection", () => {
  const reject = (overrides = {}) =>
    rejection({
      pr: { user: { login: "renovate[bot]" }, draft: false, base: { ref: "main" }, labels: [{ name: "automerge" }], body: fixture("patch-enabled"), ...overrides },
      config,
    });

  it("accepts patch, minor, digest and lock file PRs", () => {
    for (const name of ["patch-enabled", "group-mixed", "notes-table", "digest", "lockfile"]) {
      assert.equal(reject({ body: enable(fixture(name)) }), null, name);
    }
  });

  it("rejects a major, alone or in a group, even labelled by hand", () => {
    assert.match(reject({ body: enable(fixture("major")) }), /not allowed: major/);
    const group = enable(fixture("group-mixed")).replace("| minor |", "| major |");
    assert.match(reject({ body: group }), /not allowed: major/);
  });

  it("rejects when Renovate has automerge disabled", () => {
    assert.match(reject({ body: fixture("patch-disabled") }), /automerge disabled/);
  });

  it("rejects other authors, drafts, other branches, no label and no Update column", () => {
    assert.match(reject({ user: { login: "dependabot[bot]" } }), /author is dependabot/);
    assert.match(reject({ draft: true }), /draft/);
    assert.match(reject({ base: { ref: "release/1.0" } }), /targets release/);
    assert.match(reject({ labels: [{ name: "dependencies" }] }), /no automerge label/);
    assert.match(reject({ body: `${NO_UPDATE_COLUMN}\n### Configuration\n\n**Automerge**: Enabled.\n` }), /no Update column/);
  });
});

describe("foreignCommit", () => {
  const commit = (login, verified) => ({ sha: "abcdef1234", author: { login }, commit: { verification: { verified } } });

  it("accepts only signed commits by Renovate", () => {
    assert.equal(foreignCommit({ commits: [commit("renovate[bot]", true)], config }), null);
    assert.match(foreignCommit({ commits: [commit("renovate[bot]", true), commit("github-actions[bot]", false)], config }), /abcdef1/);
    assert.match(foreignCommit({ commits: [commit("someone", true)], config }), /not a signed commit/);
    assert.equal(foreignCommit({ commits: [], config }), "no commits");
  });

  it("rejects a commit that forges Renovate as its author", () => {
    assert.match(foreignCommit({ commits: [commit("renovate[bot]", false)], config }), /not a signed commit/);
  });
});

describe("hasLastMerge", () => {
  it("is false only when the branch lacks a Renovate merge", () => {
    assert.equal(hasLastMerge({ missing: [], config }), true);
    assert.equal(hasLastMerge({ missing: [{ author: { login: "someone" } }, { author: null }], config }), true);
    assert.equal(hasLastMerge({ missing: [{ author: { login: "someone" } }, { author: { login: "renovate[bot]" } }], config }), false);
  });
});

describe("nextStep", () => {
  const now = Date.parse("2026-01-02T12:00:00Z");
  const RECENT = "2026-01-02T11:00:00Z";
  const OLD = "2026-01-01T00:00:00Z";
  const pr = (number, overrides = {}) => ({
    number, checks: { state: "green", detail: "passed" }, upToDate: true, approvedAt: undefined, rebaseRequested: false, updatedAt: RECENT, headDate: RECENT, ...overrides,
  });
  const step = (...candidates) => {
    const { action, number } = nextStep({ candidates, now, config });
    return number ? `${action} #${number}` : action;
  };
  const pending = { checks: { state: "pending", detail: "running" } };
  const failing = { checks: { state: "failing", detail: "red" } };

  it("approves only the oldest PR that is ready", () => {
    assert.equal(step(pr(3), pr(2)), "approve #2");
  });

  it("waits while an approved PR has not merged", () => {
    assert.equal(step(pr(2, { approvedAt: RECENT }), pr(3)), "wait #2");
  });

  it("asks for a rebase of only the oldest PR that lacks the last merge", () => {
    assert.equal(step(pr(3, { upToDate: false }), pr(2, { upToDate: false })), "rebase #2");
  });

  it("waits for the rebase and for its checks before touching the next PR", () => {
    assert.equal(step(pr(2, { upToDate: false, rebaseRequested: true }), pr(3, { upToDate: false })), "wait #2");
    assert.equal(step(pr(2, pending), pr(3, { upToDate: false })), "wait #2");
  });

  it("goes on past failing PRs, and never rebases them", () => {
    assert.equal(step(pr(2, failing), pr(3, { upToDate: false })), "rebase #3");
    assert.equal(step(pr(2, { ...failing, upToDate: false })), "none");
    assert.equal(step(), "none");
  });

  it("does not let a stuck PR hold the queue forever", () => {
    assert.equal(step(pr(2, { approvedAt: OLD }), pr(3)), "approve #3");
    assert.equal(step(pr(2, { upToDate: false, rebaseRequested: true, updatedAt: OLD }), pr(3, { upToDate: false })), "rebase #3");
    assert.equal(step(pr(2, { ...pending, headDate: OLD }), pr(3, { upToDate: false })), "rebase #3");
  });

  it("merges a batch of 20 with one extra CI run per PR at most", () => {
    let queue = Array.from({ length: 20 }, (_, index) => pr(index + 1));
    let ciRuns = queue.length;
    const merged = [];
    while (queue.length > 0) {
      const { action, number } = nextStep({ candidates: queue, now, config });
      if (action === "rebase") {
        queue = queue.map((item) => (item.number === number ? { ...item, upToDate: true } : item));
        ciRuns++;
      } else {
        assert.equal(action, "approve");
        merged.push(number);
        queue = queue.filter((item) => item.number !== number).map((item) => ({ ...item, upToDate: false }));
      }
    }
    assert.deepEqual(merged, Array.from({ length: 20 }, (_, index) => index + 1));
    assert.equal(ciRuns, 39);
  });
});
