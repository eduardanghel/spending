# Mode: rebase, for PR #{{NUMBER}} on `{{BRANCH}}`

Staging has moved on since this branch was cut, and the PR now conflicts with it. Your
only job is to rebase the branch onto `origin/staging` and keep every commit's intent.
Don't fix review findings or add anything new. If a conflict can only be resolved by
changing what a commit does, say so in your summary.

1. `git update-ref refs/pre-rebase HEAD` (a local ref, so it survives between shell calls),
   then `git rebase origin/staging`. Fold any leftover
   `fixup!` commits at the same time with `--autosquash`.
2. Resolve each conflict so that both sides' intent survives. Read the staging commits you're
   conflicting with (`git log -p refs/pre-rebase..origin/staging -- <file>`), don't just pick a side.
   Keep each commit's message unless the resolution changes what the commit does.
3. Check nothing of the branch's own work was lost: `git range-diff origin/staging refs/pre-rebase HEAD`
   should show only conflict resolutions.
4. Run `make check`. The workflow force-pushes the rebased branch after you finish, so
   leave `{{BRANCH}}` pointing at it, not mid-rebase. If the rebase is clean but `make check`
   fails because staging changed underneath the branch, finish anyway and list the failures
   in your summary. CI fails, and a fix run picks them up. That's the fix run's job, not yours.

Return `done` with a summary that lists each conflict, what staging changed, and how you
resolved it. If the two sides can't both be kept, return `needs_approval` with the
choice and your recommendation.
