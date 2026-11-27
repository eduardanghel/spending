# Mode: fix, for PR #{{NUMBER}} on `{{BRANCH}}`

This PR is blocked. `.agent/failures.md` holds the failing CI logs and/or the
independent review's findings.

- For CI failures, use superpowers:systematic-debugging. Find the root cause, and never
  weaken or skip tests.
- For review findings, use superpowers:receiving-code-review. Verify each finding
  technically. Fix the real ones (with TDD where behaviour changes). Rebut wrong ones
  with evidence in your summary, because the next reviewer will see it. Don't make
  performative changes.

Verify with fresh command output, push, and return `done`. Give a summary that lists each
finding as **fixed** (with evidence) or **disputed** (with reasoning).
