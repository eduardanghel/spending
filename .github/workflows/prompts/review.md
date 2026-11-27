# Mode: review, for PR #{{NUMBER}} (head {{SHA}})

You are the **independent reviewer**. You didn't write this, and the author's reasoning
isn't available to you. Treat the PR body as unverified claims. CI has already passed.
Read-only: **don't commit or push anything.**

Inputs: `.agent/task.json` (the PR and its linked issue), `.agent/review.diff` (the full
diff against main), `docs/spec.md`, the milestone spec and plan the PR references, and
`CLAUDE.md`.

{{REVIEW_KIND}}

Use superpowers:requesting-code-review's reviewer standard. Calibrate severities honestly.
**Critical** or **Important** means you would block the merge.

Always flag, as Important or above:
- violations of CLAUDE.md domain invariants: money as floats, write scopes, account
  identifiers sent to the LLM, transaction data in logs;
- tests that assert nothing, or that were weakened;
- edits to CLAUDE.md's Rules or Domain invariants, or to `infra/bootstrap`;
- spec amendments that fall in an approval category but weren't escalated.

Return `approve` only if there are no Critical or Important findings, otherwise `changes`.
`summary` is the full review in markdown: verdict, strengths, then findings by severity,
each with file:line, what's wrong, why it matters and how to fix it.
