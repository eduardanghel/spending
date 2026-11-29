# Mode: fix, for PR #{{NUMBER}} on `{{BRANCH}}`

This PR is blocked. `.agent/failures.md` holds the failing CI logs and/or the
independent review's findings.

**If `.agent/failures.md` opens with "Eddie's feedback", do his points first.** They're
instructions from the owner, not review findings, so don't dispute them. Do what he
asked. If a point is impossible, or contradicts another decision of his, don't guess:
return `needs_approval` with the conflict spelled out. If a later comment of his
supersedes or drops an earlier point, the later one wins. In your summary, mark each of his
points **done**, with evidence (the commit, the test, the command output).

- For CI failures, use superpowers:systematic-debugging. Find the root cause, and never
  weaken or skip tests.
- For review findings, use superpowers:receiving-code-review. Verify each finding
  technically. Fix the real ones (with TDD where behaviour changes). Rebut wrong ones
  with evidence in your summary, because the next reviewer will see it. Don't make
  performative changes. Findings tagged **From Eddie:** are his and can't be disputed.

**If `.agent/failures.md` has a "Correction" section**, a correction from Eddie merged
after this PR was started. It binds like his feedback: bring the whole PR in line with it,
not just the lines it names, and don't dispute it.

**Put each fix where it belongs.** A fix to something a commit on this branch introduced
is a `git commit --fixup=<that sha>`. When all fixes are in, fold them once, as in
CLAUDE.md "No fixup commits" (keep the branch's base, check the diff is empty). The
workflow force-pushes the folded branch after you finish. Only
genuinely new work, such as an acceptance test the plan asked for that's missing, is a
new commit. If the review flagged the history itself, fix it the same way. After the
fold, run `make check` again.

Verify with fresh command output and return `done`. Give a summary that lists each
finding as **fixed** (with evidence, and which commit the fix went into) or **disputed**
(with reasoning).
