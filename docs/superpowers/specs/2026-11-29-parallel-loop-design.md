# Run the whole loop in parallel

## Why

The pipeline does one thing at a time: one agent run, one open agent PR, one deploy. That was the
right setting while the loop was being proven, but it makes everything wait in line. A review sits
behind an unrelated build, a verify waits for a fix on another PR, and a milestone's independent
chunks are built one after the other. Eddie wants the whole loop to run in parallel.

## Goals

- **Agent work runs in parallel,** up to **10** agent runs in flight at once: builds, CI, reviews,
  fixes, rebases, arbitration, verifies, plans, triage and human-task replies, for many issues and
  PRs.
- **Merges happen as soon as a PR is ready,** one at a time, and only on top of the current `staging`.
- **Deploys queue up.** A newer deploy of `staging`'s head replaces any older one still waiting, so
  one deploy covers every merge since the last one.
- **No more than 10 merged-but-undeployed PRs.** At 10, merging pauses until a deploy catches up.
- **Steering still works.** Eddie's comments, priority issues, holds and corrections apply across
  everything in flight.
- **Follow-ups get worked on continuously,** as one more kind of ready work.

## Non-goals

- Parallel deploys, or more than one staging environment.
- Changing what an agent run does inside itself. Each mode stays as it is.
- Faster CI. CI already runs per branch.

## Anti-goals

- **Staging broken by changes that passed separately but clash together.** Every PR merges on top
  of the current `staging` and passes CI there, and a broken staging stops all merges.
- **Two runs on the same thing at once,** for example two builds of one issue, or a fix and a rebase
  on one PR.
- **Runaway cost.** The cap of 10 runs is a hard limit, and a usage-limit cooldown still pauses
  everything.
- **One stuck item holding up the rest.** A PR waiting on Eddie parks only itself and the work that
  depends on it.

## Approaches considered

- **(A) The orchestrator starts up to N runs per pass (chosen).** This is the same stateless
  reconciler, but each pass starts every ready piece of work, up to the cap, instead of stopping at
  the first one. It's the smallest change to a design that's already proven.
- **(B) One long-running controller per issue.** It's simpler to reason about one issue at a time,
  but it needs locking across controllers for merges and deploys, and it rewrites the recovery
  logic.
- **(C) GitHub's merge queue.** It handles "current with staging" before a merge, but it needs
  required status checks on PRs. Agent CI runs don't attach to PRs, which is the same thing that
  blocked branch protection's required checks.

## Design

### 1. The pass

`orchestrate.sh` keeps its single concurrency group, so only one pass runs at a time and passes
never race each other. A pass:

1. **Reads the state once:** open agent PRs, ready issues, issues in verification, in-flight agent
   runs (by `displayTitle`, `Agent <mode> #<n>`), the last successful deploy, and the cooldown,
   hold and pipeline-bug state.
2. **Does the shared one-at-a-time steps first**, as now:
   - the usage-limit cooldown, which stops the pass;
   - applying merged plans and corrections;
   - releasing items blocked by pipeline bugs, and the hold;
   - broken staging, which files a deploy-failure bug and stops merges;
   - **at most one merge** (section 3);
   - the release email.
3. **Builds the list of work to start, in priority order:**
   1. deploy-failure fixes;
   2. pipeline bugs;
   3. Eddie's priority issues;
   4. PR rounds Eddie asked for (`eddie-new`, `correction`);
   5. Eddie's human-task replies;
   6. PR steps (rebase, fix, review, arbitrate), oldest PR first;
   7. verifies;
   8. builds, then plans, then follow-up triage, all in today's order: bug, then `eddie`, then
      milestone, then number.
4. **Starts runs down that list** until 10 are in flight. It skips anything that already has a run
   in flight, because one item has at most one run at a time. It also skips anything parked: held,
   `needs-human`, `hold`, `blocked-by-pipeline`, or with an open dependency.
5. **Exits 0** when it started something or there's nothing to do, since agent runs hand back when
   they finish. It exits 11 while waiting on CI or mergeability, as now.

A dispatched run takes a few seconds to show up in the run list, so the pass records what it started
in memory. It never relies on the listing for runs it has just dispatched. The per-number
`agent-<n>` concurrency group in `agent.yml` is a second guard against doubles.

### 2. What can run in parallel

- **Builds:** any `ready` issue whose `Depends on:` issues are all closed. "Chunks build on each
  other" becomes those explicit dependencies, which the plan's issue set already carries. Issues
  without dependencies may be built at the same time, and if they then conflict, the rebase run
  handles it.
- **PR steps:** every open agent PR moves on its own. Its CI, review, fix rounds, arbitration and
  rebases don't wait for other PRs.
- **Verifies:** every issue in `verifying` whose merge is already deployed (section 4) is verified in
  parallel.
- **Plans** still start just in time, once the previous milestone is finished.
- **Follow-up triage:** this adopts Part 2 of `2026-11-28-follow-up-lane-design.md` without its
  lanes: one rolling tracker, and a triage run when the tracker has unticked items and no triage is
  in flight. Follow-up issues are ordinary ready issues with the `follow-up` label and no milestone.

### 3. Merges

- **One merge per pass,** for the oldest approved PR that's ready.
- **"Ready" means all of these:**
  - CI is green on its head;
  - `agent-review` is success;
  - no unread feedback from Eddie;
  - it isn't held;
  - staging isn't broken;
  - fewer than 10 PRs are merged but undeployed;
  - **its branch contains the current `origin/staging`.**
- **If the branch is behind,** the orchestrator rebases it first:
  - mechanically when it applies cleanly, using the fold-free `git rebase`, pushed by a trusted step;
  - through the rebase run when it conflicts.
  
  CI then runs again on the new head. A clean mechanical rebase leaves each commit's own diff
  unchanged, so the review status carries over. The mechanical rebase runs in a trusted workflow job
  from `staging` that has write access to `claude/issue-<n>` branches only, never in the orchestrator
  pass itself.
- **Merges stay serial.** Each merge changes `staging`, which can make the next PR behind, so
  merging one at a time keeps "on top of the current staging" true.

### 4. Deploys

- **Each merge dispatches `deploy-staging.yml`,** as now. Its concurrency group
  (`cancel-in-progress: false`) keeps the running deploy and at most one pending one, and a newer
  pending run replaces the older. So a burst of merges ends in one deploy of the latest head.
- **The undeployed count** is the number of merged agent PRs whose merge commit isn't an ancestor of
  the last successful staging deploy's SHA. At 10, no merge happens until a deploy brings the count
  down.
- **Verification** starts for an issue once its PR's merge commit is an ancestor of the last
  successful deploy. Today it starts on the next successful deploy after the merge.
- **A failed deploy** stops all merges, as now. The deploy-failure bug lists every PR the failed
  deploy included (merged since the last successful one), with their diffs linked, and the fix agent
  finds the cause. Verification waits until staging deploys cleanly again.

### 5. Steering across parallel work

- **A priority issue** goes first in the start list. While it's active, every other agent PR and
  partial build is held, which is today's rule applied to all of them. New ordinary builds don't
  start, but runs already in flight finish.
- **Eddie's PR comments** (`eddie-new`) start that PR's fix round ahead of other PR steps.
- **Parking is per item.** A PR or issue waiting on Eddie parks itself and anything that depends on
  it, not the whole pipeline.

### 6. Cost and limits

- **10 runs is a hard cap.** It counts every in-flight `agent.yml` run, whatever its mode. It's set
  in one place (`MAX_RUNS`), so it's easy to change.
- **The usage-limit cooldown pauses everything,** as now. Runs already in flight finish, and their
  reports give back their try counts.
- **The daily summary reports:**
  - runs started;
  - peak concurrency;
  - time items spent waiting;
  - the undeployed count.

### 7. Decisions from the builder check (my calls unless marked)

- **API budget, and how the pipeline wakes up.** Every job uses the workflow token, which GitHub
  limits to about 1,000 requests an hour for the whole repo, shared by every run. At 10 PRs, polling
  every 20 s blows through that. So:
  - CI gets back its wake-up job: when a branch's CI finishes, it starts the orchestrator. Branches
    now always contain staging's `ci.yml`, and agents can't change workflow files, so the reason it
    was removed no longer applies. (This is a workflow change, and it's part of this design.)
  - The loop stops polling for CI. It polls only for GitHub computing mergeability, at most 3 times.
  - Each pass reads the state with a few list calls (`gh pr list`/`gh issue list` with every field it
    needs) instead of one call per item.
  - Each pass checks the remaining limit first. Below 200 it starts nothing and hands over after the
    reset time.
  - No GitHub App token or other new credential.
- **Rebasing when `staging` gained workflow changes.** The workflow token can't push a branch whose
  new tip brings in `.github/workflows/` changes. So "contains the current staging" ignores commits
  on `staging` that change only `.github/workflows/`. Workflow files can't change what the app does,
  and GitHub's merge creates the merge commit itself. If the branch is behind on anything else, it's
  rebased as in section 3.
- **The branch rule for the trusted rebase job.** It uses publish's code check: only
  `claude/issue-<n>`, leased. No ruleset or scoped app.
- **Slots for urgent work.** Ordinary work (start-list items 5–8) fills at most 8 of the 10 slots.
  Items 1–4 (deploy fix, pipeline bug, priority, Eddie's PR rounds) can always use the last 2. The
  total never goes over 10.
- **Runs in flight when a priority issue becomes active.** They finish. hold.py also holds any item
  whose run was in flight when the hold started, so at release it gets `correction` like everything
  else held.
- **Pipeline-bug storms.** A pipeline bug's signature for a capped agent run is per mode, not per
  item: `agent-review run ended without a result 3 times`. One open pipeline bug for a mode pauses
  that mode for every item until it's fixed. There's one bug, so there's one fix.
- **The merge queue.** Only the next PR in line (the oldest ready) is rebased and re-tested. The
  others wait their turn. That's one CI run per merge, not N².
- **Deploys.**
  - If a deploy fails while a newer one is pending, the pending one still runs. If it goes green,
    staging is no longer broken, and the deploy-failure issue goes to verification as today.
  - Only the deploy fix is exempt from "staging is broken". Today's rule stays: nothing else merges
    while a deploy fix waits for verification.
  - Verifies wait while a deploy is running, as now.
  - **Migrations:** a PR that adds a migration merges only when nothing is waiting to deploy, and
    its deploy goes out on its own. That keeps "expand, then contract in a later deploy" true.
- **Follow-up triage is in this plan.** It brings in the rolling tracker, the triage mode and prompt,
  the agent-report handling, the planner's change and #88 becoming the tracker. It keeps Part 2's
  rules about triage: it waits while a plan is in flight, creates at most 5 issues a run, and
  arbiter follow-ups have no milestone. It drops the lanes.
- **Pipeline changes merging while runs are in flight.** `brief` records the `staging` SHA its
  control files came from, and `publish` copies control files from that same SHA. Each run uses one
  version of the pipeline from start to finish.
- **Little parallelism in the builds themselves.** The M1 and M2 issue sets are strict chains, so
  builds barely overlap at first. Most of the gain comes from PR steps, verifies, follow-ups and
  Eddie's work running alongside. The plan prompt is told to list only real dependencies, so future
  milestones leave more room. "Done" still means verified.
- **Already settled:** the extra Actions minutes and Claude usage (Eddie isn't concerned about
  either limit), and the 10-run cap (Eddie's choice).

### 8. Docs

- **CLAUDE.md "How work flows":** replace "One thing at a time" with:

  > Many things at once: up to 10 agent runs, any number of open PRs. Merges and staging deploys are
  > one at a time, a PR merges only on top of the current `staging`, and at most 10 merged PRs wait
  > for a deploy.

  This is an edit to a section the human side owns, made with Eddie's approval.
- **The orchestrator header** describes the new pass.

### 9. Shipping

This builds on `pipeline/agents-fix-pipeline`, the `pipeline/` layout and the read-only agent runs,
so it ships after that merges. It's built subagent-driven, as before, with a dry run against live
state and a `tests/pipeline/test_orchestrate.py` case for each start rule.

## Left to the builder

- How the pass's in-memory record of started runs is structured.
- Whether "oldest approved PR" means oldest by PR number or by approval time.
- The exact wording of the deploy-failure batch list.
