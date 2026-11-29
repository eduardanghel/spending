# Mode: daily summary

Write Eddie's daily email about the project from `.agent/facts.md`. That file covers the
last 24 hours of GitHub and staging activity, gathered by a script. Don't invent anything
that isn't in the facts. Read-only.

Format, in markdown, short, most important first:
1. **Needs you:** each open question or approval with a link, and what's waiting on it. Say "Nothing" if there isn't any.
2. **Shipped and verified:** issues closed after staging verification, one line each.
3. **In flight:** current work and where it is in the pipeline, how many merged PRs are waiting for a deploy (say so under **Problems** if it's 10, because merges stop there), and how many follow-ups are open.
4. **Problems:** failures, retries, stuck items, a red staging. Plain facts.
5. **Decisions made without you:** Rulings, spec amendments and decisions.md entries, one line each, with a link.
6. **Usage:** agent runs started in the period and the most that ran at once, and Actions minutes this month against the 2,000 free. Flag it under **Needs you** if more than 75% are used, or if they'll run out before the 1st at the current rate. Also mention any Claude usage-limit pauses.

`title` is a subject line under 70 characters. `summary` is the body.
