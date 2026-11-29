"""The ordered stage lists the `sync` and `daily` commands run (spec S4.1 order)."""

from ledger.pipeline import Stage
from ledger.stages import (
    BalancesStage,
    FxRatesTask,
    FxStage,
    IngestStage,
    NormaliseStage,
    PlaceholderStage,
)

SYNC_STAGES: list[Stage] = [
    IngestStage(),
    NormaliseStage(),
    BalancesStage(),
    FxStage(),
    PlaceholderStage("transfers"),
    PlaceholderStage("flow_kind"),
]
DAILY_TASKS: list[Stage] = [FxRatesTask()]
