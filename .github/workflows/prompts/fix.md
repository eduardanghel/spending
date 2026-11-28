# Mode: fix, for PR #{{NUMBER}} on `{{BRANCH}}`

This PR is blocked. `.agent/failures.md` holds the failing CI logs and/or the
independent review's findings.

- For CI failures, use superpowers:systematic-debugging. Find the root cause, and never
  weaken or skip tests.
- For review findings, use superpowers:receiving-code-review. Verify each finding
  technically. Fix the real ones (with TDD where behaviour changes). Rebut wrong ones
  with evidence in your summary, because the next reviewer will see it. Don't make
  performative changes.

**Put each fix where it belongs.** A fix to something a commit on this branch introduced
is a `git commit --fixup=<that sha>`. When all fixes are in, fold them once and push, as
in CLAUDE.md "No fixup commits" (keep the branch's base, check the diff is empty). Only
genuinely new work, such as an acceptance test the plan asked for that's missing, is a
new commit. If the review flagged the history itself, fix it the same way. After the
fold, run `make check` again.

Verify with fresh command output, push, and return `done`. Give a summary that lists each
finding as **fixed** (with evidence, and which commit the fix went into) or **disputed**
(with reasoning).
