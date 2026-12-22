import { automergeEnabled, updateTypes } from "./body.js";

const PASSING = new Set(["success", "neutral", "skipped"]);
const HOUR = 3_600_000;

// Folds everything reported on a commit into "green", "pending" or "failing".
// Required or not makes no difference.
export function checksState({ suites, checkRuns, statuses }) {
  if (checkRuns.length === 0 && statuses.length === 0) return { state: "pending", detail: "no checks reported yet" };

  // A run cancelled by a newer run of the same check is not a failure.
  const superseded = (run) =>
    run.conclusion === "cancelled" &&
    checkRuns.some((other) => other.name === run.name && PASSING.has(other.conclusion) && other.started_at > run.started_at);
  // Other apps leave empty suites queued forever, so only Actions suites count.
  const workflows = suites.filter((suite) => suite.app?.slug === "github-actions");

  const failing = [
    ...checkRuns
      .filter((run) => run.status === "completed" && !PASSING.has(run.conclusion) && !superseded(run))
      .map((run) => `${run.name}: ${run.conclusion}`),
    ...statuses.filter(({ state }) => state === "failure" || state === "error").map(({ context, state }) => `${context}: ${state}`),
    // These two conclusions leave no check run behind.
    ...workflows
      .filter(({ conclusion }) => conclusion === "startup_failure" || conclusion === "action_required")
      .map(({ conclusion }) => `workflow: ${conclusion}`),
  ];
  if (failing.length > 0) return { state: "failing", detail: failing.join(", ") };

  const running = [
    ...checkRuns.filter((run) => run.status !== "completed").map((run) => run.name),
    ...statuses.filter(({ state }) => state === "pending").map(({ context }) => context),
    // A job behind `needs` has no check run until the jobs before it finish,
    // but its workflow's suite stays open.
    ...workflows.filter(({ status }) => status !== "completed").map(() => "a workflow"),
  ];
  if (running.length > 0) return { state: "pending", detail: `still running: ${[...new Set(running)].join(", ")}` };
  return { state: "green", detail: `${checkRuns.length} check runs and ${statuses.length} statuses passed` };
}

// Returns why a PR may not be approved whatever its checks say, or null. The
// label alone is not enough: anyone with triage access can add it, and Renovate
// adds it to a whole group when one update in the group is allowed.
export function rejection({ pr, config }) {
  if (pr.user?.login !== config.author) return `author is ${pr.user?.login}`;
  if (pr.draft) return "draft";
  if (pr.base?.ref !== config.defaultBranch) return `targets ${pr.base?.ref}`;
  if (!pr.labels?.some(({ name }) => name === config.label)) return `no ${config.label} label`;
  if (!automergeEnabled(pr.body)) return "Renovate has automerge disabled for this PR";
  const types = updateTypes(pr.body);
  if (types === null || types.length === 0) return "no Update column in the PR body";
  const notAllowed = types.filter((type) => !config.allowedUpdateTypes.includes(type));
  return notAllowed.length > 0 ? `update types not allowed: ${[...new Set(notAllowed)].join(", ")}` : null;
}

// Returns why the PR's commits rule it out, or null. The author name can be
// forged, the signature GitHub puts on an app's commits cannot. Without this,
// anyone who can push to a Renovate branch would get their code approved.
export function foreignCommit({ commits, config }) {
  const foreign = commits.find(({ author, commit }) => author?.login !== config.author || commit?.verification?.verified !== true);
  if (commits.length === 0) return "no commits";
  return foreign ? `commit ${foreign.sha.slice(0, 7)} is not a signed commit by ${config.author}` : null;
}

// True when the PR's branch has every Renovate merge on the default branch.
// missing: commits on the default branch that the PR's branch lacks.
export function hasLastMerge({ missing, config }) {
  return !missing.some(({ author }) => author?.login === config.author);
}

// Picks the single next step for a repo, so that Renovate PRs merge one at a
// time and each is tested on top of the one before it:
//   approve: the oldest green PR that has the last Renovate merge
//   wait:    a PR is on its way (approved, being rebased, or being tested)
//   rebase:  the oldest green PR that lacks the last Renovate merge
// A PR on its way for longer than config.maxWaitHours no longer holds the queue.
export function nextStep({ candidates, now, config }) {
  const recent = (date) => now - new Date(date) < config.maxWaitHours * HOUR;
  const queue = [...candidates].sort((a, b) => a.number - b.number);

  const approved = queue.find(({ approvedAt }) => approvedAt && recent(approvedAt));
  if (approved) return { action: "wait", number: approved.number, reason: "approved, waiting for the merge" };

  const open = queue.filter(({ approvedAt }) => !approvedAt);
  const ready = open.find(({ upToDate, checks, rebaseRequested }) => upToDate && checks.state === "green" && !rebaseRequested);
  if (ready) return { action: "approve", number: ready.number, reason: ready.checks.detail };

  const rebasing = open.find(({ rebaseRequested, updatedAt }) => rebaseRequested && recent(updatedAt));
  if (rebasing) return { action: "wait", number: rebasing.number, reason: "waiting for Renovate to rebase it" };
  const testing = open.find(({ upToDate, checks, headDate }) => upToDate && checks.state === "pending" && recent(headDate));
  if (testing) return { action: "wait", number: testing.number, reason: testing.checks.detail };

  const behind = open.find(({ upToDate, checks, rebaseRequested }) => !upToDate && checks.state === "green" && !rebaseRequested);
  if (behind) return { action: "rebase", number: behind.number, reason: "green, but lacks the last Renovate merge" };
  return { action: "none", reason: "no PR is ready" };
}
