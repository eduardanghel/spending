# Steering the pipeline

## Why

Eddie can see the agents drift (doing things too literally, or heading the wrong way)
but has no way to correct them. The pipeline only reads him when it has asked him
something (`needs-human`). An issue he opens himself sits there unlabelled, and nothing
picks it up. Comments he leaves on a PR are ignored. Plans, specs and issues already in
flight can't take a correction.

The trigger was #91: the M2 spec and plan (#86) hardcode the current bank providers
(BankSync and its 12 institutions), when the providers can change at any time. While
that sat unread, build #16 kept building M2 chunk 1 from that plan.

## Goals

- **Change a PR:** a comment from Eddie on an agent PR is acted on before the PR can
  merge.
- **Redirect the work:** an issue Eddie opens and marks `priority` is picked up ahead of
  everything else. Work in flight is held until the correction lands, then brought in
  line with it.
- A correction reaches everything it touches: code, spec, architecture, the milestone
  plan, and issues not yet built.

## Non-goals

- Live interaction with a running agent. Corrections take effect at the next step
  boundary. Nothing is cancelled mid-run.
- Replacing `@claude` mentions. They stay for quick questions and one-off edits.

## Anti-goals

- **A comment from Eddie quietly dropped**, whether disputed by a fix agent, parked by
  the arbiter, or lost because it arrived mid-run.
- **Work built further in a direction Eddie has corrected,** once his correction is in.
- **Held PRs left stranded** after the correction merges.

## Approaches considered

**Work in flight when a priority issue lands** (Eddie chose b):
- **(a) Finish, then correct.** In-flight PRs merge as they are, and the correction fixes
  them afterwards. Simplest, but every in-flight PR merges in the wrong direction and is
  reworked later.
- **(b) Hold, then pick up the correction.** Nothing is cancelled mid-run, but each open
  PR is held when its run ends. The correction is built and merged first, then each held
  PR gets a fix round against the new direction and a fresh review. Less work in the
  wrong direction, at the cost of reworking held PRs.

**Changing a PR:**
- **Owner comments become findings that block the merge (chosen).** They go through the
  same fix and review loop as everything else, so the result is reviewed and nothing
  collides with an agent run.
- **`@claude` mentions edit the branch directly.** This exists today, but it runs outside
  the pipeline: no re-review, and it can race an agent run. It stays, but an `@claude`
  mention on an agent PR now also resets that PR's review.

## Design

### 1. Eddie's comments on agent PRs

- **What counts:** any comment by the repo owner on an open `agent-pr` PR. That is a PR
  comment, a review (approve, comment or request changes, with a body) or a line comment.
  A reply on a `needs-human` PR counts too: the existing "owner reply" step already clears
  `needs-human`, and the reply also becomes feedback. A comment containing `@claude` still
  starts the `@claude` workflow, and it also counts.
- **What happens:**
  - The orchestrator adds the label `eddie` to the PR and sets the head commit's
    `agent-review` status to `failure`, described as "Eddie left feedback". The PR is now
    blocked like any PR the review rejected.
  - The orchestrator runs on `pull_request_review` and `pull_request_review_comment`
    events as well as `issue_comment`, so all three kinds wake it.
- **The fix round:**
  - `failures.md` gets a first section, **Eddie's feedback**: every owner comment on the
    PR since the last fix round that addressed his feedback, quoted, with links. It comes
    before CI failures and review findings.
  - `fix.md` says Eddie's points are not up for dispute. Do what he asked. If a point is
    genuinely impossible or contradicts something else he decided, return
    `needs_approval` with the conflict, instead of guessing.
  - The fix summary lists each of his comments as **done** with its evidence.
  - This fix round doesn't count toward the 3-round cap before the arbiter, because the
    PR didn't fail anything.
- **The re-review:** the reviewer gets Eddie's comments and the fix summary. It checks
  each comment was dealt with, and an unaddressed one is a blocking finding. **Owner
  findings can't be parked by the arbiter.** Only Eddie can drop one, by saying so in a
  reply.
- **When it clears:** a re-review that approves removes the `eddie` label.
- **Comments while a run is in flight** are read by the next fix round, because it
  collects everything since the last round that addressed them. Nothing is lost by
  timing.
- **Comments on finished work** (a merged PR, an issue in verification, a closed issue):
  - one containing the word `priority` becomes a new issue with `ready` and `priority`,
    titled from the comment and linking back to where Eddie wrote it;
  - any other comment on an issue in verification goes into the verifier's brief, as
    something to check;
  - anything else stays a comment, because most comments on finished work are
    conversation. _(Eddie's choice.)_
- **A comment on an issue whose PR is open** goes to the PR the same way. A comment on an
  issue that's queued or being built goes into the next run's brief, which already
  includes issue comments.

### 2. Issues Eddie opens, and `priority`

- **Opening is enough.** An issue opened by the owner with no labels gets `ready` and
  `eddie`. He no longer has to label it to get it worked on, and he can add `hold` to
  keep it as a note. These issues have no milestone, so they never hold up a release.
  In step 7 they come after bugs and before milestone chunks, because Eddie wrote them.
  `build.md` gets a branch for them: there's no plan chunk, so the issue itself is the
  brief. If it has no acceptance criteria, the agent writes the ones it builds to in the
  PR, and the verifier checks those. _(Builder-check call.)_
- **`priority`** (a label Eddie adds, at open time or later) puts the issue first in step
  7, ahead of every other issue, in the lane it belongs to. That's the milestone lane
  until the follow-up lane exists, and afterwards the lane its labels say.
- **Holding work in flight:**
  - While a `priority` issue is open and not yet merged, any agent PR that isn't the
    priority issue's own PR is held. The orchestrator labels it `held` and comments
    "Held for #N".
  - A held PR takes no steps (no review, fix or merge), and it doesn't block its lane
    from starting the priority issue.
  - Runs in flight finish normally. A build that ends opens its PR, which is then held.
  - `held` is the orchestrator's label, distinct from Eddie's own `hold`.
- **What a correction does:** the priority issue runs in build mode with an extra brief
  section, **This is a correction from Eddie**. It says:
  - fix the cause everywhere it shows up: code, `docs/spec.md` (with an Amendment),
    `docs/architecture.md` (with a decision record), and the milestone spec and plan;
  - rewrite the bodies of issues not yet built that carry the old direction, by
    committing `docs/plans/corrections/<issue>.issues.json` in the same shape the plan's
    issue set uses (`existing` plus a new `body`, and `retire` where an issue no longer
    makes sense);
  - don't build other chunks' work.
- **When it merges:**
  - The orchestrator applies the corrections file with the existing `apply-plan.py`.
  - It removes `held` from every held PR, and posts on each one "#N (Eddie's correction)
    has merged. Bring this PR in line with it." It sets each held PR's `agent-review`
    status to `failure`, so the next step is a fix round.
  - The fix round's `failures.md` gets a **Correction** section: the priority issue, its
    merged PR, and that PR's summary. As with Eddie's comments, it doesn't count toward
    the fix cap. The re-review checks the PR now matches the correction.
- **Where priority sits:** a broken staging deploy still comes first. While a
  `deploy-failure` issue is open, its fix goes ahead of a priority issue, and a
  `deploy-failure` PR is never held. Otherwise priority goes past the "an agent PR is
  waiting on Eddie" gate in step 7, because a correction is how Eddie unblocks things.
  _(Builder-check call.)_
- **Partial builds are in flight too.** A build that pushed progress without opening a PR
  (`incomplete`) is held the same way: its issue doesn't start again until the correction
  lands, and its next brief carries the Correction section. _(Builder-check call.)_
- **How the hold ends:**
  - The priority PR merges: release the held PRs with a Correction fix round, as above.
  - The priority issue is closed, loses `priority`, ends `no_change`, or its PR is closed
    unmerged: release the held PRs with no Correction round, since nothing changed.
  - It goes to `needs-human`: the hold stays, because Eddie is already involved.
  - It merges, then fails verification: it's re-queued as a bug and still goes first,
    but held PRs aren't held again, because they're already in line with it.
  _(Builder-check call.)_
- **A held PR whose issue the correction retires** is closed with a comment linking the
  correction. Its branch is kept, so nothing is lost. _(Builder-check call.)_
- **More than one priority issue:** they run one at a time, oldest first, and held PRs
  stay held until none are open.
- **Verification:** a priority issue is verified on staging like any other issue. Its
  acceptance criteria come from Eddie's issue; where he didn't write criteria, the build
  agent states the ones it worked to in its PR, and the verifier checks those.

### 3. Docs

- `CLAUDE.md` "When to ask Eddie" gains: "Eddie can steer at any time: his comments on a
  PR must be done before it merges, and an issue he marks `priority` goes first, with
  other open PRs held until it lands."
- The daily summary lists open `priority` issues, `held` PRs and PRs labelled `eddie`.

### 4. Shipping

Ships after the `staging` branch switch-over and before the follow-up lane. The pipeline
stays paused until then. At the switch-on, #91 gets `ready` and `priority`. Build #16's
PR, if it has opened, is held and later brought in line.

## Left to the builder

- How owner comments are collected and quoted (`gh api` with paginated comments, reviews
  and review comments; "since the last fix round that addressed them" can key off the
  fix-round comment's timestamp).
- Keep the "needs a fix for Eddie" state in labels, not in commit statuses alone: a rebase
  or push drops statuses, and the orchestrator's queued run can swallow events.
- The issue behind a held PR is skipped in step 7, even though it still has `ready`.
- Where the orchestrator changes sit in its steps, and exit codes, following the
  existing patterns.
- Exact comment wording and label colours.
