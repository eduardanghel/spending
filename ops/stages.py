"""The ordered stage lists the `sync` and `daily` commands run (spec S4.1 order)."""

from insights.stages import ValuationRemindersTask, ValuationsStage
from ledger.pipeline import Stage
from ledger.stages import (
    BalancesStage,
    CategoriseStage,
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
    ValuationsStage(),
    FxStage(),
    TransfersStage(),
    FlowKindStage(),
    CategoriseStage(),
]
DAILY_TASKS: list[Stage] = [FxRatesTask(), ValuationRemindersTask()]
