import { rebaseRequested, tickRebase } from "../lib/body.js";
import { checksState, foreignCommit, hasLastMerge, nextStep, rejection } from "../lib/decide.js";
import { client, commitChecks } from "../lib/github.js";

const input = (name) => process.env[`INPUT_${name.toUpperCase()}`] ?? "";

const repo = input("repository") || process.env.GITHUB_REPOSITORY;
const dryRun = input("dry-run") !== "false";
const apiUrl = process.env.GITHUB_API_URL;
const reader = client({ token: input("read-token"), apiUrl });
const { default_branch: defaultBranch } = await reader.request("GET", `/repos/${repo}`);
const config = {
  author: input("author"),
  label: input("label"),
  allowedUpdateTypes: input("allowed-update-types").split(",").map((type) => type.trim()).filter(Boolean),
  maxWaitHours: Number(input("max-wait-hours")),
  defaultBranch,
};
if (!(config.maxWaitHours > 0)) throw new Error("max-wait-hours must be a positive number");

async function candidate(pr) {
  const { sha } = pr.head;
  const commits = await reader.paginate(`/repos/${repo}/pulls/${pr.number}/commits`);
  const reason = foreignCommit({ commits, config });
  if (reason) return { number: pr.number, reason };
  const [checks, reviews, missing] = await Promise.all([
    commitChecks(reader, repo, sha),
    reader.paginate(`/repos/${repo}/pulls/${pr.number}/reviews`),
    reader.paginate(`/repos/${repo}/compare/${sha}...${encodeURIComponent(defaultBranch)}`, (data) => data.commits),
  ]);
  return {
    number: pr.number,
    sha,
    checks: checksState(checks),
    upToDate: hasLastMerge({ missing, config }),
    approvedAt: reviews.findLast((review) => review.state === "APPROVED" && review.commit_id === sha)?.submitted_at,
    rebaseRequested: rebaseRequested(pr.body),
    updatedAt: pr.updated_at,
    headDate: commits.at(-1).commit.committer.date,
  };
}

const open = (await reader.paginate(`/repos/${repo}/pulls?state=open`)).filter((pr) => pr.user?.login === config.author);
const candidates = [];
for (const pr of open) {
  const reason = rejection({ pr, config });
  const result = reason ? { number: pr.number, reason } : await candidate(pr);
  if (result.reason) {
    console.log(`#${pr.number} skip: ${result.reason}`);
    continue;
  }
  candidates.push(result);
  const place = result.upToDate ? "has the last Renovate merge" : "lacks the last Renovate merge";
  console.log(`#${pr.number} candidate: checks ${result.checks.state} (${result.checks.detail}), ${place}`);
}

const step = nextStep({ candidates, now: Date.now(), config });
console.log(`${dryRun ? "Dry run, next step" : "Next step"}: ${step.action}${step.number ? ` #${step.number}` : ""} (${step.reason})`);

if (!dryRun && (step.action === "approve" || step.action === "rebase")) {
  const { sha } = candidates.find(({ number }) => number === step.number);
  const path = `/repos/${repo}/pulls/${step.number}`;
  // Read the PR again: a push or an edit since the listing voids the decision.
  const pr = await reader.request("GET", path);
  const voided = pr.state !== "open" || pr.head.sha !== sha || rejection({ pr, config }) !== null;
  const writer = client({ token: input("token"), apiUrl });
  if (voided) {
    console.log(`#${step.number} changed while it was evaluated; the next run decides again.`);
  } else if (step.action === "approve") {
    const body = `Routine Renovate update, approved automatically: ${step.reason}.`;
    await writer.request("POST", `${path}/reviews`, { event: "APPROVE", commit_id: sha, body });
  } else {
    // "Update branch" would add a commit Renovate did not make, and Renovate
    // then stops updating the branch.
    const body = tickRebase(pr.body);
    if (body === null) throw new Error(`#${step.number} has no rebase checkbox`);
    await writer.request("PATCH", path, { body });
  }
}
