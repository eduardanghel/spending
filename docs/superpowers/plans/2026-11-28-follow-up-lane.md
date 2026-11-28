# Follow-up Lane Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Follow-ups are triaged into issues and built continuously in their own lane, alongside the milestone lane.

**Architecture:** `orchestrate.sh` runs one pass per lane (`LANE=milestone|followup`). Each lane keeps "one run, one open PR". Deploys and merges stay shared, and there's one orchestrator run. A thing's lane is the `follow-up` label on its issue or PR, and an agent run carries its lane in its run name. A new `triage` mode turns the single rolling tracker into at most 5 chunk-sized follow-up issues at a time.

**Tech Stack:** GitHub Actions, bash, `gh`, jq, Python 3.13 (pipeline scripts), pytest.

**Spec:** `docs/superpowers/specs/2026-11-28-follow-up-lane-design.md`, "Part 2: two lanes". **Depends on** `docs/superpowers/plans/2026-11-28-staging-branch.md` having shipped: `staging` is the integration branch.

## Global Constraints

- Lanes are exactly `milestone` and `followup`. The label is `follow-up`. The tracker is one open issue titled exactly `Follow-ups`, with the label `tracker`.
- Per lane: at most one agent run in flight and one open agent PR, with one exception. A `deploy-failure` PR may open while its lane already has one.
- Shared across lanes: staging deploys and merges, one at a time. The usage-limit cooldown pauses both.
- While a `deploy-failure` issue is open, the follow-up lane starts nothing new, and no PR merges except that issue's own.
- A PR merges only when its branch contains the current `origin/staging`.
- Triage creates at most **5** issues per run. Follow-up issues have **no milestone**.
- Every shell script passes `bash -n` and `shellcheck -S warning`. Commits follow CLAUDE.md "Writing > Commits".

## Review Focus

1. **Both lanes dispatching in the same pass** with one of them seeing the other's run as its own, or neither. Task 2 pins the lane filter with a dry run against a faked run list.
2. **The tracker edited by a merge in one lane while triage in the other is ticking items:** a lost append. Task 4 re-reads the body just before writing, and its test covers an item appended mid-run.
3. **A rebase-before-merge loop:** a branch that's rebased, gets CI, and finds `staging` has moved again because the other lane merged. That's bounded by merges being serial: at most one extra round per merge in the other lane. The Task 3 test checks no rebase happens when the branch already contains `origin/staging`.
4. **Triage dropping an item it didn't decide on:** every unticked item must come back as promoted, covered, dropped or later. Task 4's report rejects a result that misses an item, or names one that doesn't exist.
5. **Follow-up issues counted as milestone work:** step 6 and `prev_milestone_open` must ignore them. A milestone-less issue already falls outside both queries; Task 2's dry run confirms it.

---

### Task 1: One rolling tracker

**Files:**
- Modify: `.github/workflows/scripts/collect-followups.py`
- Create: `tests/pipeline/test_collect_followups.py`

**Interfaces:**
- Produces: `append_items(body: str, items: list[str], pr: int) -> str` (pure). It appends `- [ ] <item> (from #<pr>)` for each item whose text, lowercased and whitespace-collapsed, isn't already on the tracker, ticked or not, ignoring the `(from #N)` suffix. Item numbers are 1-based positions among all checklist lines and never change, because the tracker is append-only.
- Produces: the tracker issue is found by `--label tracker --state open` with title `Follow-ups`, or created without a milestone. The intro reads: "Non-blocking follow-ups from merged PRs. The follow-up lane triages them into issues whenever it's free."

- [ ] **Step 1: Failing tests:**
  - `test_appends_new_items`
  - `test_skips_items_already_present_even_if_ticked`
  - `test_skip_ignores_case_whitespace_and_source_suffix`
  - `test_keeps_existing_lines_unchanged`, which also checks the result's checklist lines start with the old ones in order.
- [ ] **Step 2:** `uv run pytest tests/pipeline/test_collect_followups.py -v`. Expected: FAIL (no `append_items`).
- [ ] **Step 3: Implement** `append_items`, and switch `main()` to the single tracker with no milestone. Load the script in tests with `importlib.util.spec_from_file_location`.
- [ ] **Step 4:** the tests pass, then `make check` passes.
- [ ] **Step 5: Commit**: "Collect follow-ups on one tracker without repeats".

### Task 2: Two lanes in the orchestrator

**Files:**
- Modify: `.github/workflows/agent.yml`: add the input `lane` (choice `milestone|followup`, default `milestone`); change `run-name` to `"Agent ${{ inputs.mode }} #${{ inputs.number }} · ${{ inputs.lane }}"`; add `triage` to the mode options.
- Modify: `.github/workflows/scripts/orchestrate.sh`
- Modify: `.github/workflows/scripts/orchestrate-loop.sh`
- Modify: `.github/workflows/scripts/agent-report.sh`: `gh pr create` adds `--label follow-up` when the issue has it.

**Interfaces:**
- Produces, in `orchestrate.sh`:
  - `LANE` env, default `milestone`;
  - `in_lane` (a jq filter over an object with `labels`: true when `follow-up` is present exactly when `LANE=followup`);
  - `dispatch <mode> <number>`, which passes `-f lane="$LANE"`.
- Produces: `active_runs agent.yml` counts only runs whose `displayTitle` ends in `· $LANE`. A run with no lane suffix (from before this change) counts as `milestone`.
- Produces: `orchestrate-loop.sh` runs `LANE=milestone orchestrate.sh` then `LANE=followup orchestrate.sh` on each pass, and combines their exit codes. Any non-0/10/11 code is an error, as today. Otherwise any 10 means look again now, any 11 means poll, and both 0 means done.

- [ ] **Step 1: Lane-filter every step**, as follows:
  - **Step 1:** `active_runs` runs per lane. A running deploy no longer exits here; it blocks only merges, deploys and verifies, which check `deploy_running` themselves.
  - **Step 2:** iterate only the PRs that pass `in_lane`. "Busy" and "parked" are per lane. A `deploy-failure` PR is always picked first.
  - **Steps 5 and 7:** only issues that pass `in_lane`.
  - **The deploy-fix exception:** in the milestone lane, a busy lane (an open PR that isn't parked) no longer ends the pass when a `deploy-failure` issue is `ready` with no PR. Step 7 may then start that build, and only that one.
  - **Shared steps** (0 cooldown, 3 plans, 4 broken staging, 6 release): run only when `LANE=milestone`.
  - **Step 7 under `LANE=followup`:** start nothing while any `deploy-failure` issue is open, or while a plan issue is `in-progress` or has an open plan PR.
  - **The merge in step 2:** only when no deploy is running, and no `deploy-failure` issue is open other than this PR's own.
- [ ] **Step 2: Dry run** against live state: `DRY_RUN=true` with each `LANE`. Expected: the milestone lane logs today's decisions. The follow-up lane logs "nothing to do", or the triage dispatch once Task 4 lands. Neither lane sees the other's PR.
- [ ] **Step 3: Lint.** Commit: "Run milestone work and follow-ups in separate lanes".

### Task 3: Merge only on top of the current staging

**Files:**
- Modify: `.github/workflows/scripts/orchestrate.sh` (step 2, before the merge)
- Create: `.github/workflows/scripts/rebase-clean.sh`
- Create: `tests/pipeline/test_rebase_clean.py`

**Interfaces:**
- Produces: `rebase-clean.sh <branch> <expected-head-sha>`.
  - **Exit 0:** it checked out the branch, ran `git rebase origin/staging` without conflicts, and pushed with `--force-with-lease=<branch>:<expected-head-sha>`. It prints the new head SHA.
  - **Exit 3:** the rebase conflicted. It aborted and pushed nothing.
  - **Exit 4:** the branch already contains `origin/staging`, so there was nothing to do.
- Produces: the orchestrator copies `agent-review` and `agent-arbiter` statuses to the new head with the description suffix "(carried over a clean rebase)". The suffix replaces any existing one, as `agent-report.sh` already does for rebases.

- [ ] **Step 1: Failing tests**, using local temp repos as in `test_promote.py`, and asserting the exit code and the branch head on the bare repo:
  - `test_clean_rebase_pushes_new_head`
  - `test_conflict_aborts_and_pushes_nothing`
  - `test_up_to_date_does_nothing`
  - `test_lease_refuses_if_branch_moved`
- [ ] **Step 2:** the tests fail. **Step 3:** implement. **Step 4:** the tests pass, then `make check` passes.
- [ ] **Step 5: Wire it in.** After "CI green and review approved", and before `MERGEABLE`:
  - If `git merge-base --is-ancestor origin/staging <head>` fails, run `rebase-clean.sh`. The orchestrator's checkout becomes a full clone of `staging` with `fetch-depth: 0`, not a sparse one.
  - **Exit 0:** carry the statuses, dispatch CI on the branch, `exit $POLL`.
  - **Exit 3:** dispatch the existing `rebase` mode, under the same `rebase-N` cap.
- [ ] **Step 6: Commit**: "Rebase onto staging before merging".

### Task 4: The triage run

**Files:**
- Create: `.github/workflows/prompts/triage.md`
- Create: `.github/workflows/scripts/apply-triage.py`
- Create: `tests/pipeline/test_apply_triage.py`
- Modify: `.github/workflows/agent.yml`:
  - the schema gains `triage` items: `{"item": int, "decision": "promoted|covered|dropped|later", "where": str, "reason": str}`;
  - the `followups` description adds "triage: the new issues (title, body)".
- Modify: `.github/workflows/scripts/agent-context.sh`:
  - a `triage` case writes `.agent/tracker.md` (its unticked items, numbered), `.agent/followup-issues.json` (open `follow-up` issues) and `.agent/milestone-issues.json` (open issues in open milestones);
  - model opus, 150 turns.
- Modify: `.github/workflows/scripts/agent-report.sh`: `triage:done` calls `apply-triage.py`.
- Modify: `.github/workflows/scripts/orchestrate.sh`:
  - step 7 under `LANE=followup`: when no `follow-up` issue is `ready` and the tracker has unticked items, `dispatch_capped triage <tracker>` (on the issue).

**Interfaces:**
- Produces: `tick(body: str, numbers: set[int]) -> str` (pure). It ticks those checklist positions and leaves every other byte alone.
- Produces: `validate(unticked: set[int], triage: list[dict], issues: list[dict]) -> list[str]`, which returns errors. Every unticked number must appear exactly once. No number may fall outside the unticked set. There can be at most 5 issues. Every `promoted` item's `where` must name an issue by title.
- Produces: `apply-triage.py RESULT_JSON TRACKER_NUMBER RUN_URL`:
  1. validates, and exits 1 with the errors on a comment if invalid;
  2. creates the issues with the labels `follow-up`, `kind:chunk` and `ready`, and no milestone;
  3. re-reads the tracker body and writes `tick(...)` over the promoted, covered and dropped numbers;
  4. comments the triage table (`| # | Follow-up | Decision | Where / why |`).

- [ ] **Step 1: Failing tests**:
  - `test_tick_only_named_positions`
  - `test_tick_survives_items_appended_after_read` (tick a body that gained two lines since the numbers were taken)
  - `test_validate_rejects_missing_item`
  - `test_validate_rejects_unknown_item`
  - `test_validate_rejects_more_than_five_issues`
  - `test_validate_accepts_later`
- [ ] **Step 2:** the tests fail. **Step 3:** implement. **Step 4:** the tests pass, then `make check` passes.
- [ ] **Step 5: Write `triage.md`.** It covers:
  - the four decisions, and "every item gets one";
  - group related items into chunk-sized issues ("atomic but not tiny"), most valuable first, at most 5;
  - check the code before calling something covered;
  - **drop polish** (style, wording, "could be nicer") unless it's cheap and clearly worth it, because follow-up PRs make follow-ups too;
  - issue bodies use the milestone chunk shape: why, what, and acceptance criteria with how each is checked on staging;
  - read-only, so don't commit.
- [ ] **Step 6: Commit**: "Triage follow-ups into issues when the lane is free".

### Task 5: Planner, arbiter, digest and CLAUDE.md

**Files:**
- Modify: `.github/workflows/prompts/plan.md`:
  - remove "Triage the open follow-up trackers" and the `trackers` key;
  - add: "Open follow-up issues are in `.agent/followup-issues.json`. Don't plan the same work. If a chunk covers one, list it under `retire` with the reason."
- Modify: `.github/workflows/scripts/agent-context.sh`: the plan case writes `.agent/followup-issues.json` instead of `followups.json`.
- Modify: `.github/workflows/scripts/apply-plan.py`: drop the `trackers` handling.
- Modify: `.github/workflows/scripts/agent-report.sh`: the arbiter's issues get `follow-up` and no milestone.
- Modify: `.github/workflows/scripts/digest-facts.sh`:
  - the "Follow-up trackers" section becomes "Follow-up lane";
  - it shows the tracker's unticked count, open follow-up issues by state, and follow-up issues closed in the period.
- Modify: `CLAUDE.md` "How work flows":
  - a **Follow-ups** bullet: "Follow-ups go on the `Follow-ups` tracker. Whenever the follow-up lane is free, a triage run turns them into issues, which are built like any chunk.";
  - "One thing at a time" becomes "One thing at a time per lane: one agent run and one open agent PR in each of the milestone and follow-up lanes. Deploys and merges are one at a time across both."

- [ ] **Step 1: Make the edits.** **Step 2:** `make check` and lint pass. **Step 3: Commit**: "Hand follow-ups to their own lane instead of the planner".

### Task 6: Review, ship, switch on

- [ ] **Step 1:** an independent review of the whole branch by a fresh agent. Fold its fixes into their commits.
- [ ] **Step 2:** PR into `staging`, CI green, merge.
- [ ] **Step 3: Turn #88 into the rolling tracker.** Run `gh issue edit 88 --title "Follow-ups" --milestone ""`, and replace its intro line with Task 1's.
- [ ] **Step 4: Watch.** Trigger the orchestrator and watch the follow-up lane's first triage run and the issues it files, while the milestone lane carries on. Report both to Eddie.
