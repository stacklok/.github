# Automerge for routine Renovate PRs

Merges green patch, minor, digest, pin and lock file PRs with no human action. Majors, red PRs and digest updates of GitHub Actions stay with a human.

- `automerge.json` is a Renovate preset. It turns on automerge for those update types and adds the `automerge` label.
- `approve/` is an action that gives the review Renovate cannot give itself. GitHub auto-merge then merges the PR.

## How the action decides

Each run takes at most one step, so Renovate PRs merge one at a time:

1. It approves the oldest PR that is green and has the last Renovate merge on the default branch.
2. If there is none, it ticks the rebase checkbox of the oldest green PR that lacks that merge. Renovate rebases it and CI runs again. The other PRs wait, so each PR costs at most one extra CI run in a batch.

It approves a PR only if all of this is true:

- Renovate opened it, made every commit and did the last push to its branch.
- It has the preset's label, every update type is allowed, and nobody edited its body.
- At least one CI workflow passed, every check that ran passed, required or not, and so did every check in `required-checks`.
- Nobody requested changes, and no review thread is open.

Any other PR stays with a human.

An approved PR holds the queue until it merges or closes. If that takes more than 6 hours, for example because of an open review thread, the run shows a warning. To let the others go on, merge it, close it or remove its `automerge` label.

## Opt a repo in

The repo needs "Allow auto-merge" and these rules on the default branch:

- A required review.
- "Dismiss stale pull request approvals when new commits are pushed".
- "Require approval of the most recent reviewable push".

Without the last two, an approval can carry over to a commit nobody checked.

The review is what holds a PR back until the action approves it, so never approve a PR that has the `automerge` label while its checks are red or still running: without required checks it merges at once.

1. Add the workflow below.
2. Add `github>stacklok/.github//renovate/automerge` as the last entry of `extends` in `renovate.json`.

Each run logs its decision and the reason for every Renovate PR. To only log, set `dry-run` to `"true"`. To stop it, disable the workflow in GitHub.

```yaml
name: Renovate automerge
on:
  workflow_run:
    workflows: [CI] # the workflows that run on Renovate PRs
    types: [completed]
    branches: ['renovate/**']
  push:
    branches: [main]
  schedule:
    - cron: '17 * * * *' # picks up anything the events missed
concurrency:
  group: renovate-automerge
permissions:
  actions: read
  checks: read
  contents: read
  pull-requests: read
  statuses: read
jobs:
  approve:
    if: github.event_name != 'push' || github.event.head_commit.author.name == 'renovate[bot]'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/create-github-app-token@<sha>
        id: app-token
        with:
          client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
          private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
          permission-contents: write
          permission-pull-requests: write
      - uses: stacklok/.github/renovate/approve@<sha>
        with:
          token: ${{ steps.app-token.outputs.token }}
          # Checks that run on every Renovate PR, one per line.
          required-checks: |
            Test / Unit Tests
          dry-run: "false"
```

To keep a dependency with a human, add a `packageRules` entry with `"automerge": false`. To keep one PR with a human, remove its `automerge` label.
