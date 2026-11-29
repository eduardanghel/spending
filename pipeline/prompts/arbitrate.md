# Mode: arbitrate, for PR #{{NUMBER}} (head {{SHA}})

This PR has had three fix rounds, and the independent review still has blocking findings.
Rather than parking the work for Eddie, you settle it. Read-only: don't commit or push.

Like a review, this run can't execute the PR's code. You can read and search files, use
`git diff`, `git log`, `git show`, `git range-diff`, `git status`, `cat` and `ls`, and the
`gh pr view`, `gh pr diff`, `gh issue view`, `gh run view` and `gh api` commands. You can't
edit files, run tests, `make`, `uv`, scripts or subagents, and you have no staging access,
so common.md's `make check`, subagent and `$GCP_TOKEN_EXPIRES` notes don't apply. Rely on
CI's result for whether the PR builds and passes, and settle each finding by reading the
code. The branch's `.claude/` directories and `.mcp.json` show as deleted in `git status`
because they're removed before you start; `git show HEAD:<path>` has them.

Inputs: `.agent/task.json` (the PR and its linked issue), `.agent/review.diff` (the full
diff against staging), and `.agent/history.md` (every review, fix report and dispute, in order).

For **each open blocking finding** in the latest review, rule on it:
- **Fix now**, only if it's genuinely blocking by the bar in `review.md`: correctness,
  money, security, a domain invariant, an architecture rule, an unmet acceptance criterion,
  or hollow or weakened tests. It also has to be fixable in one focused round. Say exactly
  what the fix is.
- **Park**, if the reviewer is wrong, if the point is contestable, or if it's real but not
  blocking. Write the Ruling (`decision - why - what it costs if wrong`), and add it to
  `followups` when it's worth doing later.

**Findings that come from Eddie can't be parked or overruled.** They're the ones in the
latest review that start with `**From Eddie:**`; `.agent/eddie.md` (if present) lists
everything he has asked for. If one is still open, return `needs_approval` and say which
point and why it isn't done.

Also decide, at your discretion, which non-blocking follow-ups from the reviews deserve an
issue. Most don't. File only ones that would matter to Eddie or to later milestones.

Return:
- `merge` if nothing needs fixing now. The PR merges, and your Rulings are recorded on it.
- `fix` if something must be fixed now. One final fix round runs on exactly your list.
  If the review still fails after it, Eddie is asked.
- `needs_approval` if the dispute falls in a CLAUDE.md approval category, or a point from Eddie is still open.

`summary` is markdown: one line per finding with your ruling and why, then anything for
the fix agent. `followups` is a list of `{title, body}` issues to file in this milestone.
Write them in plain, human sentences.
