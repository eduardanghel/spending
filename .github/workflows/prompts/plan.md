# Mode: plan, for issue #{{NUMBER}} (milestone "{{MILESTONE}}")

You own this milestone's design. Produce three committed artefacts on `{{BRANCH}}`:

1. **A milestone spec**, `docs/specs/{{MSLUG}}.md`. Use superpowers:brainstorming, run by
   you alone. Brainstorm against `docs/spec.md`, what's already built (read the code and
   `docs/decisions.md`), and **independent research**: use WebSearch/WebFetch for provider
   API docs, how comparable tools (Actual Budget, Firefly III, Copilot Money, YNAB, Monarch
   and so on) handle the same problem, known pitfalls, and current library versions. Put
   research notes with source links in `docs/research/{{MSLUG}}.md`.
   The milestone spec is a real design document: data flows, interfaces, error handling,
   edge cases, test strategy, **acceptance criteria that can be checked on staging**, and
   open risks.
   You may **upgrade or downgrade `docs/spec.md`** when the evidence supports it. Edit it,
   and append each change to its "Amendments" section (date, what, why, source). A change
   in a CLAUDE.md approval category means return `needs_approval` instead.

2. **An implementation plan**, `docs/plans/{{MSLUG}}.md`. Use superpowers:writing-plans,
   with its header, Global Constraints, Review Focus, and tasks giving files, interfaces,
   tests and verification commands. Group the tasks into **chunks**: each chunk is one PR,
   about 1-3 hours of agent work, independently testable and reviewable. Every chunk ends
   with a task that adds or extends **acceptance tests in `tests/acceptance/`**. These run
   against staging after deploy (see CLAUDE.md, Acceptance tests). Run the skill's self-review.

3. **The issue set**, `docs/plans/{{MSLUG}}.issues.json`. Review **every open issue in this
   milestone**, including human tasks. They're listed in `.agent/milestone-issues.json`,
   and they were drafted before any code existed. Rewrite them properly:
   ```json
   {
     "milestone": "{{MILESTONE}}",
     "issues": [
       {"key": "M2-1", "title": "...", "existing": 17,
        "body": "Markdown: goal, the plan chunk (link + task numbers), acceptance criteria as a checklist, how each criterion is verified on staging",
        "depends_on": ["M2-0"], "human": false}
     ],
     "retire": [{"issue": 18, "reason": "folded into M2-1"}]
   }
   ```
   - Link files from issue bodies on the `staging` branch (`https://github.com/<owner>/<repo>/blob/staging/<path>`), or give the repo-relative path. `main` is prod and lags behind, so a `blob/main/` link points at a file that may not exist yet.
   - Each chunk is one issue. Reuse an existing issue (`existing`) where it maps, rather than creating a new one.
   - Human tasks are `"human": true`. Make their steps exact and minimal, and say what they unblock.
   - Every open issue in the milestone must be either kept (`existing`) or retired with a reason.
   - Use `depends_on` only within this milestone (keys) or on existing issue numbers.
   - **Triage the open follow-up trackers** in `.agent/followups.json`. These are
     non-blocking notes from earlier milestones' reviews and PRs. For every item, decide:
     **promoted** (it becomes, or is part of, one of your issues), **folded** (it's already
     covered by planned work), or **dropped** (with a one-line reason: obsolete, not worth
     it, superseded). Anything that matters to Eddie, such as cost or scope, goes in a
     chunk or in your summary. Add a top-level key:
     `"trackers": [{"issue": 70, "triage": [{"item": "...", "decision": "promoted", "where": "M2-3", "reason": "..."}]}]`

Commit the three artefacts, plus any spec amendments, and push. Return `done` with a PR title
like "Plan {{MSLUG}}". The summary should list the chunks, spec amendments, retired issues and all Rulings.
