"""The ordered stage lists the `sync` and `daily` commands run (spec S4.1 order)."""

from ledger.pipeline import Stage
from ledger.stages import (
    BalancesStage,
    FlowKindStage,
    FxRatesTask,
    FxStage,
    IngestStage,
    NormaliseStage,
    TransfersStage,
)

SYNC_STAGES: list[Stage] = [
    IngestStage(),
    NormaliseStage(),
    BalancesStage(),
    FxStage(),
    TransfersStage(),
    FlowKindStage(),
]
DAILY_TASKS: list[Stage] = [FxRatesTask()]
