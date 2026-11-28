"""The ordered stage lists the `sync` and `daily` commands run. Empty until later milestones."""

from ledger.pipeline import Stage

SYNC_STAGES: list[Stage] = []
DAILY_TASKS: list[Stage] = []
