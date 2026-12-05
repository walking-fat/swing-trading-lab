"""W-28: owner re-activation of a frozen Paper release and its guard window."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from test_paper_research_activation import REQUEST, _seed_baseline

from scripts import reactivate_paper_release as tool
from swing_trading_assistant import notifier
from swing_trading_assistant.api import StrategyReviewAvailable
from swing_trading_assistant.notifier import (
    PostgresNotificationRepository,
    render_strategy_activation_email,
)
from swing_trading_assistant.review import PostgresStrategyReviewRepository
from swing_trading_assistant.strategy import paper_autopilot, promotion
from swing_trading_assistant.strategy.activation import PostgresPaperStrategyAuthority
from swing_trading_assistant.strategy.promotion import (
    OWNER_REACTIVATION_REASON,
    RESEARCH_PARAMETERS,
    RESEARCH_VERSION,
    PostgresPaperStrategyGovernor,
    StrategyActivationCycleResult,
)

NOW = datetime(2056, 3, 6, 16, tzinfo=UTC)
FROZEN_AT = NOW - timedelta(days=1)
VERSION = "research-conditional-hold-v1"
PARAMETER_HASH = "c" * 64
FROZEN_EVENT = uuid.UUID("00000000-0000-0000-0000-00000000f0f0")
REACTIVATE = {
    "approval_reference": "owner-2026-12-10-reactivate",
    "expected_version": VERSION,
    "expected_parameter_hash": PARAMETER_HASH,
}


@pytest.fixture(autouse=True)
def _runtime_guard_v1(monkeypatch: pytest.MonkeyPatch) -> None:
    """These W-28 tests use synthetic 2055-2056 dates and test the v1 guard.

    Pin the W-36 B switch off so they hold for any effective date; the v2 rule
    has its own tests (test_w36b_guard_pause*.py).
    """
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date.max)


def _frozen(**changes: object) -> dict[str, Any]:
    return {
        "activation_event_id": FROZEN_EVENT,
        "action": "FROZEN",
        "strategy_version_id": uuid.UUID(int=7),
        "prior_strategy_version_id": uuid.UUID(int=3),
        "trial_id": None,
        "trial_hash": None,
        "paper_authority": False,
        "live_authority": False,
        "occurred_at": FROZEN_AT,
        "reason_codes": ["PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED"],
        "version": VERSION,
        "parameter_hash": PARAMETER_HASH,
        **changes,
    }


class _Governor:
    """A mocked transaction whose only SQL may be the two advisory locks."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, active: dict[str, Any] | None, *,
        drawdown: Decimal | None = Decimal("0.01"), safety: tuple[str, ...] = (),
        last_action: str | None = "EXPERIMENTAL", reference_used: bool = False,
    ) -> None:
        self.factory = MagicMock()
        self.session = self.factory.begin.return_value.__enter__.return_value
        self.append = MagicMock(return_value=uuid.UUID(int=11))
        self.audit = MagicMock()
        self.drawdown = MagicMock(return_value=drawdown)
        self.safety = MagicMock(return_value=safety)
        monkeypatch.setattr(promotion, "_latest_activation", lambda _: active)
        monkeypatch.setattr(promotion, "_validate_active_identity", lambda _: None)
        monkeypatch.setattr(promotion, "_account_drawdown", self.drawdown)
        monkeypatch.setattr(promotion, "_switch_safety_reasons", self.safety)
        monkeypatch.setattr(promotion, "_append_activation", self.append)
        monkeypatch.setattr(promotion, "_append_audit", self.audit)
        self.last_action = MagicMock(return_value=last_action)
        self.reference_used = MagicMock(return_value=reference_used)
        monkeypatch.setattr(promotion, "_last_authorizing_action", self.last_action)
        monkeypatch.setattr(promotion, "_reactivation_reference_used", self.reference_used)
        self.governor = PostgresPaperStrategyGovernor(self.factory)

    def run(self, **changes: object) -> StrategyActivationCycleResult:
        return self.governor.reactivate_frozen_release(now=NOW, **{**REACTIVATE, **changes})  # type: ignore[arg-type]

    def assert_no_writes(self) -> None:
        self.append.assert_not_called()
        self.audit.assert_not_called()
        statements = [str(call.args[0]) for call in self.session.execute.call_args_list]
        # Per call: the activation lock, then the portfolio claim lock; nothing else.
        assert statements and len(statements) % 2 == 0
        for first, second in zip(statements[::2], statements[1::2], strict=True):
            assert "paper-strategy-activation" in first
            assert "portfolio-entry-claim:CHAMPION_PAPER" in second


@pytest.mark.parametrize(
    "approval_reference", ["", "unbounded\ntext", "x" * 129, "naïve"],
)
def test_reactivation_rejects_unbounded_approval_without_database_access(
    approval_reference: str,
) -> None:
    factory = MagicMock()
    with pytest.raises(ValueError, match="approval reference"):
        PostgresPaperStrategyGovernor(factory).reactivate_frozen_release(
            now=NOW, **{**REACTIVATE, "approval_reference": approval_reference},
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        PostgresPaperStrategyGovernor(factory).reactivate_frozen_release(
            now=NOW.replace(tzinfo=None), **REACTIVATE,
        )
    factory.begin.assert_not_called()


def test_reactivation_preflight_is_ready_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Governor(monkeypatch, _frozen())
    result = harness.run()
    assert result == StrategyActivationCycleResult(
        "READY", (promotion.REACTIVATION_PREFLIGHT_ONLY,), action="EXPERIMENTAL",
        strategy_version=VERSION, trial_hash=None,
    )
    harness.drawdown.assert_called_once_with(harness.session, since=None)
    harness.safety.assert_called_once_with(harness.session, now=NOW)
    harness.assert_no_writes()


@pytest.mark.parametrize(
    ("active", "changes", "drawdown", "safety", "status", "reason"),
    [
        (None, {}, Decimal("0.01"), (), "REFUSED", promotion.REACTIVATION_NO_AUTHORITY),
        (_frozen(action="PROMOTED", paper_authority=True), {}, Decimal("0.01"), (),
         "REFUSED", promotion.REACTIVATION_NOT_FROZEN),
        (_frozen(action="EXPERIMENTAL", paper_authority=True,
                 reason_codes=["OWNER_AUTHORIZED_UNPROVEN_PAPER_RESEARCH"]),
         {}, Decimal("0.01"), (), "REFUSED", promotion.REACTIVATION_NOT_FROZEN),
        (_frozen(reason_codes=[paper_autopilot.HARD_FREEZE_REASON]), {}, Decimal("0.01"), (),
         "REFUSED", promotion.REACTIVATION_HARD_FREEZE),
        (_frozen(), {"expected_version": "research-shallow-pullback-v1"}, Decimal("0.01"), (),
         "REFUSED", promotion.REACTIVATION_IDENTITY_MISMATCH),
        (_frozen(), {"expected_parameter_hash": "0" * 64}, Decimal("0.01"), (),
         "REFUSED", promotion.REACTIVATION_IDENTITY_MISMATCH),
        (_frozen(trial_id=uuid.UUID(int=9), trial_hash="t" * 64), {}, Decimal("0.01"), (),
         "REFUSED", promotion.REACTIVATION_NOT_OWNER_RESEARCH),
        (_frozen(prior_strategy_version_id=None), {}, Decimal("0.01"), (),
         "REFUSED", promotion.REACTIVATION_NOT_OWNER_RESEARCH),
        (_frozen(occurred_at=NOW), {}, Decimal("0.01"), (),
         "REFUSED", promotion.REACTIVATION_CLOCK_BEFORE_FREEZE),
        (_frozen(), {}, None, (), "REFUSED", paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON),
        (_frozen(), {}, paper_autopilot.HARD_FREEZE_ACCOUNT_DRAWDOWN + Decimal("0.0001"), (),
         "REFUSED", promotion.REACTIVATION_DRAWDOWN_AT_HARD_FREEZE),
        (_frozen(), {}, Decimal("0.01"),
         ("PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS",),
         "DEFERRED", "PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS"),
    ],
)
def test_each_reactivation_precondition_refuses_without_writes(
    monkeypatch: pytest.MonkeyPatch, active: dict[str, Any] | None,
    changes: dict[str, str], drawdown: Decimal | None, safety: tuple[str, ...],
    status: str, reason: str,
) -> None:
    harness = _Governor(monkeypatch, active, drawdown=drawdown, safety=safety)
    for execute in (False, True):
        result = harness.run(execute=execute, **changes)
        assert (result.status, result.reason_codes) == (status, (reason,))
    harness.assert_no_writes()


@pytest.mark.parametrize("last_action", ["PROMOTED", "ROLLED_BACK", "BASELINE", None])
def test_frozen_release_last_authorized_other_than_experimental_is_refused(
    monkeypatch: pytest.MonkeyPatch, last_action: str | None,
) -> None:
    """Trial NULL and a prior version (a Shadow generation promotion) is not enough."""
    harness = _Governor(monkeypatch, _frozen(), last_action=last_action)
    for execute in (False, True):
        result = harness.run(execute=execute)
        assert (result.status, result.reason_codes) == (
            "REFUSED", (promotion.REACTIVATION_NOT_EXPERIMENTAL,))
    harness.last_action.assert_called_with(
        harness.session, strategy_version_id=uuid.UUID(int=7))
    harness.assert_no_writes()


def test_reused_approval_reference_is_refused_without_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Governor(monkeypatch, _frozen(), reference_used=True)
    for execute in (False, True):
        result = harness.run(execute=execute)
        assert (result.status, result.reason_codes) == (
            "REFUSED", (promotion.REACTIVATION_REFERENCE_ALREADY_USED,))
    harness.reference_used.assert_called_with(
        harness.session, approval_reference=REACTIVATE["approval_reference"])
    harness.assert_no_writes()


def test_reactivation_execute_appends_one_row_and_one_audit_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Governor(monkeypatch, _frozen())
    result = harness.run(execute=True)
    assert result == StrategyActivationCycleResult(
        "COMPLETE", (OWNER_REACTIVATION_REASON,), action="EXPERIMENTAL",
        strategy_version=VERSION, trial_hash=None,
    )
    harness.append.assert_called_once_with(
        harness.session,
        strategy_version_id=uuid.UUID(int=7),
        prior_strategy_version_id=uuid.UUID(int=3),
        trial_id=None,
        action="EXPERIMENTAL",
        reason_codes=(promotion.OWNER_RESEARCH_REASON, OWNER_REACTIVATION_REASON),
        paper_authority=True,
        now=NOW,
        identity_suffix=f"owner-reactivation:{FROZEN_EVENT}",
    )
    harness.audit.assert_called_once()
    audit = harness.audit.call_args.kwargs
    assert audit["action"] == "OWNER_PAPER_REACTIVATION_AUTHORIZED"
    assert audit["entity_id"] == uuid.UUID(int=11)
    assert audit["idempotency_key"] == f"owner-paper-reactivation:{FROZEN_EVENT}"
    assert audit["event_data"] == {
        "approval_reference": REACTIVATE["approval_reference"],
        "strategy_version": VERSION,
        "parameter_hash": PARAMETER_HASH,
        "frozen_activation_event_id": str(FROZEN_EVENT),
        "frozen_at": FROZEN_AT.isoformat(),
        "freeze_reason_codes": ["PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED"],
        "guard_window_start": NOW.isoformat(),
        "paper_authority": True,
        "live_authority": False,
    }


def test_reactivation_retry_after_success_is_idle_without_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied = _frozen(action="EXPERIMENTAL", paper_authority=True,
                      reason_codes=[OWNER_REACTIVATION_REASON], occurred_at=NOW)
    harness = _Governor(monkeypatch, applied)
    result = harness.run(execute=True)
    assert (result.status, result.reason_codes, result.action) == (
        "IDLE", (promotion.REACTIVATION_ALREADY_APPLIED,), "EXPERIMENTAL")
    harness.assert_no_writes()


def test_owner_research_activation_still_refuses_a_frozen_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Governor(monkeypatch, _frozen(
        version=REQUEST["expected_base_version"],
        parameter_hash=REQUEST["expected_base_parameter_hash"],
    ))
    with pytest.raises(RuntimeError, match="authority changed"):
        harness.governor.activate_owner_research(now=NOW, execute=True, **REQUEST)
    harness.append.assert_not_called()


def test_nothing_in_the_service_code_calls_the_reactivation_tool() -> None:
    """Operator-only: it ships inert; only the CLI script invokes it."""
    source = Path(promotion.__file__).resolve().parents[1]
    callers = [
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if "reactivate_frozen_release" in path.read_text(encoding="utf-8")
    ]
    assert callers == ["strategy/promotion.py"]


# --- guard window -------------------------------------------------------------------


class _Result:
    def __init__(self, *, scalar: object = None, rows: tuple[dict[str, Any], ...] = ()) -> None:
        self._scalar, self._rows = scalar, rows

    def scalar_one(self) -> object:
        return self._scalar

    def mappings(self) -> Iterator[dict[str, Any]]:
        return iter(self._rows)


class _AssessmentSession:
    def __init__(self, window: datetime | None, rows: tuple[dict[str, Any], ...]) -> None:
        self.window, self.rows = window, rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, statement: object, params: dict[str, Any]) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "max(occurred_at)" in sql:
            return _Result(scalar=self.window)
        return _Result(rows=self.rows)


def _trade_rows() -> tuple[dict[str, Any], ...]:
    rows: list[dict[str, Any]] = []
    for number in range(5):
        plan = uuid.UUID(int=100 + number)
        closed = FROZEN_AT - timedelta(hours=5 - number)
        for purpose, price, executed in (
            ("ENTRY", "100", closed - timedelta(days=2)),
            ("EXIT_SUBMIT_MARKET_SELL", "97", closed),
        ):
            rows.append({
                "trade_plan_id": plan, "initial_stop": Decimal("95"),
                "lifecycle_closed_at": closed, "fill_id": uuid.uuid5(plan, purpose),
                "broker": "ALPACA_PAPER", "quantity": Decimal("10"),
                "price": Decimal(price), "executed_at": executed, "purpose": purpose,
            })
    return tuple(rows)


def _pre_w28_evidence_hash(active: dict[str, Any], rows: tuple[dict[str, Any], ...]) -> str:
    """The evidence value exactly as hashed before W-28."""
    value = {
        "activation_event_id": str(active["activation_event_id"]),
        "strategy_version_id": str(active["strategy_version_id"]),
        "fills": [
            {
                "trade_plan_id": str(row["trade_plan_id"]),
                "fill_id": str(row["fill_id"]),
                "purpose": row["purpose"],
                "quantity": str(row["quantity"]),
                "price": str(row["price"]),
                "executed_at": row["executed_at"].astimezone(UTC).isoformat(),
                "closed_at": row["lifecycle_closed_at"].astimezone(UTC).isoformat(),
            }
            for row in rows
        ],
    }
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def test_without_reactivation_the_assessment_and_hash_are_unchanged() -> None:
    active = _frozen(action="EXPERIMENTAL", paper_authority=True)
    rows = _trade_rows()
    session = _AssessmentSession(None, rows)
    assessment = promotion._assess_promoted_release(
        session, active=active, now=NOW,  # type: ignore[arg-type]
    )
    assert assessment.evidence_hash == _pre_w28_evidence_hash(active, rows)
    assert dict(assessment.metrics) == {
        "policy_version": "paper-runtime-rollback-v1",
        "minimum_closed_trades": promotion.MINIMUM_RUNTIME_CLOSED_TRADES,
        "closed_trades": 5,
        "average_realized_r": "-0.600000000000",
        "maximum_drawdown_r": "3.000000000000",
        "maximum_consecutive_losses": 5,
        "incomplete_executed_trades": 0,
    }
    assert (assessment.status, assessment.reason_codes) == (
        "DEGRADED", ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",))
    assert session.calls[-1][1] == {
        "strategy_version_id": active["strategy_version_id"], "window_start": None,
    }


def test_reactivation_window_is_bound_hashed_and_persisted_in_metrics() -> None:
    active = _frozen(action="EXPERIMENTAL", paper_authority=True)
    session = _AssessmentSession(NOW, ())
    assessment = promotion._assess_promoted_release(
        session, active=active, now=NOW,  # type: ignore[arg-type]
    )
    window_sql, window_params = session.calls[0]
    assert "paper_strategy_activation_events" in window_sql
    assert json.loads(window_params["reason_codes"]) == [OWNER_REACTIVATION_REASON]
    assert session.calls[1][1]["window_start"] == NOW
    assert "closed.closed_at >= CAST(:window_start AS timestamptz)" in session.calls[1][0]
    assert assessment.metrics["guard_window_start"] == NOW.isoformat()
    assert assessment.metrics["closed_trades"] == 0
    assert assessment.status == "INSUFFICIENT"
    # The window start is part of the hashed evidence.
    assert assessment.evidence_hash != _pre_w28_evidence_hash(active, ())
    # The benchmark (prior release) read never applies a window.
    benchmark = _AssessmentSession(NOW, ())
    promotion._assess_promoted_release(
        benchmark, active=active, now=NOW, guard_window=False,  # type: ignore[arg-type]
    )
    assert len(benchmark.calls) == 1
    assert benchmark.calls[0][1]["window_start"] is None


# --- owner mail ---------------------------------------------------------------------


def test_reactivation_mail_is_plain_and_not_a_research_start() -> None:
    assert notifier.OWNER_REACTIVATION_REASON == OWNER_REACTIVATION_REASON
    subject, body, priority = render_strategy_activation_email({
        "action": "EXPERIMENTAL", "version": VERSION, "prior_version": "1.3.0",
        "reason_codes": [promotion.OWNER_RESEARCH_REASON, OWNER_REACTIVATION_REASON],
        "occurred_at": NOW, "last_frozen_at": datetime(2026, 11, 20, 21, 5, tzinfo=UTC),
        "trial_hash": None, "paper_authority": True, "live_authority": False,
        "variants_tried_since_last_promotion": 3,
    })
    assert subject == f"[Swing] Strategy switched back on: {VERSION}"
    assert priority == "P2"
    lines = body.splitlines()
    assert lines[0] == (
        f"Paper strategy {VERSION} was switched back on by the owner after the freeze "
        "of 2026-11-20 (UTC)."
    )
    assert "Owner-approved Paper research" not in body
    assert "Bar:" not in body
    assert "real-account authority: DISABLED" in body
    assert len(lines) <= notifier.ACTIVATION_MAX_LINES
    # A first-time owner research start keeps its own wording.
    _, research, _ = render_strategy_activation_email({
        "action": "EXPERIMENTAL", "version": RESEARCH_VERSION, "prior_version": "1.3.0",
        "reason_codes": ["OWNER_AUTHORIZED_UNPROVEN_PAPER_RESEARCH"], "occurred_at": NOW,
        "trial_hash": None, "paper_authority": True, "live_authority": False,
    })
    assert "Owner-approved Paper research" in research


# --- command line -------------------------------------------------------------------

PRODUCTION = {
    "SWING_ENVIRONMENT": "production",
    "DATABASE_URL": "postgresql+psycopg://swing:secret@postgres:5432/swing",
}
ARGS = [
    "--approval-reference", REACTIVATE["approval_reference"],
    "--expected-version", VERSION, "--expected-parameter-hash", PARAMETER_HASH,
]


@pytest.mark.parametrize(
    ("argv", "status", "code"),
    [
        (ARGS, "READY", 0), (ARGS, "DEFERRED", 1), (ARGS, "REFUSED", 1),
        ([*ARGS, "--execute"], "COMPLETE", 0), ([*ARGS, "--execute"], "IDLE", 0),
        ([*ARGS, "--execute"], "READY", 1), ([*ARGS, "--execute"], "REFUSED", 1),
    ],
)
def test_cli_prints_the_result_and_exits_zero_only_on_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
    argv: list[str], status: str, code: int,
) -> None:
    calls: list[dict[str, object]] = []

    def reactivate(self: object, **kwargs: object) -> StrategyActivationCycleResult:
        calls.append(kwargs)
        return StrategyActivationCycleResult(status, ("X",), strategy_version=VERSION)

    monkeypatch.setattr(PostgresPaperStrategyGovernor, "reactivate_frozen_release", reactivate)
    assert tool.main(argv, env=PRODUCTION, cwd=tmp_path, script=tmp_path / "x.py",
                     factory=MagicMock(), clock=lambda: NOW) == code
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == status
    assert report["strategy_version"] == VERSION
    assert calls == [{
        "now": NOW, "approval_reference": REACTIVATE["approval_reference"],
        "expected_version": VERSION, "expected_parameter_hash": PARAMETER_HASH,
        "execute": "--execute" in argv,
    }]


def test_cli_execute_refuses_worktree_and_non_production_before_any_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    called = MagicMock()
    monkeypatch.setattr(PostgresPaperStrategyGovernor, "reactivate_frozen_release", called)
    worktree = tmp_path / ".claude" / "worktrees" / "w"
    for env, cwd, reason in (
        (PRODUCTION, worktree, tool.TOOL_WORKTREE),
        ({"DATABASE_URL": "postgresql+psycopg://swing:swing@localhost:5432/swing"},
         tmp_path, tool.TOOL_NOT_PRODUCTION),
    ):
        assert tool.main([*ARGS, "--execute"], env=env, cwd=cwd, script=tmp_path / "x.py",
                         factory=MagicMock()) == 1
        report = json.loads(capsys.readouterr().out)
        assert (report["status"], report["reason_codes"]) == ("REFUSED", [reason])
    called.assert_not_called()
    # A preflight may run from anywhere.
    monkeypatch.setattr(
        PostgresPaperStrategyGovernor, "reactivate_frozen_release",
        lambda self, **kwargs: StrategyActivationCycleResult("READY", ("X",)),
    )
    assert tool.main(ARGS, env={}, cwd=worktree, script=worktree / "x.py",
                     factory=MagicMock()) == 0


def test_cli_reports_an_invalid_request_as_refused(
    capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    factory = MagicMock()
    argv = [*ARGS[:1], "bad reference", *ARGS[2:]]
    assert tool.main(argv, env={}, cwd=tmp_path, script=tmp_path / "x.py",
                     factory=factory) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["reason_codes"] == [tool.TOOL_INVALID_REQUEST]
    factory.begin.assert_not_called()


# --- PostgreSQL: the full freeze, re-activation and re-freeze cycle -----------------

_TRADE_TABLES = (
    "instruments", "signals", "trade_plans", "order_intents",
    "paper_fill_observations", "paper_exit_events",
)


def _seed_losses(connection: Any, version_id: object, closes: list[datetime]) -> None:
    """Closed Champion Paper losers (-0.6 R each) of one strategy version."""
    for closed in closes:
        instrument, signal, plan = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        connection.execute(text("INSERT INTO instruments (id,symbol) VALUES (:id,:symbol)"),
                           {"id": instrument, "symbol": f"W28{plan.hex[:6]}"})
        connection.execute(text(
            "INSERT INTO signals (id,instrument_id,strategy_version_id) "
            "VALUES (:id,:instrument,:version)"
        ), {"id": signal, "instrument": instrument, "version": version_id})
        connection.execute(text(
            "INSERT INTO trade_plans (id,signal_id,initial_stop,portfolio,state) "
            "VALUES (:id,:signal,95,'CHAMPION_PAPER','CLOSED')"
        ), {"id": plan, "signal": signal})
        connection.execute(text(
            "INSERT INTO paper_exit_events (id,trade_plan_id,phase,occurred_at) "
            "VALUES (:id,:plan,'CLOSED',:closed)"
        ), {"id": uuid.uuid4(), "plan": plan, "closed": closed})
        for purpose, price, executed in (
            ("ENTRY", 100, closed - timedelta(days=2)),
            ("EXIT_SUBMIT_MARKET_SELL", 97, closed),
        ):
            intent = uuid.uuid4()
            connection.execute(text(
                "INSERT INTO order_intents (id,trade_plan_id,purpose) VALUES (:id,:plan,:p)"
            ), {"id": intent, "plan": plan, "p": purpose})
            connection.execute(text(
                "INSERT INTO paper_fill_observations "
                "(id,order_intent_id,broker,quantity,price,executed_at) "
                "VALUES (:id,:intent,'ALPACA_PAPER',10,:price,:executed)"
            ), {"id": uuid.uuid4(), "intent": intent, "price": price, "executed": executed})


def _observe_equity(connection: Any, at: datetime) -> None:
    connection.execute(text(
        "INSERT INTO paper_account_observations (id,portfolio_id,broker,is_complete,cash,"
        "equity,non_marginable_buying_power,trading_blocked,account_blocked,"
        "trade_suspended_by_user,broker_observed_at,ingested_at,content_hash) "
        "SELECT :id, portfolio.id, 'ALPACA_PAPER', true, 100000, 100000, 100000, false, "
        "false, false, :at, :at, :hash FROM portfolios portfolio "
        "WHERE portfolio.portfolio_key = 'CHAMPION_PAPER'"
    ), {"id": uuid.uuid4(), "at": at, "hash": uuid.uuid4().hex * 2})


def _count(connection: Any, sql: str) -> int:
    return int(connection.execute(text(sql)).scalar_one())


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
def test_reactivation_pg_window_clears_old_streak_and_new_streak_refreezes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    t0 = datetime(2055, 2, 1, 16, tzinfo=UTC)
    try:
        with engine.connect() as connection, connection.begin() as outer:
            for table in _TRADE_TABLES:
                connection.execute(text(f"CREATE TEMP TABLE {table} ON COMMIT DROP AS "
                                        f"SELECT * FROM public.{table} WITH NO DATA"))
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            with factory.begin() as session:
                _seed_baseline(session)
            # The switch gate has its own tests; here it is satisfied by construction.
            monkeypatch.setattr(promotion, "_switch_safety_reasons", lambda session, now: ())
            governor = PostgresPaperStrategyGovernor(factory)
            started = governor.activate_owner_research(now=t0, execute=True, **REQUEST)
            assert (started.status, started.strategy_version) == ("COMPLETE", RESEARCH_VERSION)
            with factory() as session:
                experiment = promotion._latest_activation(session)
            assert experiment is not None
            version_id = experiment["strategy_version_id"]

            # Five losses in a row freeze it (no re-activation row: unchanged hash).
            _seed_losses(connection, version_id, [t0 + timedelta(hours=h) for h in range(1, 6)])
            with factory() as session:
                before = promotion._assess_promoted_release(session, active=experiment, now=t0)
                rows = tuple(dict(row) for row in session.execute(text(
                    "SELECT plan.id AS trade_plan_id, fill.id AS fill_id, intent.purpose, "
                    "fill.quantity, fill.price, fill.executed_at, "
                    "event.occurred_at AS lifecycle_closed_at "
                    "FROM trade_plans plan JOIN paper_exit_events event "
                    "ON event.trade_plan_id = plan.id JOIN order_intents intent "
                    "ON intent.trade_plan_id = plan.id JOIN paper_fill_observations fill "
                    "ON fill.order_intent_id = intent.id "
                    "ORDER BY event.occurred_at, plan.id, fill.executed_at, fill.id"
                )).mappings())
            assert before.evidence_hash == _pre_w28_evidence_hash(experiment, rows)
            assert "guard_window_start" not in before.metrics
            frozen = governor.reconcile(now=t0 + timedelta(hours=6))
            assert (frozen.action, frozen.reason_codes) == (
                "FROZEN", ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",))
            held = governor.reconcile(now=t0 + timedelta(hours=7))
            assert held.reason_codes == (promotion.FROZEN_AWAITING_OWNER_REACTIVATION,)
            with pytest.raises(RuntimeError, match="authority changed"):
                governor.activate_owner_research(
                    now=t0 + timedelta(hours=7), execute=True, **REQUEST)

            request = {
                "approval_reference": "owner-w28-integration",
                "expected_version": RESEARCH_VERSION,
                "expected_parameter_hash": RESEARCH_PARAMETERS.parameter_hash,
            }
            at = t0 + timedelta(hours=8)
            unknown = governor.reactivate_frozen_release(now=at, execute=True, **request)
            assert unknown.reason_codes == (paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON,)
            _observe_equity(connection, t0 + timedelta(hours=7, minutes=30))
            events = "SELECT count(*) FROM paper_strategy_activation_events"
            audits = "SELECT count(*) FROM audit_events"
            counts = (_count(connection, events), _count(connection, audits))
            assert governor.reactivate_frozen_release(now=at, **request).status == "READY"
            mismatch = governor.reactivate_frozen_release(
                now=at, execute=True, **{**request, "expected_parameter_hash": "0" * 64})
            assert mismatch.reason_codes == (promotion.REACTIVATION_IDENTITY_MISMATCH,)
            assert (_count(connection, events), _count(connection, audits)) == counts

            done = governor.reactivate_frozen_release(now=at, execute=True, **request)
            assert (done.status, done.action) == ("COMPLETE", "EXPERIMENTAL")
            assert _count(connection, events) == counts[0] + 1
            assert _count(connection, "SELECT count(*) FROM audit_events WHERE "
                          "action='OWNER_PAPER_REACTIVATION_AUTHORIZED'") == 1
            retry = governor.reactivate_frozen_release(
                now=at + timedelta(seconds=1), execute=True, **request)
            assert retry.reason_codes == (promotion.REACTIVATION_ALREADY_APPLIED,)
            assert _count(connection, events) == counts[0] + 1
            with factory() as session:
                reactivated = promotion._latest_activation(session)
            assert reactivated is not None
            assert reactivated["strategy_version_id"] == version_id
            assert reactivated["prior_strategy_version_id"] == experiment[
                "prior_strategy_version_id"]
            assert reactivated["paper_authority"] and not reactivated["live_authority"]
            assert reactivated["trial_id"] is None
            assert reactivated["reason_codes"] == [
                promotion.OWNER_RESEARCH_REASON, OWNER_REACTIVATION_REASON]
            assert PostgresPaperStrategyAuthority(factory).active_release().parameters == (
                RESEARCH_PARAMETERS)

            # The old five-loss streak no longer trips the guard.
            assessed = governor.reconcile(now=at + timedelta(minutes=5))
            assert assessed.action is None and assessed.assessment_status == "INSUFFICIENT"
            metrics = connection.execute(text(
                "SELECT metrics FROM paper_strategy_runtime_assessments "
                "WHERE activation_event_id = :id"
            ), {"id": reactivated["activation_event_id"]}).scalar_one()
            assert metrics["guard_window_start"] == at.isoformat()
            assert metrics["closed_trades"] == 0
            # The persisted shape after a re-activation: runtime, window, autopilot.
            assert set(metrics) == {
                "policy_version", "minimum_closed_trades", "closed_trades",
                "average_realized_r", "maximum_drawdown_r", "maximum_consecutive_losses",
                "incomplete_executed_trades", "guard_window_start",
                "autopilot_policy_version", "base_average_realized_r",
            }
            # /review/strategy reads it (it answered 503 for this shape before) and
            # the strict response view accepts it.
            review = PostgresStrategyReviewRepository(factory).latest()
            assert review is not None
            runtime = review["runtime_assessment"]
            assert isinstance(runtime, dict)
            assert runtime["status"] == "INSUFFICIENT"
            runtime_metrics = runtime["metrics"]
            assert isinstance(runtime_metrics, dict)
            assert set(runtime_metrics) == set(metrics)
            assert runtime_metrics["guard_window_start"] == (
                at.isoformat().replace("+00:00", "Z"))
            StrategyReviewAvailable.model_validate(
                {"status": "available", "paper_strategy": review})

            # A new five-loss streak after the window start freezes it again.
            _seed_losses(connection, version_id,
                         [at + timedelta(days=1, hours=h) for h in range(5)])
            refrozen = governor.reconcile(now=at + timedelta(days=2))
            assert (refrozen.action, refrozen.reason_codes) == (
                "FROZEN", ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",))

            # The re-activation mail is immediate and plain.
            notifications = PostgresNotificationRepository(factory)
            assert notifications.enqueue_strategy_activation_events(
                recipient_hash="0" * 64, not_before=at - timedelta(seconds=1),
                now=at + timedelta(days=2, minutes=1),
            ) == 2
            bodies = [row[0] for row in connection.execute(text(
                "SELECT body FROM notification_outbox "
                "WHERE source_type='PAPER_STRATEGY_ACTIVATION' ORDER BY created_at, id"))]
            freeze_day = (t0 + timedelta(hours=6)).date().isoformat()
            assert any(
                f"{RESEARCH_VERSION} was switched back on by the owner after the freeze "
                f"of {freeze_day} (UTC)." in body for body in bodies
            )

            # The same reference cannot re-activate the later freeze; a new one can.
            again = at + timedelta(days=2, minutes=5)
            reused = governor.reactivate_frozen_release(now=again, execute=True, **request)
            assert reused.reason_codes == (promotion.REACTIVATION_REFERENCE_ALREADY_USED,)
            assert _count(connection, events) == counts[0] + 2  # re-activation + re-freeze
            fresh = governor.reactivate_frozen_release(
                now=again, execute=True,
                **{**request, "approval_reference": "owner-w28-integration-b"})
            assert (fresh.status, fresh.action) == ("COMPLETE", "EXPERIMENTAL")
            assert _count(connection, events) == counts[0] + 3
            assert _count(connection, "SELECT count(*) FROM audit_events WHERE "
                          "action='OWNER_PAPER_REACTIVATION_AUTHORIZED'") == 2
            outer.rollback()
    finally:
        engine.dispose()


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
def test_reactivation_pg_refuses_frozen_promotion_without_source_trial() -> None:
    """A frozen PROMOTED release with trial NULL and a prior version is not research."""
    engine = create_engine(os.environ["DATABASE_URL"])
    t0 = datetime(2055, 3, 1, 16, tzinfo=UTC)
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            with factory.begin() as session:
                _seed_baseline(session)
                baseline = promotion._latest_activation(session)
                assert baseline is not None
                _, promoted_id = promotion._activate_parameters(
                    session, active=baseline, parameters=RESEARCH_PARAMETERS,
                    hypothesis_id=None, source_trial_id=None, evidence_hash="e" * 64,
                    reason_code="DETERMINISTIC_SHADOW_GENERATION_ELIGIBLE", now=t0,
                    assessment=None, version="paper-w28-generation",
                    activation_action="PROMOTED",
                )
                promoted = promotion._latest_activation(session)
                assert promoted is not None and promoted["action"] == "PROMOTED"
                assert promoted["trial_id"] is None
                assert promoted["prior_strategy_version_id"] is not None
                promotion._append_activation(
                    session, strategy_version_id=promoted["strategy_version_id"],
                    prior_strategy_version_id=promoted["prior_strategy_version_id"],
                    trial_id=None, action="FROZEN",
                    reason_codes=("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",),
                    paper_authority=False, now=t0 + timedelta(hours=1),
                    identity_suffix="w28-generation-freeze",
                )
            _observe_equity(connection, t0 + timedelta(hours=1, minutes=30))
            events = "SELECT count(*) FROM paper_strategy_activation_events"
            audits = "SELECT count(*) FROM audit_events"
            counts = (_count(connection, events), _count(connection, audits))
            governor = PostgresPaperStrategyGovernor(factory)
            for execute in (False, True):
                refused = governor.reactivate_frozen_release(
                    now=t0 + timedelta(hours=2), execute=execute,
                    approval_reference="owner-w28-generation",
                    expected_version="paper-w28-generation",
                    expected_parameter_hash=RESEARCH_PARAMETERS.parameter_hash,
                )
                assert (refused.status, refused.reason_codes) == (
                    "REFUSED", (promotion.REACTIVATION_NOT_EXPERIMENTAL,))
            assert (_count(connection, events), _count(connection, audits)) == counts
            outer.rollback()
    finally:
        engine.dispose()


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
@pytest.mark.parametrize("first_entry", ["CANCELED", "PARTIALLY_FILLED"])
def test_reactivation_pg_preflight_with_terminally_partial_filled_book(
    monkeypatch: pytest.MonkeyPatch, first_entry: str,
) -> None:
    """W-29: a protected book of terminal partial fills no longer defers re-activation."""
    from test_switch_partial_fill_postgres import PRODUCTION_SHAPE, seed_book

    real_gate = promotion._switch_safety_reasons
    engine = create_engine(os.environ["DATABASE_URL"])
    t0 = datetime(2055, 2, 1, 16, tzinfo=UTC)
    try:
        with engine.connect() as connection, connection.begin() as outer:
            for table in _TRADE_TABLES:
                connection.execute(text(f"CREATE TEMP TABLE {table} ON COMMIT DROP AS "
                                        f"SELECT * FROM public.{table} WITH NO DATA"))
            # The book's journals reference the temp trade tables: same columns and
            # unique keys (the writers rely on ON CONFLICT), no foreign keys.
            for table in ("order_intent_events", "paper_order_observations"):
                connection.execute(text(f"CREATE TEMP TABLE {table} "
                                        f"(LIKE public.{table} INCLUDING ALL) ON COMMIT DROP"))
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            with factory.begin() as session:
                base_id = _seed_baseline(session)
            monkeypatch.setattr(promotion, "_switch_safety_reasons", lambda session, now: ())
            governor = PostgresPaperStrategyGovernor(factory)
            started = governor.activate_owner_research(now=t0, execute=True, **REQUEST)
            assert started.status == "COMPLETE"
            with factory() as session:
                experiment = promotion._latest_activation(session)
            assert experiment is not None
            _seed_losses(connection, experiment["strategy_version_id"],
                         [t0 + timedelta(hours=h) for h in range(1, 6)])
            assert governor.reconcile(now=t0 + timedelta(hours=6)).action == "FROZEN"
            at = t0 + timedelta(hours=8)
            _observe_equity(connection, t0 + timedelta(hours=7, minutes=30))
            request = {
                "approval_reference": "owner-w29-integration",
                "expected_version": RESEARCH_VERSION,
                "expected_parameter_hash": RESEARCH_PARAMETERS.parameter_hash,
            }
            # The real gate, over a real journal of the production-shaped book.
            monkeypatch.setattr(promotion, "_switch_safety_reasons", real_gate)
            shapes = ((*PRODUCTION_SHAPE[0][:3], first_entry), *PRODUCTION_SHAPE[1:])
            with factory.begin() as session:
                seed_book(session, monkeypatch, at - timedelta(seconds=1), shapes=shapes,
                          closed_quarantined=False, base_id=base_id)
            events = "SELECT count(*) FROM paper_strategy_activation_events"
            count = _count(connection, events)
            dry_run = governor.reactivate_frozen_release(now=at, **request)
            if first_entry == "CANCELED":
                assert (dry_run.status, dry_run.reason_codes) == (
                    "READY", ("OWNER_PAPER_REACTIVATION_PREFLIGHT_ONLY",))
            else:
                assert dry_run.status == "DEFERRED"
                assert set(dry_run.reason_codes) == {
                    "PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS",
                    "PAPER_STRATEGY_SWITCH_DEFERRED_NONTERMINAL_ENTRY",
                }
            assert _count(connection, events) == count
            outer.rollback()
    finally:
        engine.dispose()
