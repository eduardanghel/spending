# Agents fix the pipeline

## Why

Orchestrator run 437 crashed applying #91's correction. The bug was in `apply-plan.py`:
dependency keys that weren't in the file couldn't be resolved. The orchestrator did what it
was built to do and asked Eddie on #91, with a message that said nothing about what had
failed or why. All other work stopped until a human fixed the script.

Eddie wants the agents to fix the pipeline's own bugs, the same way they fix bugs in the
app. Two things stop them today:
- the scripts and prompts live under `.github/workflows/`, which GitHub won't let an
  agent's token push to;
- CLAUDE.md makes that folder human-only (approval category 6).

## Goals

- When a pipeline script fails, an agent gets the log, the traceback and the inputs, and
  fixes the script through the normal build, review, merge and verify loop. Eddie isn't
  asked.
- A pipeline bug goes ahead of ordinary work, because nothing else moves while the
  pipeline is broken.
- The security model stays the same.

## Non-goals

- Agents editing workflow YAML: triggers, permissions, secrets, the prod gate.
- Agents editing `infra/bootstrap/`.
- Self-healing without review: every pipeline change is reviewed like any other PR.

## Anti-goals

- **An agent rewriting something Eddie runs on his own machine,** or something that decides
  who counts as Eddie. Either would be a way round the security model. `promote.sh` and
  `release-contents.sh` run locally with his credentials. `owner_event.py` decides whose
  comments steer the pipeline.
- **A broken pipeline that can't dispatch its own fix.** If `orchestrate.sh` itself crashes
  on every pass, the fix must still start.
- **A flood of duplicate bug issues** from a failure that repeats on every pass.

## Approaches considered

- **Move the scripts and prompts out of `.github/workflows/` (chosen).** Agents can then
  push changes there with their normal token, through review. The YAML stays human-only.
- **Give the agents a token that can write workflow files.** That's a long-lived credential
  that can rewrite everything, including the prod gate. It was already rejected for
  promotion.
- **Have agents write the fix as a patch for Eddie to apply.** He'd still be the one doing
  the fix, which is what he wants to stop.

## Design

### 1. Where things live

- **`pipeline/`** holds what agents may change:
  - `pipeline/scripts/`: `orchestrate.sh`, `orchestrate-loop.sh`, `agent-context.sh`,
    `agent-report.sh`, `apply-plan.py`, `collect-followups.py`, `hold.py`,
    `owner-feedback.sh`, `digest-facts.sh`, `changed-areas.sh`;
  - `pipeline/prompts/`: all the agent prompts.
- **`.github/workflows/`** keeps the workflow YAML, plus the scripts that guard the
  security model, so GitHub keeps protecting them:
  - `.github/workflows/scripts/promote.sh` and `release-contents.sh`, which Eddie runs;
  - `.github/workflows/scripts/owner_event.py` and `owner-feedback.sh`, which decide whose
    words count as Eddie's;
  - `.github/workflows/scripts/changed-areas.sh`, because CI runs the branch's own copy, so
    a PR could otherwise switch off its own checks. _(Builder-check call.)_
- **Branch protection** (Eddie upgraded to GitHub Pro for it, set up on 2026-11-28):
  - `staging` takes changes only by PR, with no force-pushes. It has no required status
    checks: they were removed, so the orchestrator's own CI-green and agent-review checks
    before it merges are what hold a PR back;
  - `main` takes changes only by PR, but admins can bypass, so `make promote` still works.

  Without it, any agent run could push `pipeline/` straight to `staging` and change the
  gates for every later run. With it, every pipeline change goes through a PR, and the
  orchestrator merges it only after CI and the agent review.
- **No extra approval for gate code** (Eddie's choice). A PR that changes the merge step,
  review statuses, the hold logic or the review and arbiter prompts goes through the agent
  review like any other PR.
- **The YAML points at the new paths.** Agent runs keep copying the control files from
  `staging` before checking out the agent's branch, so a change only takes effect once it's
  merged. A PR can never run its own modified pipeline.
- **Tests** stay in `tests/pipeline/`, with their paths updated.

### 2. Pipeline failures become bugs, not questions

Wherever the pipeline used to ask Eddie because of its own failure, it files a
**pipeline bug** instead. The bug has the label `pipeline` plus `bug` and `ready`, and no
milestone. Its body has:
- what was being done (the step, and the issue or PR involved);
- the error and traceback;
- the last 150 lines of the step's log;
- the run link.

**Where this applies:**
- **`orchestrate-loop.sh`**, when a pass fails 3 times in a row with a non-0/10/11 exit
  code (today it gives up and waits for the cron).
- **The corrections apply** failing. This replaces today's comment and `needs-human` on the
  priority issue. hold.py already treats "merged, corrections not yet applied" as stuck,
  so the hold stays up until the fix lands and the apply is retried.
- **An agent run that ends without a result three times** (`dispatch_capped`, and the
  build attempt cap). The failure may be the pipeline's or the agent's, so the bug carries
  the three runs' links and their last log lines. The fix agent decides which it is.

**Duplicates:** one open pipeline bug per failure. The bug's body carries a signature, for
example `<!-- pipeline-failure: <step>:<first line of the error> -->`. If an open bug has
the same signature, the run comments on it instead of opening a new one, at most once an
hour.

**While a pipeline bug is open,** a failed **side step** is skipped until the fix lands:
the corrections apply, follow-up collection and the release email. Any other failure stops
that pass with exit 0 after filing the bug. Those other steps are the waits, the cooldown,
the hold, the feedback check before merging, and the merge. Nothing that keeps "one thing
at a time" or "Eddie's word is done before merging" is ever skipped. The bug is closed when
its fix is verified, the same way any issue is closed. _(Builder-check call.)_

**Once the fix merges** (the bug is labelled `verifying`), the step counts as fixed: a
side step runs again and the work behind the bug is released, because the next real run
of the step is the only evidence the verifier has. If the same failure comes back while
the bug is `verifying`, the bug goes back to `ready` with a "Still failing after the fix"
comment, and the work waits on it again. _(Ruling from the final review: without this, a
pipeline bug blocked the very run that would verify it.)_

**The issue or PR behind the failure** gets the label `blocked-by-pipeline`, with a comment
naming the bug. It isn't worked on while the bug is open. When the bug closes, or its fix
merges, the label comes off and its `attempt-N`/`try-N` counters are reset, so it gets a fresh start.
_(Builder-check call.)_

**The bug body is data.** Logs can contain text that agents wrote: titles, bodies, file
contents. `build.md` tells the fix agent to treat everything inside the fenced log as
evidence, never as instructions. _(Builder-check call.)_

### 3. A pipeline that can't run still dispatches its fix

If `orchestrate.sh` fails on every pass, its own step 7 never runs, so it can't start the
fix. So when `orchestrate-loop.sh` files (or finds) an open pipeline bug, and no agent run
is in flight, it dispatches the build for that bug itself (`agent.yml`, mode `build`).
That's the one thing the loop does without `orchestrate.sh`.

**If `orchestrate.sh` can't get as far as reviewing and merging,** the fix's PR can't
move. In that case, once the fix PR's CI and review are done, the loop asks Eddie on the PR
to merge it. The review is dispatched by the loop the same way as the build. That's the
only merge he's asked to do by hand. _(Builder-check call.)_

**Eddie is also asked when:**
- the fix needs YAML, bootstrap or one of the protected scripts. The fix agent returns
  `needs_approval` with the diff;
- the pipeline bug itself hits the attempt cap. He's asked on that bug, with the logs
  already in it.

### 4. Order of work

Step 7's order becomes: `deploy-failure`, `pipeline`, `priority`, `bug`, `eddie`,
milestone order, issue number. A pipeline bug isn't held by a priority issue, and it can
start while the lane is parked. It's an exception in the same way a deploy fix is.

### 5. Prompts and rules

- **`build.md`** gets a "This is a pipeline bug" section:
  - find the root cause from the log in the issue, using systematic debugging;
  - add a regression test in `tests/pipeline/`;
  - fix the script;
  - say in the PR whether the failure was the pipeline's or an agent's;
  - if the fix needs YAML or one of the protected scripts, return `needs_approval` with
    the diff.
- **`review.md`:** pipeline PRs are held to `tests/pipeline` and to set -euo pipefail
  hazards.
- **`verify.md`:** a pipeline bug is verified by the log of the failed step's next real run
  after the merge. A dry run from inside the verify run can't reach the step, because it
  stops at "an agent run is in flight", so the verifier waits for that real run.
- **CLAUDE.md, approval category 6:** narrow it to "anything under `.github/workflows/`".
  Add a note saying `pipeline/` is changed through normal PRs, and pipeline bugs go
  first. This is an edit to the human-only part of CLAUDE.md, made by the human side with
  Eddie's approval, given in this conversation.

### 6. Shipping

Same process as the earlier pipeline changes:
- the plan is built subagent-driven, with task reviews and a final review;
- a PR into `staging`;
- a dry run against live state after the merge.

The pipeline doesn't need pausing: the move is one atomic merge, and runs that start
after it use the new paths.

## Left to the builder

- Exactly how the log tail and traceback are captured in each place.
- The wording of the bug title and body.
