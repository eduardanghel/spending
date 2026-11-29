"""The ordered stage lists the `sync` and `daily` commands run (spec S4.1 order)."""

from insights.stages import (
    AlertsStage,
    DigestsTask,
    PromoWarningsTask,
    SubscriptionsStage,
    ValuationRemindersTask,
    ValuationsStage,
)
from ledger.pipeline import Stage
from ledger.stages import (
    BalancesStage,
    CategoriseStage,
    FlowKindStage,
    FxRatesTask,
    FxStage,
    IngestStage,
    NormaliseStage,
    RefundsStage,
    TransfersStage,
    TripsStage,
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
    RefundsStage(),
    SubscriptionsStage(),
    TripsStage(),
    AlertsStage(),
]
DAILY_TASKS: list[Stage] = [
    FxRatesTask(),
    ValuationRemindersTask(),
    SubscriptionsStage(),
    PromoWarningsTask(),
    DigestsTask(),
]
