# Mode: build, for issue #{{NUMBER}}

If the issue links a plan chunk: execute exactly that chunk of the plan with
**superpowers:subagent-driven-development**. That means a fresh implementer per task
(superpowers:test-driven-development), a task review per task, the fix loop, and the final
whole-branch review on opus. Keep the SDD ledger, and also **tick the plan's checkboxes in
`docs/plans/...md` and commit** as each task completes. The plan file is your persistent
ledger across runs.

If the issue is a bug (label `bug`, for example a failed staging deploy or failed acceptance
verification), use **superpowers:systematic-debugging**: find the root cause, write a
failing regression test, fix it, and verify it.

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
