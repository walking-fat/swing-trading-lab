"""Shadow nomination accepts governance-v5 trials blocked only by evidence volume."""

import json
import os
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowNomination,
    nominate_shadow_program,
    shadow_nominable_reasons,
)
from swing_trading_assistant.strategy.shadow_repository import NOMINABLE_REASON_CODES_SQL

V5 = "trend-pullback-governance-v5"
PROD_V5 = (
    "BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE",
    "INSUFFICIENT_TOTAL_REPLAY_TRADES",
    "INSUFFICIENT_WALK_FORWARD_TRADES",
)

CASES = [
    (V5, PROD_V5, "BOUNDED_RESEARCH_REPLAY", True),
    (V5, ("EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE",), "EXECUTION_DIAGNOSTIC_REPLAY", True),
    ("trend-pullback-daily-replay-v4", ("EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE",),
     "EXECUTION_DIAGNOSTIC_REPLAY", True),
    (V5, ("EARLY_DIAGNOSTIC_REPLAY_NON_PROMOTABLE", "INSUFFICIENT_HOLDOUT_TRADES"),
     "EARLY_DIAGNOSTIC_REPLAY", True),
    # Exit-policy (conditional-hold) Challenger: replay cannot score it; Shadow can.
    (V5, (*PROD_V5, "CONDITIONAL_EXIT_RESEARCH_ONLY_INTRADAY_EVENT_VALIDATION_REQUIRED"),
     "BOUNDED_RESEARCH_REPLAY", True),
    # Mode mismatch, performance failure, no mode code, unknown evaluator: rejected.
    (V5, PROD_V5, "EXECUTION_DIAGNOSTIC_REPLAY", False),
    (V5, (*PROD_V5, "NEGATIVE_HOLDOUT_EXPECTANCY"), "BOUNDED_RESEARCH_REPLAY", False),
    (V5, ("INSUFFICIENT_TOTAL_REPLAY_TRADES",), "ELAPSED_EVIDENCE", False),
    (V5, (), "BOUNDED_RESEARCH_REPLAY", False),
    ("trend-pullback-daily-replay-v1", PROD_V5, "BOUNDED_RESEARCH_REPLAY", False),
]


@pytest.mark.parametrize(("evaluator", "codes", "mode", "expected"), CASES)
def test_nominable_reason_policy(evaluator, codes, mode, expected):
    assert shadow_nominable_reasons(evaluator, codes, mode) is expected


def _nomination(codes, mode, evaluator=V5, challenger=None):
    base = BASELINE_RELEASE.parameters
    challenger = challenger or replace(base, pullback_depth_min=Decimal("0.02"))
    return ShadowNomination(
        hypothesis_id=uuid4(),
        source_trial_id=uuid4(),
        strategy_id="champion_trend_pullback",
        active_strategy_version="1.3.0",
        active_parameter_hash=base.parameter_hash,
        challenger_parameters=challenger.as_json_value(),
        source_evaluator_version=evaluator,
        source_status="INCOMPLETE",
        source_complete=True,
        source_promotable=False,
        source_reason_codes=tuple(codes),
        source_metrics={
            "base_parameter_hash": base.parameter_hash,
            "challenger_parameter_hash": challenger.parameter_hash,
            "decision": {"status": "INCOMPLETE", "promotable": False,
                         "reason_codes": list(codes)},
            "governance": {"evidence_mode": mode},
        },
        risk_envelope_hash="1" * 64,
        universe_release_hash="2" * 64,
        market_calendar_hash="3" * 64,
        planning_policy_hash="4" * 64,
        historical_evidence_hash="6" * 64,
        initial_checkpoint_hash="5" * 64,
        initial_equity=Decimal("100000"),
        initial_cash=Decimal("100000"),
        initial_buying_power=Decimal("100000"),
        next_market_session=date(2026, 9, 28),
        holdout_planning_ends_on=date(2026, 10, 19),
        frozen_at=datetime(2026, 9, 28, 12, tzinfo=UTC),
    )


def test_prod_shaped_v5_trial_freezes_a_shadow_program():
    program = nominate_shadow_program(_nomination(PROD_V5, "BOUNDED_RESEARCH_REPLAY"))
    assert program.source_trial_id is not None


def test_exit_policy_challenger_is_nominated_for_prospective_scoring():
    challenger = replace(BASELINE_RELEASE.parameters, exit_policy="conditional-hold-v1")
    codes = (*PROD_V5, "CONDITIONAL_EXIT_RESEARCH_ONLY_INTRADAY_EVENT_VALIDATION_REQUIRED")
    program = nominate_shadow_program(
        _nomination(codes, "BOUNDED_RESEARCH_REPLAY", challenger=challenger)
    )
    assert program.challenger_parameter_hash == challenger.parameter_hash
    assert program.challenger_parameters["exit_policy"] == "conditional-hold-v1"


def test_quality_failure_is_never_nominated():
    with pytest.raises(ValueError, match="evidence volume"):
        nominate_shadow_program(
            _nomination((*PROD_V5, "NEGATIVE_HOLDOUT_EXPECTANCY"), "BOUNDED_RESEARCH_REPLAY")
        )


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PG")
def test_sql_prefilter_matches_python_policy():
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            for _evaluator, codes, _mode, expected in CASES:
                if _mode == "EXECUTION_DIAGNOSTIC_REPLAY" and codes == PROD_V5:
                    continue  # Mode is checked in Python only.
                if _evaluator == "trend-pullback-daily-replay-v1":
                    continue  # Evaluator is a separate SQL predicate.
                got = connection.execute(
                    text("SELECT " + NOMINABLE_REASON_CODES_SQL.format(codes="CAST(:c AS jsonb)")),
                    {"c": json.dumps(list(codes))},
                ).scalar_one()
                assert got is expected, codes
    finally:
        engine.dispose()
