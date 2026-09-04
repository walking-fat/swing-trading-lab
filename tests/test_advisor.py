from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx

from swing_trading_assistant.advisor import (
    AdvisorError,
    AdvisorInput,
    AdvisorReport,
    CandidateNote,
    OpenAIAdvisorClient,
    _candidate_fact,
    _paper_performance_facts,
    _select_notable_candidates,
    run_advisor_cycle,
)
from swing_trading_assistant.config import Settings

NOW = datetime(2026, 9, 3, 21, 0, tzinfo=UTC)


def _facts(*, sufficient: bool = False) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "signal_session": "2026-09-02",
        "as_of": "2026-09-03T20:00:00Z",
        "detail_set_scope": {
            "candidate_population": {
                "scope": "current_signal_session",
                "complete": True,
                "count": 2,
            },
            "notable_candidate_evaluations": {
                "scope": "current_signal_session_selected_focus",
                "complete_for_selection_rule": True,
                "count": 2,
            },
            "published_plans": {
                "scope": "current_signal_session",
                "complete": True,
                "count": 1,
            },
        },
        "paper_activity": {
            "scope_definition": {
                "current_signal_session": "2026-09-02",
                "lifetime_snapshot_at": "2026-09-03T20:00:00Z",
            },
            "current_signal_session": {"evaluations": 2, "plans": 1},
            "lifetime_snapshot": {"evaluations": 14, "plans": 3},
            "sample_sufficient_for_strategy_change": sufficient,
        },
        "candidate_population": {
            "complete_count": 2,
            "status_counts": {"ACCEPTED": 1, "REJECTED": 1},
        },
        "notable_candidate_evaluations": [
            {"symbol": "VGT", "deterministic_status": "ACCEPTED"},
            {"symbol": "SPY", "deterministic_status": "REJECTED"},
        ],
        "rejection_summary": {"total": 1, "reason_counts": {"NO_SETUP": 1}},
    }


def _source(*, sufficient: bool = False) -> AdvisorInput:
    return AdvisorInput(
        signal_session=date(2026, 9, 2),
        as_of=datetime(2026, 9, 3, 20, 0, tzinfo=UTC),
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        source_set_hash="a" * 64,
        facts=_facts(sufficient=sufficient),
    )


def _report_json(*, sufficient: bool = False) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "signal_session": "2026-09-02",
        "as_of": "2026-09-03T20:00:00Z",
        "executive_summary": "One deterministic setup was published.",
        "paper_activity_summary": "No Paper fill has occurred yet.",
        "candidate_notes": [
            {
                "symbol": "VGT",
                "deterministic_status": "ACCEPTED",
                "observation": "The rules accepted this setup.",
                "uncertainties": ["No fill evidence exists."],
            },
            {
                "symbol": "SPY",
                "deterministic_status": "REJECTED",
                "observation": "The deterministic rules rejected this setup.",
                "uncertainties": [],
            },
        ],
        "strategy_observations": ["One session cannot establish expectancy."],
        "risk_observations": ["No real-money execution is authorized."],
        "data_quality_observations": [],
        "next_review_actions": ["Accumulate closed Paper trades."],
        "sample_sufficient_for_strategy_change": sufficient,
        "strategy_change_rationale": "The deterministic sample gate is not met.",
    }


def _settings() -> Settings:
    return Settings.from_env(
        {
            "ADVISOR_ANALYSIS_ENABLED": "true",
            "OPENAI_RESEARCH_ENABLED": "true",
            "OPENAI_API_KEY": "configured",
        }
    )


def test_openai_advisor_uses_strict_no_tool_response_and_validates_identity() -> None:
    observed: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "resp_advisor",
                "model": "gpt-5.6-sol",
                "status": "completed",
                "output_text": json.dumps(_report_json()),
                "usage": {"input_tokens": 300, "output_tokens": 150},
            },
        )

    client = OpenAIAdvisorClient(
        "not-a-real-key",
        model="gpt-5.6-sol",
        reasoning_effort="medium",
        max_output_tokens=2000,
        base_url="https://api.openai.com/v1",
        transport=httpx.MockTransport(handler),
    )
    try:
        report = client.analyze(_source())
    finally:
        client.close()
    payload = observed["payload"]
    assert isinstance(payload, dict)
    assert payload["tools"] == []
    assert payload["tool_choice"] == "none"
    assert payload["store"] is False
    assert payload["text"]["format"]["strict"] is True
    instructions = payload["instructions"]
    assert "never compare a current_signal_session detail count" in instructions
    assert "lifetime_snapshot total" in instructions
    assert "published_plans as the complete plan list" in instructions
    assert "paper_performance as deterministic arithmetic" in instructions
    assert "decision_diagnostics is the immutable feature snapshot" in instructions
    assert "email reader needs decisions and changes" in instructions
    assert "not an audit" in instructions
    assert "notable_candidate_evaluations" in instructions
    assert report.response_id == "resp_advisor"
    assert report.sample_sufficient_for_strategy_change is False


def test_ps_050_rejected_candidate_retains_deterministic_diagnostics() -> None:
    diagnostics = {
        "sma50": Decimal("101.25"),
        "sma200": Decimal("99.50"),
        "pullback_depth": Decimal("0.104"),
        "universe": {
            "bucket": "core_technology",
            "median_dollar_volume_20": Decimal("500000000"),
        },
    }
    fact = _candidate_fact(
        {
            "symbol": "EXAMPLE",
            "status": "REJECTED",
            "rejection_reasons": ["PULLBACK_DEPTH_OUT_OF_RANGE"],
            "decision_snapshot": {
                "effective_regime": "GREEN",
                "candidate": None,
                "features": diagnostics,
            },
        }
    )

    assert fact == {
        "symbol": "EXAMPLE",
        "deterministic_status": "REJECTED",
        "effective_regime": "GREEN",
        "candidate": None,
        "decision_diagnostics": {
            "pullback_depth": "0.104",
            "sma200": "99.50",
            "sma50": "101.25",
            "universe": {
                "bucket": "core_technology",
                "median_dollar_volume_20": "500000000",
            },
        },
        "rejection_reasons": ["PULLBACK_DEPTH_OUT_OF_RANGE"],
    }
    assert diagnostics["pullback_depth"] == Decimal("0.104")


def test_ps_050_candidate_fact_rejects_missing_or_malformed_diagnostics() -> None:
    for snapshot in ({"candidate": None}, {"candidate": None, "features": []}):
        try:
            _candidate_fact(
                {
                    "symbol": "EXAMPLE",
                    "status": "REJECTED",
                    "rejection_reasons": ["NO_SETUP"],
                    "decision_snapshot": snapshot,
                }
            )
        except AdvisorError as error:
            assert "decision diagnostics" in str(error)
        else:
            raise AssertionError("Advisor must fail closed without diagnostic evidence")


def test_daily_report_focus_keeps_actions_and_bounds_rejected_detail() -> None:
    candidates: list[dict[str, object]] = [
        {
            "symbol": "ACCEPTED",
            "deterministic_status": "ACCEPTED",
            "rejection_reasons": [],
        },
        *[
            {
                "symbol": f"CAP{index}",
                "deterministic_status": "CAPACITY_SKIPPED",
                "rejection_reasons": [],
            }
            for index in range(8)
        ],
        *[
            {
                "symbol": f"REJ{index:02d}",
                "deterministic_status": "REJECTED",
                "rejection_reasons": ["A"] * (1 + (index % 3)),
            }
            for index in range(12)
        ],
    ]

    selected = _select_notable_candidates(candidates)

    assert selected[0]["symbol"] == "ACCEPTED"
    assert sum(item["deterministic_status"] == "CAPACITY_SKIPPED" for item in selected) == 6
    rejected = [item for item in selected if item["deterministic_status"] == "REJECTED"]
    assert len(rejected) == 6
    assert all(len(item["rejection_reasons"]) <= 2 for item in rejected)


def test_openai_advisor_cannot_widen_deterministic_sample_gate() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "resp_bad",
                "model": "gpt-5.6-sol",
                "status": "completed",
                "output_text": json.dumps(_report_json(sufficient=True)),
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    client = OpenAIAdvisorClient(
        "unused",
        model="gpt-5.6-sol",
        reasoning_effort="medium",
        max_output_tokens=2000,
        base_url="https://api.openai.com/v1",
        transport=httpx.MockTransport(handler),
    )
    try:
        try:
            client.analyze(_source(sufficient=False))
        except Exception as error:
            assert "sample sufficiency" in str(error)
        else:
            raise AssertionError("Advisor must not widen the deterministic sample gate")
    finally:
        client.close()


class _Repository:
    def __init__(self, source: AdvisorInput | None, created: bool = True) -> None:
        self.source = source
        self.created = created
        self.persisted = False

    def next_input(self, *, model: str, prompt_version: str) -> AdvisorInput | None:
        del model, prompt_version
        return self.source

    def persist(self, **_: object) -> bool:
        self.persisted = True
        return self.created


class _Client:
    def analyze(self, source: AdvisorInput) -> AdvisorReport:
        return AdvisorReport(
            schema_version="1.0",
            signal_session=source.signal_session.isoformat(),
            as_of="2026-09-03T20:00:00Z",
            executive_summary="Summary",
            paper_activity_summary="No fills",
            candidate_notes=(CandidateNote("VGT", "ACCEPTED", "Observed", ()),),
            strategy_observations=(),
            risk_observations=(),
            data_quality_observations=(),
            next_review_actions=(),
            sample_sufficient_for_strategy_change=False,
            strategy_change_rationale="Insufficient sample",
            response_id="resp",
            model="gpt-5.6-sol",
            input_tokens=10,
            output_tokens=20,
        )

    def close(self) -> None:
        return None


class _FailingClient:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def analyze(self, source: AdvisorInput) -> AdvisorReport:
        del source
        raise self.error

    def close(self) -> None:
        return None


def test_cycle_is_idempotent_and_sanitizes_failures() -> None:
    repository = _Repository(_source())
    complete = run_advisor_cycle(
        settings=_settings(), repository=repository, client=_Client(), now=NOW
    )
    assert complete.status == "COMPLETE"
    assert complete.report_created is True
    assert repository.persisted is True

    idle = run_advisor_cycle(
        settings=_settings(), repository=_Repository(None), client=_Client(), now=NOW
    )
    assert idle.status == "IDLE"
    assert idle.reason_codes == ("NO_UNANALYZED_SESSION",)

    token_limited = run_advisor_cycle(
        settings=_settings(),
        repository=_Repository(_source()),
        client=_FailingClient(
            AdvisorError("OpenAI advisor response exceeded its output-token limit.")
        ),
        now=NOW,
    )
    assert token_limited.status == "FAILED_CLOSED"
    assert token_limited.reason_codes == ("ADVISOR_RESPONSE_TOKEN_LIMIT",)

    unknown = run_advisor_cycle(
        settings=_settings(),
        repository=_Repository(_source()),
        client=_FailingClient(RuntimeError("sensitive internal detail")),
        now=NOW,
    )
    assert unknown.reason_codes == ("ADVISOR_CYCLE_FAILED",)


def test_paper_performance_facts_deduplicate_lifecycle_and_fail_closed() -> None:
    complete_plan = uuid.uuid4()
    incomplete_plan = uuid.uuid4()
    nonexecuted_plan = uuid.uuid4()
    closed_at = datetime(2026, 9, 4, 20, tzinfo=UTC)

    def row(
        plan_id: uuid.UUID,
        *,
        fill_id: uuid.UUID | None,
        purpose: str | None,
        quantity: str | None,
        price: str | None,
        executed_at: datetime | None,
    ) -> dict[str, object]:
        return {
            "trade_plan_id": plan_id,
            "symbol": "VGT",
            "signal_session": date(2026, 9, 3),
            "initial_stop": Decimal("95"),
            "lifecycle_closed_at": closed_at,
            "fill_id": fill_id,
            "broker": "ALPACA_PAPER" if fill_id else None,
            "quantity": Decimal(quantity) if quantity else None,
            "price": Decimal(price) if price else None,
            "executed_at": executed_at,
            "purpose": purpose,
        }

    facts = _paper_performance_facts(
        [
            row(
                complete_plan,
                fill_id=uuid.uuid4(),
                purpose="ENTRY",
                quantity="2",
                price="100",
                executed_at=closed_at.replace(hour=14),
            ),
            row(
                complete_plan,
                fill_id=uuid.uuid4(),
                purpose="EXIT_SUBMIT_MARKET_SELL",
                quantity="2",
                price="106",
                executed_at=closed_at.replace(hour=19),
            ),
            row(
                incomplete_plan,
                fill_id=uuid.uuid4(),
                purpose="ENTRY",
                quantity="1",
                price="100",
                executed_at=closed_at.replace(hour=15),
            ),
            row(
                nonexecuted_plan,
                fill_id=None,
                purpose=None,
                quantity=None,
                price=None,
                executed_at=None,
            ),
        ]
    )

    assert facts["closed_plan_lifecycles"] == 3
    assert facts["complete_closed_trades"] == 1
    assert facts["incomplete_executed_trade_count"] == 1
    assert facts["non_executed_closed_plan_count"] == 1
    assert facts["gross_realized_pnl"] == "12.00000000"
    assert facts["average_realized_r_multiple"] == "1.200000000000"
    assert facts["incomplete_executed_trades"][0]["reason_codes"] == [
        "PAPER_PERFORMANCE_NO_EXIT_FILLS"
    ]
