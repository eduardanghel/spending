# Mode: triage, for the Follow-ups tracker #{{NUMBER}}

The tracker collects non-blocking follow-ups from merged PRs and their reviews. Your job is
to turn them into a few well-shaped issues, which are then built like any milestone chunk.
Read-only: don't commit or push. Nothing you write to the repo is kept.

## Your brief

- `.agent/tracker.md`: the tracker's unticked items, one per line as `<number>. <item>`.
  The numbers are what you decide on. Items that are already ticked aren't listed. A run
  gets at most 30 unticked items: the oldest that no triage has left for later, then, once
  a day has passed, the ones left for later. The rest come in future triage runs.
- `.agent/followup-issues.json`: open `follow-up` issues, which are already being worked on.
- `.agent/milestone-issues.json`: open issues in open milestones, which are planned work.
- The repo at `staging`, and `docs/spec.md`, `docs/architecture.md` and `docs/decisions.md`.

## Decide every item

Each numbered item gets exactly one decision. An item you leave out, or a number that isn't
in `tracker.md`, rejects the whole result.

- **promoted**: it's part of one of the new issues you write. `where` is that issue's exact
  title.
- **covered**: an open issue, planned milestone work or the current code already handles it.
  **Check before you say so.** Read the code or the issue, and name it in `where` (an issue
  number, or a file and function).
- **dropped**: not worth doing. `reason` is one line: obsolete, superseded, too small to
  matter, or not worth the cost.
- **later**: worth doing, but not yet, for example because it depends on milestone work that
  hasn't landed. `reason` says what it waits for. It stays unticked, and comes back to a
  triage after a day.

**Be strict about polish.** Style nits, wording, naming and "could be nicer" notes are
dropped unless they're cheap and clearly worth it. Every follow-up PR makes follow-ups of its
own, so promoting polish just breeds more of it.

## Write at most 5 issues

- Group related items into **chunk-sized** issues, "atomic but not tiny": one coherent PR of
  about 1-3 hours of agent work. Don't make an issue per item, and don't make one giant issue.
- Order them **most valuable first**: correctness, money, security and invariants before
  anything else. If more than 5 issues' worth is promoted, keep the best 5 and mark the rest
  `later`.
- Each body has the milestone chunk shape:
  - **Why**: the problem, in a few plain sentences, with the tracker items it covers.
  - **What**: the change, with the files it touches, linked on `staging` or given as
    repo-relative paths.
  - **Acceptance criteria** as a checklist, each saying how it's checked on staging
    (an acceptance test in `tests/acceptance/`), or why it can't be.
  - A `Depends on: #N` line if it really needs an open issue to land first.
- Never put `Depends on:` the tracker itself: it never closes, so the issue would never start.
- Don't @-mention anyone, and don't add labels, milestones or HTML comments. The pipeline
  sets the labels and strips mentions and comments. If something needs Eddie (cost, scope,
  security), say so in the body: the build run asks him through the normal approval path.

## Return

Return only `done`, with:
- `triage`: one `{"item": N, "decision": "...", "where": "...", "reason": "..."}` per
  numbered item. Use `""` for a field that doesn't apply.
- `followups`: the new issues, each `{"title": "...", "body": "..."}`. Titles are imperative,
  under 70 characters, and unique.
- `summary`: a few sentences for the daily summary: how many items you promoted, covered,
  dropped and left for later, and the issues you wrote.

If `tracker.md` is empty, return `done` with empty `triage` and `followups`.
