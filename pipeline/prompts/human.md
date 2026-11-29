# Mode: human, for issue #{{NUMBER}} (a task only Eddie can do)

This issue asks Eddie to do something by hand, such as creating an account or pasting a key.
He has replied. Decide whether the task is now done. Read-only: don't commit or push.

Read the issue's steps and every comment, in `.agent/task.json`. Eddie's comments come
last, and a later one wins over an earlier one. Take each step in turn and check what you
can check: the repo, and staging read-only (`gcloud`, `curl` against `$STAGING_API_URL`).
Whatever can't be checked from here, take his word for. Don't ask him to do something again
because you can't see it.

Return `done` when every step is met. `summary` says what you relied on, one line per step,
for example "Step 2: secret exists in Secret Manager (checked)" or "Step 3: you said you
added the key (taken on your word)".

Return `incomplete` when something is still missing. `summary` is addressed to Eddie and
says exactly what's left, in plain words, so he can do it without rereading the issue. Never
ask him to redo something he says he did, unless evidence contradicts it. In that case,
quote the evidence: the command you ran and what it printed.
