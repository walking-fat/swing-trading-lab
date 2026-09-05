"""Exercise the real qualification entry point against deterministic source rows."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker
from test_shadow_qualification import _manifest

from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS
from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError, evidence_hash
from swing_trading_assistant.strategy.shadow_repository import PostgresShadowChallengerRepository


class _Rows(list):
    def mappings(self):
        return self

    def scalars(self):
        return self

    def all(self):
        return list(self)

    def one(self):
        assert len(self) == 1
        return self[0]

    def one_or_none(self):
        assert len(self) <= 1
        return self[0] if self else None

    scalar_one = one


def test_qualified_repository_entry_reaches_real_planning_verifier() -> None:
    # This is a wiring regression, not proof of a successful promotion: the
    # real verifier must reject the deliberately absent 252-session calendar.
    # All repository methods and qualification/replay validators remain real.
    program, runs, evaluations = _manifest()
    days = tuple(run.signal_session for run in runs[::2])
    calendar = [{"session_date": (days[0] + timedelta(days=i)).isoformat()} for i in range(30)]
    hypothesis = {"parameters": program.challenger_parameters}
    reasons = ["EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE"]
    metrics = {
        "base_parameter_hash": program.base_parameter_hash,
        "challenger_parameter_hash": program.challenger_parameter_hash,
        "decision": {"status": "INCOMPLETE", "promotable": False, "reason_codes": reasons},
        "governance": {"evidence_mode": "EXECUTION_DIAGNOSTIC_REPLAY"},
    }
    trial_hash = evidence_hash(
        {
            "hypothesis_hash": evidence_hash(hypothesis),
            "evaluation_trial_hash": evidence_hash(
                {"source_set_hash": "1" * 64, "metrics": metrics}
            ),
        }
    )
    program = replace(
        program, market_calendar_hash=evidence_hash(calendar), historical_evidence_hash=trial_hash
    )
    now = datetime.combine(days[-1], datetime.min.time(), tzinfo=UTC) + timedelta(hours=21)
    program_row = {**asdict(program), "program_hash": program.program_hash}
    source = {
        "hypothesis_id": program.hypothesis_id,
        "trial_id": program.source_trial_id,
        "hypothesis": hypothesis,
        "hypothesis_hash": evidence_hash(hypothesis),
        "trial_hash": trial_hash,
        "source_set_hash": "1" * 64,
        "metrics": metrics,
        "hypothesis_complete": True,
        "hypothesis_executable": False,
        "base_strategy_id": program.strategy_id,
        "base_strategy_version": program.base_strategy_version,
        "base_parameter_hash": program.base_parameter_hash,
        "trial_created_at": program.frozen_at,
        "evaluator_version": "trend-pullback-daily-replay-v4",
        "status": "INCOMPLETE",
        "complete": True,
        "promotable": False,
        "reason_codes": reasons,
    }
    run_rows, evaluation_rows, original_rows = [], [], []

    class SessionRows:
        verifier_queries = 0

        def execute(self, statement, parameters=None):
            sql = " ".join(str(statement).split())
            if "assessment.id AS assessment_id" in sql:
                return _Rows(
                    [
                        {
                            **program_row,
                            "assessment_complete": True,
                            "assessment_promotable": True,
                            "assessment_paper_authority": False,
                            "assessment_live_authority": False,
                            "assessment_reasons": [],
                            "evidence_cutoff": now,
                        }
                    ]
                )
            if "FROM paper_shadow_challenger_programs" in sql:
                return _Rows([program_row])
            if "FROM strategy_trials trial" in sql:
                return _Rows([source])
            if "account.equity" in sql:
                return _Rows(
                    [
                        {
                            "status": "CLEAR",
                            "broker_observed_at": program.frozen_at,
                            "equity": program.initial_equity,
                            "cash": program.initial_cash,
                            "non_marginable_buying_power": program.initial_buying_power,
                            "is_complete": True,
                            "trading_blocked": False,
                            "account_blocked": False,
                            "trade_suspended_by_user": False,
                        }
                    ]
                )
            if "jsonb_agg" in sql:
                return _Rows([calendar])
            if "SELECT session_date FROM market_sessions" in sql:
                return _Rows(days)
            if "FROM paper_shadow_challenger_session_runs" in sql:
                return _Rows(run_rows)
            if "original.id AS original_id" in sql:
                return _Rows(original_rows)
            if "FROM paper_shadow_challenger_evaluations" in sql:
                return _Rows(evaluation_rows)
            if "SELECT strategy.code_hash, parameters.parameters" in sql:
                self.verifier_queries += 1
                return _Rows(
                    [{"code_hash": "2" * 64, "parameters": DEFAULT_PARAMETERS.as_json_value()}]
                )
            if "count(*)" in sql:
                return _Rows([0])
            assert any(
                table in sql
                for table in (
                    "paper_shadow_challenger_plans",
                    "paper_shadow_challenger_outcomes",
                    "paper_shadow_challenger_lifecycle_events",
                    "paper_shadow_challenger_observations",
                    "paper_shadow_challenger_valuation_marks",
                    "paper_broker_checkpoints",
                    "market_sessions",
                    "daily_bars",
                )
            ), sql
            return _Rows()

    session = SessionRows()
    repository = PostgresShadowChallengerRepository(sessionmaker())
    for run, evaluation in zip(runs, evaluations, strict=True):
        at = datetime.combine(run.signal_session, datetime.min.time(), tzinfo=UTC) + timedelta(
            hours=21
        )
        ledger = repository.planning_commitments(
            program_id=program.id,
            cohort=run.cohort,
            signal_session=run.signal_session,
            as_of=at,
            session=session,
        )
        original_snapshot = {
            "symbol": evaluation.symbol,
            "session": evaluation.signal_session.isoformat(),
        }
        original_id = evaluation.instrument_id
        original_hash = evidence_hash(original_snapshot)
        inputs = {
            "schema_version": "prospective-shadow-input-v1",
            "program_hash": program.program_hash,
            "cohort": evaluation.cohort.value,
            "parameter_hash": evaluation.parameter_hash,
            "symbol": evaluation.symbol,
            "signal_session": evaluation.signal_session,
            "effective_regime": "GREEN",
            "source_bar_hashes": evaluation.source_bar_hashes,
            "universe_release_hash": run.universe_release_hash,
            "market_calendar_hash": program.market_calendar_hash,
        }
        snapshot = {
            **evaluation.decision_snapshot,
            "program_hash": program.program_hash,
            "market_calendar_hash": program.market_calendar_hash,
            "input_hash": evidence_hash(inputs),
            "shadow_portfolio_selection": {
                "starting_ledger_hash": ledger.ledger_hash,
                "selected": False,
                "reason_codes": [],
            },
            "source_strategy_evaluation": {"id": str(original_id), "decision_hash": original_hash},
        }
        evaluation = replace(
            evaluation,
            market_calendar_hash=program.market_calendar_hash,
            input_hash=evidence_hash(inputs),
            decision_snapshot=snapshot,
            decision_hash=evidence_hash(snapshot),
        )
        run = replace(
            run,
            market_calendar_hash=program.market_calendar_hash,
            starting_ledger_hash=ledger.ledger_hash,
            starting_ledger_snapshot={**ledger.ledger_snapshot, "as_of": str(at)},
            evaluation_hashes=(evaluation.decision_hash,),
        )
        run_rows.append(
            {
                **asdict(run),
                "cohort": run.cohort.value,
                "run_hash": run.run_hash,
                "sensor_bar_hashes": {
                    symbol: list(hashes) for symbol, hashes in run.sensor_bar_hashes.items()
                },
                "created_at": at,
            }
        )
        evaluation_rows.append(
            {**asdict(evaluation), "cohort": evaluation.cohort.value, "created_at": at}
        )
        original_rows.append(
            {
                "shadow_id": evaluation.id,
                "original_id": original_id,
                "instrument_id": evaluation.instrument_id,
                "signal_session": evaluation.signal_session,
                "decision_snapshot": original_snapshot,
                "decision_hash": original_hash,
                "strategy_id": program.strategy_id,
                "version": program.base_strategy_version,
                "parameter_hash": program.base_parameter_hash,
            }
        )

    with pytest.raises(ShadowEvidenceError, match="exact history/activation calendar"):
        repository.qualified_for_promotion(
            session=session,
            now=now,
            active={
                "strategy_id": program.strategy_id,
                "version": program.base_strategy_version,
                "parameter_hash": program.base_parameter_hash,
                "paper_authority": True,
                "live_authority": False,
                "action": "ACTIVE",
            },
        )
    assert session.verifier_queries == 1
