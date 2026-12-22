// Runs the action as GitHub does, against a local stand-in for the API.
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const BODY = readFileSync(new URL("fixtures/patch-enabled.md", import.meta.url), "utf8");
const RENOVATE = { login: "renovate[bot]" };

async function runAction({ missing = [], commitAuthor = RENOVATE, headOnReread = "head", dryRun = "false" }) {
  const writes = [];
  const pr = { number: 7, state: "open", user: RENOVATE, draft: false, base: { ref: "main" }, head: { sha: "head" }, labels: [{ name: "automerge" }], body: BODY, updated_at: new Date().toISOString() };
  const routes = {
    "/repos/o/r": { default_branch: "main" },
    "/repos/o/r/pulls": [pr],
    "/repos/o/r/pulls/7": { ...pr, head: { sha: headOnReread } },
    "/repos/o/r/pulls/7/commits": [{ sha: "head000", author: commitAuthor, commit: { verification: { verified: true }, committer: { date: new Date().toISOString() } } }],
    "/repos/o/r/pulls/7/reviews": [],
    "/repos/o/r/commits/head/check-suites": { check_suites: [{ app: { slug: "github-actions" }, status: "completed", conclusion: "success" }] },
    "/repos/o/r/commits/head/check-runs": { check_runs: [{ name: "test", status: "completed", conclusion: "success", started_at: "2026-01-01T00:00:00Z" }] },
    "/repos/o/r/commits/head/status": { statuses: [] },
    "/repos/o/r/compare/head...main": { commits: missing },
  };
  const server = createServer(async (request, response) => {
    const { pathname } = new URL(request.url, "http://localhost");
    let data = "";
    for await (const chunk of request) data += chunk;
    if (request.method !== "GET") writes.push({ method: request.method, pathname, token: request.headers.authorization, body: JSON.parse(data) });
    const reply = request.method === "GET" ? routes[pathname] : {};
    response.writeHead(reply === undefined ? 404 : 200, { "Content-Type": "application/json" }).end(JSON.stringify(reply ?? {}));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const env = {
    PATH: process.env.PATH, GITHUB_REPOSITORY: "o/r", GITHUB_API_URL: `http://127.0.0.1:${server.address().port}`,
    INPUT_TOKEN: "app", "INPUT_READ-TOKEN": "reader", "INPUT_DRY-RUN": dryRun, INPUT_AUTHOR: "renovate[bot]", INPUT_LABEL: "automerge",
    "INPUT_ALLOWED-UPDATE-TYPES": "patch,minor", "INPUT_MAX-WAIT-HOURS": "6",
  };
  try {
    const { stdout } = await promisify(execFile)(process.execPath, [fileURLToPath(new URL("../approve/index.js", import.meta.url))], { env });
    return { writes, stdout };
  } finally {
    server.close();
  }
}

describe("approve action", () => {
  it("approves a ready PR at the commit it checked, with the app token", async () => {
    const { writes } = await runAction({});
    assert.equal(writes.length, 1);
    const [{ method, pathname, token, body }] = writes;
    assert.deepEqual([method, pathname, token], ["POST", "/repos/o/r/pulls/7/reviews", "Bearer app"]);
    assert.deepEqual([body.event, body.commit_id], ["APPROVE", "head"]);
  });

  it("ticks the rebase checkbox, and nothing else, when the last Renovate merge is missing", async () => {
    const { writes } = await runAction({ missing: [{ author: RENOVATE }] });
    assert.equal(writes.length, 1);
    assert.deepEqual([writes[0].method, writes[0].pathname], ["PATCH", "/repos/o/r/pulls/7"]);
    assert.equal(writes[0].body.body, BODY.replace("- [ ] <!-- rebase-check -->", "- [x] <!-- rebase-check -->"));
  });

  it("writes nothing in a dry run, but logs the step", async () => {
    const { writes, stdout } = await runAction({ dryRun: "true" });
    assert.deepEqual(writes, []);
    assert.match(stdout, /Dry run, next step: approve #7/);
  });

  it("writes nothing when the head moved, or someone else pushed to the branch", async () => {
    const moved = await runAction({ headOnReread: "newer" });
    assert.deepEqual(moved.writes, []);
    assert.match(moved.stdout, /changed while it was evaluated/);
    const foreign = await runAction({ commitAuthor: { login: "someone" } });
    assert.deepEqual(foreign.writes, []);
    assert.match(foreign.stdout, /not a signed commit/);
  });
});
