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
