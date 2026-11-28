# Mode: build, for issue #{{NUMBER}}

If the issue links a plan chunk: execute exactly that chunk of the plan with
**superpowers:subagent-driven-development**. That means a fresh implementer per task
(superpowers:test-driven-development), a task review per task, the fix loop, and the final
whole-branch review on opus. Keep the SDD ledger, and also **tick the plan's checkboxes in
`docs/plans/...md`** as each task completes, in that task's commit. The plan file is your
persistent ledger across runs.

**History is part of the work.** When a task review or the final review finds a problem,
the fix is a `git commit --fixup=<sha of the commit that introduced it>`, never a plain
"fix" commit on top. Tell each implementer subagent this. During the run, **don't amend
or rebase**: the skill's review scripts diff from earlier SHAs and refuse rewritten
ranges. After the final review passes, fold everything once (CLAUDE.md, "No fixup
commits", step 2, including the empty-diff check). Then run `make check`, and read
`git log --stat origin/staging..HEAD` as a reviewer would before the final push. Each commit
should be one coherent step, and no commit should correct an earlier one.

If the issue is a bug (label `bug`, for example a failed staging deploy or failed acceptance
verification), use **superpowers:systematic-debugging**: find the root cause, write a
failing regression test, fix it, and verify it.

Sometimes there's nothing to fix: a verification failed only because something hadn't
happened yet, or a deploy failed for a reason outside the code that has since gone away.
Prove that with evidence from staging, don't push a branch, and return `no_change` with the
evidence as the summary. The issue goes back to verification (after a fresh staging deploy,
for a failed deploy). Never use it to skip a fix you found hard.

**An issue Eddie wrote** (label `eddie`, and no plan chunk link): the issue is the brief,
so build what it asks for. If it has no acceptance criteria, write the ones you built to in
the PR summary's **Acceptance criteria**, and add acceptance tests for them.

**If `.agent/correction.md` exists and is non-empty**, read it first. A correction from Eddie merged after
this partial build began, so bring the build in line with it before going on.

**This is a correction from Eddie** (label `priority`). It is not a normal chunk, and the
cause has to be fixed everywhere it shows up:
- the code;
- `docs/spec.md`, with an entry in its Amendments section;
- `docs/architecture.md`, with a decision record in `docs/decisions.md`;
- the milestone spec and plan under `docs/specs/` and `docs/plans/`.

Eddie's correction is his approval only for what he wrote. If following it would need
anything in a CLAUDE.md approval category beyond what he wrote, return `needs_approval`.

Open issues that haven't been built yet may carry the old direction. Rewrite their bodies
in `docs/plans/corrections/<issue>.issues.json`, where `<issue>` is this issue's number. List
only open issues that have no branch and no PR, and that are not `held`, `verifying`,
`human-task` or this issue: everything listed is re-labelled `ready` and `kind:chunk`. A
corrections file covers one milestone only. It has the same shape as the plan's issue set
(see the plan mode): a top-level `"milestone"`, and `"issues"`, whose entries each have:
- `key`: the issue's existing plan key, from its `<!-- plan-key: ... -->` marker. Don't put
  that marker in `body`; it is added for you;
- `title`: repeat the current one if it doesn't change;
- `existing`: the issue number;
- `body`: the new body;
- `depends_on`: its dependencies (keys, or issue numbers). Don't write a `Depends on:` line
  in the body.

Use `"retire": [{"issue": N, "reason": "..."}]` for an issue that no longer makes sense. If
more than one milestone is affected, write one file per milestone, named
`<issue>-<mslug>.issues.json`. The files are applied when your PR merges. Don't build other
chunks' work.

The issue's acceptance criteria are the bar. Before finishing, apply
superpowers:verification-before-completion: re-read every criterion and confirm each one
with fresh command output. Make sure the acceptance tests for this chunk exist in
`tests/acceptance/` and are sound. They run on staging after merge, and a verifier agent
checks them against the criteria.

Return `done` with a PR title and a summary that has these sections:
- **What changed**
- **Evidence**: commands and their key output
- **Acceptance criteria**: a checklist, each item with its evidence
- **Rulings**: every `Ruling:` from your ledger
- **Follow-ups**
