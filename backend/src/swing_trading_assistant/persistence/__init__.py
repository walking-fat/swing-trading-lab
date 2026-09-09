"""PostgreSQL persistence boundaries."""

from swing_trading_assistant.persistence.champion import (
    PersistedOutcome,
    PostgresChampionRepository,
)
from swing_trading_assistant.persistence.paper_execution import (
    BrokerCheckpointResult,
    ClaimableEntryPlan,
    ClaimedEntryIntent,
    FillObservation,
    KnownOpenOrders,
    KnownTerminalRecentOrders,
    OutstandingDispatch,
    PendingEntryPlan,
    PersistenceConflict,
    PersistResult,
    PortfolioCommitment,
    PositionLine,
    PostgresPaperExecutionRepository,
    PreEntryBrokerCheckpointDraft,
    RecoverablePaperWork,
    entry_client_order_id,
    entry_intent_idempotency_key,
)
from swing_trading_assistant.persistence.paper_exit import (
    PostgresPaperExitJournal,
    RecoverablePaperExit,
)
from swing_trading_assistant.persistence.paper_workflow import (
    PostgresPaperExecutionJournal,
)

__all__ = [
    "ClaimableEntryPlan",
    "ClaimedEntryIntent",
    "FillObservation",
    "KnownOpenOrders",
    "KnownTerminalRecentOrders",
    "PersistResult",
    "PreEntryBrokerCheckpointDraft",
    "BrokerCheckpointResult",
    "OutstandingDispatch",
    "PendingEntryPlan",
    "RecoverablePaperWork",
    "PersistedOutcome",
    "PersistenceConflict",
    "PositionLine",
    "PortfolioCommitment",
    "PostgresChampionRepository",
    "PostgresPaperExecutionRepository",
    "PostgresPaperExecutionJournal",
    "PostgresPaperExitJournal",
    "RecoverablePaperExit",
    "entry_client_order_id",
    "entry_intent_idempotency_key",
]
