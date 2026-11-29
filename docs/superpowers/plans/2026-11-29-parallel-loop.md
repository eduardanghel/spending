# Parallel Loop Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** the orchestrator runs the whole loop in parallel, with up to 10 agent runs at once. Merges stay serial, on top of the current `staging`. Deploys queue, and a newer one replaces any still waiting. At most 10 merged PRs wait for a deploy.

**Architecture:** `orchestrate.sh` stays a single stateless pass, behind one concurrency group. Each pass:
1. reads the state in a few batch calls into a snapshot;
2. does the shared serial steps, with at most one merge;
3. builds a prioritised start list;
4. dispatches down it until the cap.

A trusted workflow job does mechanical rebases. CI wakes the orchestrator when it finishes, so the loop no longer polls for CI.

**Tech Stack:** GitHub Actions, bash, `gh` (REST and GraphQL), jq, Python 3.13 and pytest (the `tests/pipeline` harnesses).

**Spec:** `docs/superpowers/specs/2026-11-29-parallel-loop-design.md`. This plan depends on `pipeline/agents-fix-pipeline` having merged: the `pipeline/` layout, read-only agent runs with `brief`/`work`/`publish`, pipeline bugs, `hold.py`, and `owner_event.py`.

## Global Constraints

- **Caps.** `MAX_RUNS=10` agent runs in flight in total. `URGENT_RESERVE=2`: start-list items 5–8 may only fill up to `MAX_RUNS - URGENT_RESERVE` = 8, while items 1–4 may use all 10. `MAX_UNDEPLOYED=10`. All three are set in one place at the top of `orchestrate.sh`.
- **One run per item.** An item is an issue number or a PR number. It never has more than one run in flight.
- **Merges.** At most one merge per pass, always on top of `origin/staging`. Commits on `staging` that change only `.github/workflows/` don't count as "behind".
- **API budget.** Every pass first checks `gh api rate_limit` for the workflow token. If `core.remaining` is below 200, the pass starts nothing and hands over after the reset.
- **Steering rules still hold:** Eddie's feedback, priority holds, corrections, pipeline-bug blocking and the usage-limit cooldown.
- **Code and commit standards:**
  - Shell: `set -euo pipefail`, `bash -n`, `shellcheck -S warning`. Writes go through `act`, so `DRY_RUN` holds.
  - Python: ruff, ruff format and mypy `--strict`.
  - Workflows: `actionlint`.
  - Commits follow CLAUDE.md, with no fixups left unfolded.

## Review Focus

1. **Double dispatch within a pass and across passes.** The same item must never get two runs. Task 2's test dispatches twice for one item in one pass, and again across two passes where the listing lags.
2. **Clashes between parallel merges.** A PR approved on an old base must never merge without first containing the current staging. Task 3's test merges PR A, then expects PR B to be rebased, not merged.
3. **Deploy-queue edge cases.** A superseded pending deploy never wakes the orchestrator. A failed deploy with a newer one pending must resolve without anyone stepping in. Pinned in Task 5.
4. **Urgent work starved by ordinary work.** With 8 builds in flight, a deploy fix must still start. Pinned in Task 2.
5. **A pass seeing a run that's in its hand-back job and exiting with nothing left to wake it.** Pinned in Task 8.

---

### Task 1: A pass state snapshot and the API-budget guard

**Files:**
- Create: `pipeline/scripts/snapshot.py`. It runs a GraphQL query plus `gh run list` and prints one JSON snapshot.
- Modify: `pipeline/scripts/orchestrate.sh`. Read the snapshot once per pass and stop making per-item reads where the snapshot has the data.
- Test: `tests/pipeline/test_snapshot.py` and `tests/pipeline/test_orchestrate.py`.

**Interfaces:**
- `snapshot.py` prints `{ "rate_remaining": int, "rate_reset": int, "prs": [...], "issues": [...], "runs": [...], "deploys": {...} }`, where:
  - each **PR** has `number, headRefName, headRefOid, labels, mergeable, mergeStateStatus, statuses {agent-review, agent-arbiter}, ci {status, conclusion} for its head, comments_count`;
  - each **issue** has `number, labels, body, milestone, state` (open issues only);
  - each **run** is an `agent.yml` run that isn't completed: `{databaseId, displayTitle, mode, number, publish_done: bool}`;
  - **`deploys`** has `{last_success_sha, last_conclusion, running: bool, pending: bool}`.

  It uses at most 6 API calls.
- The `orchestrate.sh` helper `snap '<jq>'` reads from `$SNAP_FILE`.

- [ ] **Step 1: Write the failing tests.**
  - `test_snapshot_shapes_from_fixture` feeds the GraphQL and REST responses through a fake `gh` and checks the JSON.
  - `test_pass_stops_when_rate_low` uses `rate_remaining` 150 and expects no dispatch and a handover log.
- [ ] **Step 2:** run them and watch them fail. **Step 3:** implement. **Step 4:** run them and watch them pass. Then run `make lint type`, shellcheck, and the DRY_RUN pass.
- [ ] **Step 5: Commit** "Read the pipeline's state once per pass".

### Task 2: Start everything ready, up to the cap

**Files:**
- Modify: `pipeline/scripts/orchestrate.sh`, steps 2, 5 and 7. Remove the "busy, exit 0" and "one open agent PR" exits. Build the start list. Dispatch down it.
- Test: `tests/pipeline/test_orchestrate.py`.

**Interfaces:**
- **Start list order** (spec §1.3):
  1. deploy-failure fixes;
  2. pipeline bugs;
  3. priority;
  4. PRs with `eddie-new` or `correction`;
  5. human-task replies (`human-reply`);
  6. PR steps (rebase, fix, review, arbitrate), oldest PR first;
  7. verifies (Task 5 decides which are eligible);
  8. builds, then plans, then triage (Task 10), using today's order: bug, `eddie`, milestone, number.
- **An item is skipped when any of these holds:**
  - it has a run in `snapshot.runs` with that number;
  - it's in the pass's `started` set;
  - it's parked: `held`, `needs-human`, `hold`, `blocked-by-pipeline`, a priority hold for ordinary items, or a dependency that isn't closed;
  - its mode is paused by a pipeline bug (Task 7).
- **The cap:** `in_flight = len(snapshot.runs) + len(started)`. Items 1–4 need `in_flight < MAX_RUNS`. Items 5–8 need `in_flight < MAX_RUNS - URGENT_RESERVE`.
- **`dispatch`** no longer waits on `await_run`. It records the item in `started`.
- **Plans** still start just in time, once the previous milestone is finished, as today.

- [ ] **Step 1: Write the failing tests.**
  - `test_starts_reviews_and_builds_together`: 3 PRs needing review plus 2 buildable issues give 5 dispatches.
  - `test_cap_of_ten`: 12 ready items give 10 dispatches, given 0 in flight.
  - `test_urgent_reserve`: 8 builds in flight plus a deploy-failure issue, and the fix starts.
  - `test_no_double_dispatch_in_pass`: one PR that is both behind and needs review gets only one dispatch.
  - `test_running_item_not_restarted`: an item with a run in the snapshot gets no dispatch.
  - `test_parking_is_per_item`: a `needs-human` PR doesn't stop other PRs.
  - `test_dependency_gates_build`: "Depends on: #N" with #N open gives no build.
- [ ] **Steps 2–4:** red, implement, green, then the checks.
- [ ] **Step 5: Commit** "Start every ready piece of work, up to ten runs".

### Task 3: Serial merges on top of the current staging

**Files:**
- Modify: `pipeline/scripts/orchestrate.sh`, the merge step.
- Create: `pipeline/scripts/behind.sh <pr-head-sha>`. It prints `behind` or `current`, ignoring `staging` commits that touch only `.github/workflows/`. It uses `git merge-base --is-ancestor` plus `git log --format= --name-only <base>..origin/staging`. The orchestrator checkout is a full clone of `staging`.
- Test: `tests/pipeline/test_behind.py` (local temp repos) and `tests/pipeline/test_orchestrate.py`.

**Interfaces:**
- **Ready to merge** (spec §3) means all of these hold:
  - CI succeeded on the head;
  - `agent-review` is success;
  - no `eddie-new`/`eddie` unread, using the existing pre-merge owner-feedback check;
  - the PR isn't held or parked;
  - staging isn't broken;
  - `undeployed < MAX_UNDEPLOYED`;
  - `behind.sh` prints `current`;
  - if the PR adds a file under `*/migrations/`, then `undeployed == 0`.
- **Picking the PR:** take the oldest by PR number among ready PRs, and merge only it. If the oldest approved PR is `behind`, mark it for a rebase (Task 4) and don't merge anything else this pass.
- **Undeployed count:** the number of merged agent PRs whose merge commit isn't an ancestor of `deploys.last_success_sha`. Count them from `git log --merges --first-parent <last_success_sha>..origin/staging` subjects ending `(#N)`.
- **After a merge,** dispatch `deploy-staging.yml` as today.

- [ ] **Step 1: Write the failing tests.**
  - `test_behind_ignores_workflow_only_commits`
  - `test_behind_when_app_changed`
  - `test_merge_oldest_ready_only`
  - `test_no_merge_at_ten_undeployed`
  - `test_migration_waits_for_empty_queue`
  - `test_behind_pr_gets_rebase_not_merge`
- [ ] **Steps 2–4:** red, implement, green, then the checks.
- [ ] **Step 5: Commit** "Merge one ready PR at a time, on top of staging".

### Task 4: A trusted job for clean rebases

**Files:**
- Create: `.github/workflows/rebase.yml`, dispatched with input `pr`. It needs `contents: write`, `statuses: write` and `actions: write`, and no OIDC. It:
  1. checks out `staging` with full history;
  2. takes its control files from `staging`;
  3. checks that the PR's head is `claude/issue-<n>`, comes from this repo, and is an open `agent-pr`;
  4. runs `rebase-clean.sh`;
  5. if that's clean and the rebased range changes no files under `.github/workflows/`, pushes with `--force-with-lease=<branch>:<head>`;
  6. carries the `agent-review` and `agent-arbiter` statuses to the new head with "(carried over a clean rebase)";
  7. dispatches CI on the branch;
  8. hands back to the orchestrator;
  9. if the rebase conflicts, exits with a step output `conflict`, and the orchestrator dispatches the agent `rebase` mode under the `rebase-N` cap.
- Create: `pipeline/scripts/rebase-clean.sh <branch> <expected-head>`. Exit codes: 0 means rebased (it prints the new head), 3 means conflict (aborted), 4 means already current.
- Modify: `pipeline/scripts/orchestrate.sh` so a behind PR dispatches `rebase.yml`, not the agent.
- Test: `tests/pipeline/test_rebase_clean.py`.

- [ ] **Step 1: Write the failing tests.** All use temp repos:
  - `test_clean_rebase_prints_new_head`
  - `test_conflict_aborts`
  - `test_already_current`
  - `test_lease_refuses_if_branch_moved`
- [ ] **Steps 2–4:** red, implement, green. Then run actionlint, and write a trace in the report for each case: clean, conflict, workflow-touching.
- [ ] **Step 5: Commit** "Rebase approved PRs onto staging with a trusted job".

### Task 5: Deploy-aware verification and broken staging

**Files:**
- Modify: `pipeline/scripts/orchestrate.sh`, steps 4 and 5.
- Test: `tests/pipeline/test_orchestrate.py`.

**Interfaces:**
- **Verifies.** An issue labelled `verifying` is eligible only when:
  - its PR's merge commit is an ancestor of `deploys.last_success_sha`;
  - and no deploy is running.

  Eligible verifies go on start list item 7.
- **Broken staging.** This is the case when `deploys.last_conclusion` is `failure` and nothing is pending. It blocks every merge except the deploy-failure issue's own PR. The deploy-failure bug body lists every PR merged in `<last_success_sha>..<failed sha>`, with links.
- **A newer deploy succeeding** after a failure clears broken staging. The deploy-failure issue then goes to verification as today.
- **While a deploy-failure issue is in verification,** nothing else merges. This is today's rule, kept.

- [ ] **Step 1: Write the failing tests.**
  - `test_verify_waits_until_deployed`
  - `test_verify_waits_while_deploy_running`
  - `test_deploy_failure_lists_batch`
  - `test_newer_green_deploy_clears_broken`
  - `test_only_deploy_fix_merges_when_broken`
- [ ] **Steps 2–4:** red, implement, green, then the checks.
- [ ] **Step 5: Commit** "Verify what's deployed, and list a failed deploy's batch".

### Task 6: Holds across parallel runs

**Files:**
- Modify: `pipeline/scripts/hold.py` and `pipeline/scripts/orchestrate.sh`.
- Test: `tests/pipeline/test_hold.py`.

**Interfaces:**
- **New `HoldState` field:** `in_flight: list[int]`, the item numbers with runs in the snapshot.
- **When a priority issue becomes active:** hold every in-flight item that isn't the priority issue's own or a `deploy-failure` item. Hold it like a partial build: `held` goes on the issue or PR, so its output is held and gets `correction` at release.
- **The rest of the hold rules** are unchanged.

- [ ] **Step 1: Write the failing test** `test_in_flight_items_are_held_when_priority_starts`.
- [ ] **Steps 2–4:** red, implement, green, then the checks.
- [ ] **Step 5: Commit** "Hold work that was already running when a correction lands".

### Task 7: One pipeline bug per mode

**Files:**
- Modify: `pipeline/scripts/orchestrate.sh` (`file_capped`) and `pipeline/scripts/pipeline_bug.py` (`--open-steps` already lists steps).
- Test: `tests/pipeline/test_orchestrate.py` and `tests/pipeline/test_pipeline_bug.py`.

**Interfaces:**
- **The signature** for a capped agent run is `agent-<mode> run ended without a result 3 times`, with no item number. Each item is passed in `--related`.
- **An open bug with step `agent-<mode>`** pauses that mode for every item in Task 2's start list.

- [ ] **Step 1: Write the failing tests.**
  - `test_capped_runs_share_one_bug_per_mode`
  - `test_open_mode_bug_pauses_that_mode_only`
- [ ] **Steps 2–4:** red, implement, green, then the checks.
- [ ] **Step 5: Commit** "File one pipeline bug per failing mode".

### Task 8: Wake-ups instead of CI polling

**Files:**
- Modify:
  - `.github/workflows/ci.yml`: add a `wake` job. It `needs` every job, runs `if: always() && github.ref != 'refs/heads/staging' && github.ref != 'refs/heads/main'`, has `actions: write`, and runs `gh workflow run orchestrator.yml --ref staging`.
  - `pipeline/scripts/orchestrate-loop.sh`: poll only while mergeability is `UNKNOWN`, at most 3 times. "CI running" no longer polls; the pass exits 0.
  - `pipeline/scripts/orchestrate.sh`: in-flight means `publish_done == false`, so a run in its hand-back job isn't counted as blocking.
- Test: `tests/pipeline/test_orchestrate_loop.py` and `tests/pipeline/test_orchestrate.py`.

- [ ] **Step 1: Write the failing tests.**
  - `test_ci_running_exits_zero_not_poll`
  - `test_mergeability_poll_capped_at_three`
  - `test_run_in_hand_back_not_counted`
- [ ] **Steps 2–4:** red, implement, green. Then run actionlint and the checks.
- [ ] **Step 5: Commit** "Let CI wake the orchestrator instead of polling for it".

### Task 9: One pipeline version per run

**Files:**
- Modify: `.github/workflows/agent.yml`. `brief` outputs `control_sha`, which is `git rev-parse HEAD` of its staging checkout. `publish` checks out that SHA, not the tip of `staging`, and takes its control files from it.

- [ ] **Step 1:** implement it, run actionlint, and write a trace in the report: a pipeline PR merges between `brief` and `publish`, and `publish` still uses the old SHA.
- [ ] **Step 2: Commit** "Run each agent run on one version of the pipeline".

### Task 10: Follow-up triage

This adopts Tasks 1, 4 and 5 of `docs/superpowers/plans/2026-11-28-follow-up-lane.md` **without the lanes**. Use their interfaces and tests as written, with these changes:
- **No `LANE`, and no `· <lane>` run name.** Triage is a normal start-list item, item 8, after plans. It starts when no follow-up issue is `ready`, the tracker has unticked items, no triage run is in flight and no plan is in flight.
- **Paths are under `pipeline/`.** The protected `owner_event.py` isn't touched.
- **Follow-up issues** are ordinary issues: `follow-up`, `kind:chunk`, `ready`, and no milestone.
- **Arbiter follow-ups** get `follow-up` and no milestone.

- [ ] Follow that plan's steps for its Tasks 1, 4 and 5, and commit each as it says.

### Task 11: Prompts, docs and the daily summary

**Files:**
- `pipeline/prompts/plan.md`: "List only real dependencies in `depends_on`. Independent chunks can be built at the same time."
- `CLAUDE.md` "How work flows": replace "One thing at a time" with the text in spec §8.
- The `orchestrate.sh` header: the new pass, step by step.
- `pipeline/scripts/digest-facts.sh`: runs started in the period, peak concurrency, the undeployed count, and the open follow-up count.

- [ ] **Step 1:** make the edits, then run the checks. **Step 2: Commit** "Describe the parallel loop".

### Task 12: Review, ship, switch on

- [ ] **Step 1:** a fresh agent reviews the whole branch. Fold its fixes into their commits.
- [ ] **Step 2: Ship.**
  1. Set `AGENTS_PAUSED=true`.
  2. Wait until no agent run is in flight or queued.
  3. Open the PR into `staging`, get CI green, and merge.
  4. Rename #88 to "Follow-ups" and clear its milestone.
  5. Unpause.
- [ ] **Step 3: Watch the first hour.**
  - peak concurrency;
  - merges on top of staging;
  - one deploy after a burst of merges;
  - verifies after the deploy;
  - the rate-limit headroom in the logs.

  Report it to Eddie.
