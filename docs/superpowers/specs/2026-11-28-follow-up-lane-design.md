# A staging branch, and a follow-up lane alongside milestone work

## Why

Review and PR follow-ups are recorded but almost never built. They pile up on a
per-milestone tracker (M1's, #62, has 118 items, many of them repeats), and the only
thing that reads them is the next milestone's planner, once per milestone. Eddie wants
follow-up work done continuously, at the same time as milestone work, rather than
in sequence with it. If the two lanes conflict, the existing rebase run fixes it.

GitHub Actions minutes and the Claude usage limit are not constraints: Eddie will raise
either if needed. Both lanes run flat out.

With two lanes, main would hold a mix of verified and unverified work at any moment, and
prod promotes from main. So Eddie also wants **a separate `staging` branch** that all work
merges into and staging deploys from. Promoting to prod moves the whole of `staging` onto
`main`, and `main` is then exactly what's in prod.

## Goals

- Follow-ups become real issues and get built, reviewed, merged and verified on staging,
  continuously, while the milestone lane keeps going.
- Each note is handled once: duplicates collapse, obsolete ones are dropped with a reason,
  related ones are grouped into one chunk-sized issue.
- The milestone lane is no slower than it is today.

## Non-goals

- More than two lanes, or parallel builds within a lane.
- Changing how milestone planning, review, fix, arbitration or verification work, beyond
  what's needed to know which lane a thing belongs to.

## Anti-goals

- **An endless polish loop.** Follow-up PRs produce their own follow-ups. Triage must be
  willing to drop polish, or the follow-up lane churns forever on nits.
- **The follow-up lane getting in the milestone lane's way**, for example by holding a
  deploy or a merge the milestone lane is waiting on for long, or by its failures pausing
  milestone work.
- **Losing notes silently.** Every tracker item ends up promoted, dropped with a reason, or
  still open on the tracker.

## Approaches considered

- **A. An issue per follow-up, triaged as each PR merges.** Simple trigger, but one triage
  run per merge, many tiny issues, and related notes from different PRs are hard to group.
- **B. Triage the whole tracker whenever the follow-up lane is free (chosen).** Seeing every
  open note at once is what makes de-duplication and sensible grouping possible, and the
  lane is never idle while notes wait. A note waits until the lane is free, usually hours.
- **C. No triage; the follow-up agent works straight off the tracker.** Fewest moving parts,
  but follow-ups would have no acceptance criteria and nothing would verify them on staging.

Eddie picked **B**.

## Design

This is two pieces of work, shipped as two PRs in this order: the branch model first,
because every later PR, including the lanes, targets the new branch.

### Part 1: a `staging` branch

- **`staging`** is where all work lands: agent PRs, Eddie's and my pipeline PRs. Staging
  deploys run on pushes to it. It becomes the repo's **default branch**, so PRs, the cron,
  `workflow_run` and `workflow_dispatch` all use its copy of the workflows, and pipeline
  changes take effect as soon as they merge. _(My call: with `main` as default, workflow
  changes would only take effect after a prod promotion.)_
- **`main`** is what's in prod, and only moves when Eddie promotes. Nobody merges PRs into it.
- **Promotion** is one command Eddie runs locally, `make promote`, with his own git and
  `gh` login. GitHub doesn't let a workflow's own token push commits that touch
  `.github/workflows/`, so a workflow can't move `main` itself, and Eddie chose this over
  storing a long-lived GitHub credential that could. The command:
  1. finds the last commit that deployed successfully to staging;
  2. checks `main` can fast-forward to it, and stops if not (someone committed to `main`);
  3. pushes it to `main`, which keeps the same commits and SHAs, so history is as it is on
     `staging` and the image tag matches;
  4. starts *Deploy prod* on `main` as Eddie, so the GCP prod gate (a `workflow_dispatch` on
     `refs/heads/main` by the owner) is unchanged.
- **Deploy prod** deploys `main`'s head. It checks that commit deployed successfully to
  staging first, because that's the image it promotes. Started from the Actions page, it
  redeploys what's already on `main`.
- **The release email** lists everything promotion would take since the last one, from
  both lanes, with each issue's verification state, so Eddie decides with the full
  picture. It's still sent when a milestone finishes; Eddie can also promote at any time.
- **Everything that says `main` today** in the pipeline moves to `staging`: `--ref main`
  dispatches, the orchestrator's checkout, `origin/main` in merge-bases, rebases, review
  diffs and the CI `history` job, `gh pr create --base`, deploy-staging's trigger and its
  `--branch main` lookups, deploy-prod's "last successful staging deploy" lookup, the CI
  `if: github.ref != 'refs/heads/main'` guards, CLAUDE.md and the prompts. The release
  email tells Eddie to run `make promote`.
- **GCP:** the staging deployer's Workload Identity binding is on `refs/heads/main`
  (`infra/bootstrap/main.tf`, `deployer_member`). It moves to `refs/heads/staging`. That's a
  bootstrap change, so it's applied by hand as part of shipping this, before the switch.
- **Switch-over:** create `staging` from `main`'s head, apply the bootstrap change, merge
  the PR (into `main`, the last PR to do so), fast-forward `staging` to it, make `staging`
  the default branch, and retarget any open PRs. The pipeline is paused
  (`AGENTS_PAUSED=true`) during the switch.

### Part 2: two lanes

#### The lanes

- **Milestone lane:** plan issues, milestone chunks, and bugs from failed deploys or failed
  verification of milestone work. This is everything the pipeline does today.
- **Follow-up lane:** issues labelled `follow-up`, and the `triage` run that creates them.

Each lane keeps today's rule: one agent run, one open agent PR, one thing at a time, and
"chunks build on each other, so nothing new starts while the lane's PR waits on Eddie".
A thing's lane comes from the `follow-up` label: on the issue, and copied onto its PR when
agent-report creates the PR. An agent run's lane is the lane of the issue or PR it's for.

**Shared, still one at a time across both lanes:**
- staging deploys (the `deploy-staging` concurrency group already does this), and merges;
- the usage-limit cooldown, which pauses both lanes.

**Broken staging pauses the follow-up lane.** While a deploy-failure issue is open, the
follow-up lane starts nothing new (runs in flight may finish). Deploy fixes stay in the
milestone lane.

**Broken staging stops all merges except the fix.** While a deploy-failure issue is open,
no other PR merges in either lane, so the fix is verified against the code it fixed. A
deploy fix may open its PR even while the milestone lane already has one open: it's the one
exception to "one open PR per lane", so staging isn't left broken for hours behind a PR
that can't merge anyway. _(Builder-check call.)_

**A PR merges only on top of the current `staging`.** With two lanes, `staging` moves
under approved PRs, and GitHub only sees textual conflicts. Two migrations in the same app, for example,
merge cleanly and then break the deploy. So before merging, if `staging` has moved past the
PR's base, the orchestrator rebases the branch: mechanically when it applies cleanly, with
the rebase run when it conflicts. CI then runs again on the new head. A clean mechanical
rebase changes no commit's own diff, so the `agent-review` and `agent-arbiter` statuses
carry over and no re-review is needed. A conflicted rebase is re-reviewed as today. This
costs one extra CI run per merge when the other lane merged first. _(Builder-check call.)_

**A running deploy blocks only what depends on it:** merges, new deploys and verify runs,
in either lane. Builds, reviews and fixes in either lane may start while a deploy runs.
Today step 1 waits on a running deploy for everything; with two lanes that would idle both
for every deploy.

#### Follow-up issues

- Labels `follow-up`, `kind:chunk`, `ready`. **No milestone**, so they never hold up a
  milestone's release email (step 6), and the planner's "previous milestone finished" check
  ignores them.
- Same body shape as milestone chunks: why, what, and acceptance criteria. Criteria that
  can be checked on staging get acceptance tests, or say why not, as CLAUDE.md requires.
- Built, reviewed, fixed, arbitrated, merged and verified exactly like milestone chunks.
- The arbiter's "worth doing later" issues become follow-up issues too, without a milestone,
  instead of landing in the milestone.

#### One rolling tracker

- Replace per-milestone trackers with one open issue, **"Follow-ups"** (label `tracker`).
  `collect-followups.py` appends every merged PR's follow-ups to it, whatever the milestone,
  skipping exact duplicates of items already on it (open or ticked).
- Each item stays a checklist line with its source (`(from #69)`).

#### The triage run

A new agent mode, `triage`, in the follow-up lane, on the tracker issue.

- **When:** the follow-up lane is idle (no run, no open follow-up PR), no follow-up issue is
  `ready`, and the tracker has unticked items. It also waits while a plan run or plan PR is
  in flight, so a planner and triage don't both act on the same notes.
- **Input:** the tracker's unticked items, numbered; the open follow-up issues; the open
  milestone issues (so it doesn't duplicate planned work); and the repo.
- **For every unticked item it decides one of:**
  - **promoted:** part of one of the new issues it creates;
  - **covered:** already handled by an open issue, planned milestone work, or the current
    code (it checks);
  - **dropped:** with a one-line reason (obsolete, not worth it, too small to matter);
  - **later:** left unticked for a future triage, for example because it depends on
    milestone work that hasn't landed.
- **Output:** at most **5 new issues** per run, most valuable first. Each one is a coherent,
  chunk-sized piece of work ("atomic but not tiny"). Things that need Eddie (cost, scope,
  security) still go through the normal `needs_approval` path when built.
- **Strict on polish:** style nits, wording and "could be nicer" notes are dropped unless
  they're cheap and clearly worth it. This is what stops follow-ups breeding follow-ups.
- **agent-report** creates the issues, ticks every promoted, covered and dropped item on the
  tracker, and posts the triage table as a comment, as `apply-plan.py` does for plan
  triage today. It reads the tracker body fresh just before editing it, because a merge in
  the other lane may have appended items during the run. Items are addressed by number, and
  the tracker is append-only, so numbers stay stable.

#### Milestone planning

The planner stops triaging trackers. It's given the open follow-up issues so it doesn't plan
the same work twice, and it may say in its plan that a milestone chunk covers one (the
follow-up issue is then closed as covered when the plan is applied).

#### Orchestrator shape

`orchestrate.sh` runs once per lane per pass, with `LANE=milestone|followup`. Steps that
belong to one lane filter to it. Shared steps (cooldown, broken staging, applying plans,
release email) run in the milestone lane's pass only. `orchestrate-loop.sh` runs both lanes'
passes and combines their exit codes: any 10 → look again now, otherwise any 11 → poll,
otherwise done. Hand-back, cron and event wake-ups are unchanged: one orchestrator run
reconciles both lanes.

#### Transition

M1's tracker (#62) was triaged by the M2 plan the old way and is closed. M2's tracker, #88
("Follow-ups: M2 Enable Banking + ledger"), becomes the rolling tracker: it's renamed to
"Follow-ups" and its milestone is cleared.

#### Docs

- `CLAUDE.md` "How work flows": add the follow-up lane, and change "One thing at a time" to
  one thing at a time **per lane**, with deploys and merges shared.
- The daily summary reports the follow-up lane: tracker size, issues triaged, built and
  dropped.

## Left to the builder

- How exactly lane filtering is threaded through `orchestrate.sh` (env var, helper
  functions), and how the loop combines the two passes.
- The triage prompt's wording, model and turn budget (opus; something like the review's).
- Exact label colours, comment wording and the digest's follow-up section.
- Tests: the orchestrator has no test harness today; a dry-run against live state and
  careful review are the bar, as for earlier pipeline changes.
