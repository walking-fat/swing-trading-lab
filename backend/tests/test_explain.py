"""W-20 read-only explain command: the tool loop, the fence and each tool. No network."""
from __future__ import annotations

import io
import json
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest

from scripts import explain as cli
from swing_trading_assistant import execution_evidence as ee
from swing_trading_assistant import explain as ex
from swing_trading_assistant.config import Settings
from swing_trading_assistant.llm.anthropic_client import FALLBACK_BETA
from swing_trading_assistant.llm.tool_loop import LoopLimits
from tests.test_execution_evidence import _fixture, _plan

NOW = datetime(2026, 11, 20, 22, 0, tzinfo=UTC)  # Friday 14:00 PT
SECRET = "fake-anthropic-key-NOT-REAL-xyz"
DB_SECRET = "postgresql+psycopg://swing:db-PASSWORD-xyz@dbhost.internal:5432/swing"
ENV = {
    "LLM_PROVIDER": "anthropic",
    "ANTHROPIC_API_KEY": SECRET,
    "OPENAI_RESEARCH_ENABLED": "true",
    "ADVISOR_EFFORT": "high",
    "DATABASE_URL": DB_SECRET,
    "OPENAI_API_KEY": "sk-openai-SECRET-abc",
    "MODEL_PRICE_TABLE_JSON": json.dumps({"claude-opus-5-5": {
        "input_usd_per_million": "4.00", "output_usd_per_million": "20.00",
        "as_of": "2026-11-01"}}),
}


# --- fakes ---


def _usage(input_tokens: int = 1000, output_tokens: int = 200) -> SimpleNamespace:
    return SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                           cache_read_input_tokens=0, cache_creation_input_tokens=0)


def _tool_use(name: str, payload: Any, block_id: str = "toolu_1") -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=block_id, name=name, input=payload)


def _message(stop_reason: str, content: Any, *, model: str = "claude-opus-5-5",
             usage: Any = None, stop_details: Any = None) -> SimpleNamespace:
    return SimpleNamespace(id="msg", model=model, stop_reason=stop_reason, content=content,
                           usage=usage or _usage(), stop_details=stop_details)


def _thinking() -> SimpleNamespace:
    return SimpleNamespace(type="thinking", thinking="", signature="sig")


def _answer(text: str = "We sold TMO on its day-10 time exit.") -> SimpleNamespace:
    return _message("end_turn", [_thinking(), SimpleNamespace(type="text", text=text)])


class _Unreadable:
    def __iter__(self) -> Any:
        raise AssertionError("content read before stop_reason was checked")


class FakeMessages:
    def __init__(self, responses: list[Any] | Callable[[int], Any]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        # Snapshot the message list: the loop appends to it after the call.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        if callable(self.responses):
            result = self.responses(len(self.calls))
        else:
            result = self.responses[len(self.calls) - 1]
        if isinstance(result, Exception):
            raise result
        return result


class FakeSDK:
    def __init__(self, responses: list[Any] | Callable[[int], Any]) -> None:
        self.messages = FakeMessages(responses)
        self.beta = SimpleNamespace(messages=self.messages)


class FakeExecutor:
    """Stands in for the read-only transaction; records every tool run."""

    def __init__(self, runner: Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]
                 | None = None) -> None:
        self.runner = runner or (lambda sql, params: [])
        self.runs = 0

    def __call__(self, work: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        self.runs += 1
        return work(self.runner)


def _run(responses: Any, *, argv: list[str] | None = None, env: Mapping[str, str] = ENV,
         executor: FakeExecutor | None = None, limits: LoopLimits | None = None,
         ) -> tuple[int, str, FakeSDK, FakeExecutor]:
    sdk = FakeSDK(responses)
    executor = executor or FakeExecutor()
    out = io.StringIO()
    code = cli.main(argv or ["--question", "Why did we sell TMO?"], env=env, sdk_client=sdk,
                    executor=executor, now=NOW, out=out, limits=limits)
    return code, out.getvalue(), sdk, executor


def _position_row(symbol: str = "AAPL") -> dict[str, Any]:
    return {
        "symbol": symbol, "signal_session": date(2026, 11, 10), "strategy_version": "v3",
        "entry_quantity": Decimal("10"), "exit_quantity": Decimal("0"),
        "entry_cost": Decimal("2000"), "entered_at": datetime(2026, 11, 12, 15, tzinfo=UTC),
        "initial_stop": Decimal("190"), "exit_policy": "conditional-hold-v1",
        "sizing_version": "champion-paper-research-15-v2", "exit_phase": "INITIAL_PROTECTION",
        "exit_state_at": datetime(2026, 11, 20, 15, tzinfo=UTC), "current_stop": "190",
        "first_target": "215.00", "first_reduction_filled": "0", "holding_day": 7,
        "current_price": Decimal("205"), "price_observed_at": datetime(2026, 11, 20, 20,
                                                                        tzinfo=UTC),
    }


def _sql_runner(mapping: Mapping[str, list[dict[str, Any]]]) -> Callable[..., Any]:
    def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        assert sql.lstrip().upper().startswith(("SELECT", "WITH"))
        return [dict(row) for row in mapping.get(sql, [])]
    return run


# --- the loop ---


def test_two_step_conversation_answers_with_code_built_sources():
    executor = FakeExecutor(_sql_runner({ex.OPEN_POSITIONS_SQL: [_position_row()]}))
    responses = [_message("tool_use", [_thinking(), _tool_use("open_positions", {})]),
                 _answer("We hold AAPL.")]
    code, output, sdk, executor = _run(responses, executor=executor)
    assert code == 0
    assert output.startswith("We hold AAPL.")
    assert "Sources\n  1. open_positions {} -> 1 rows" in output
    assert "Model claude-opus-5-5 | 2 turn(s) | tokens in 2,000" in output
    assert "cost $0.0160 (estimate)" in output  # 2000 in x $4/M + 400 out x $20/M
    first, second = sdk.messages.calls
    assert len(first["messages"]) == 1
    user, assistant, results = second["messages"]
    # The assistant's content goes back unchanged, thinking block included.
    assert assistant == {"role": "assistant", "content": responses[0].content}
    assert results["role"] == "user"
    assert [item["type"] for item in results["content"]] == ["tool_result"]
    assert results["content"][0]["tool_use_id"] == "toolu_1"
    assert "is_error" not in results["content"][0]
    payload = json.loads(results["content"][0]["content"])
    assert payload["positions"][0]["symbol"] == "AAPL"
    assert payload["positions"][0]["open_r_at_last_price"] == "0.50"
    assert payload["positions"][0]["entered_at"] == "2026-11-12T07:00-08:00"  # Pacific
    assert "Friday, November 20, 2026" in user["content"]
    assert executor.runs == 1


def test_parallel_tool_calls_answered_in_one_user_message():
    responses = [
        _message("tool_use", [_thinking(), _tool_use("strategy_status", {}, "toolu_a"),
                              _tool_use("system_status", {}, "toolu_b")]),
        _answer(),
    ]
    code, output, sdk, executor = _run(responses)
    assert code == 0
    results = sdk.messages.calls[1]["messages"][-1]
    assert results["role"] == "user"
    assert [item["tool_use_id"] for item in results["content"]] == ["toolu_a", "toolu_b"]
    assert executor.runs == 2
    assert "1. strategy_status {}" in output and "2. system_status {}" in output


@pytest.mark.parametrize("block", [
    _tool_use("run_sql", {"sql": "DELETE FROM trade_plans"}),
    _tool_use("daily_bars", {"symbol": "tmo; drop", "start_date": "2026-11-01",
                             "end_date": "2026-11-05"}),
    _tool_use("open_positions", {"table": "trade_plans"}),
    _tool_use("plans_in_range", "not an object"),
])
def test_unknown_tool_or_invalid_input_returns_error_and_runs_nothing(block):
    code, output, sdk, executor = _run([_message("tool_use", [block]), _answer()])
    assert code == 0
    assert executor.runs == 0
    result = sdk.messages.calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert json.loads(result["content"])["error"] in {
        "UNKNOWN_TOOL", "INVALID_SYMBOL", "INVALID_INPUT"}
    assert "(no tool was run)" in output and "Not run (1)" in output


def test_string_input_is_parsed_as_json_not_matched():
    block = _tool_use("daily_bars", json.dumps({"symbol": "TMO", "start_date": "2026-11-02",
                                                "end_date": "2026-11-06"}))
    code, output, _sdk, executor = _run([_message("tool_use", [block]), _answer()])
    assert code == 0 and executor.runs == 1
    assert 'daily_bars {"end_date": "2026-11-06", "start_date": "2026-11-02", ' \
           '"symbol": "TMO"} -> 0 rows' in output


def test_turn_limit_stops_with_a_clear_message():
    looping = _message("tool_use", [SimpleNamespace(type="text", text="Checking."),
                                    _tool_use("system_status", {})])
    code, output, sdk, _executor = _run(lambda _n: looping)
    assert code == 4
    assert len(sdk.messages.calls) == 8
    assert output.startswith("Stopped: the 8-turn limit was reached")
    assert "Checking." in output and "8. system_status {}" in output


def test_output_token_limit_stops_the_run():
    heavy = _message("tool_use", [_tool_use("system_status", {})],
                     usage=_usage(output_tokens=9000))
    code, output, sdk, _ = _run(lambda _n: heavy)
    assert code == 4
    assert "per-run output-token limit" in output
    # 9k, 18k, 27k used: the third turn gets the 6k left; then less than 2k is left.
    assert [call["max_tokens"] for call in sdk.messages.calls] == [8000, 8000, 6000]


def test_input_token_guard_stops_the_run():
    heavy = _message("tool_use", [_tool_use("system_status", {})],
                     usage=_usage(input_tokens=250_000))
    code, output, sdk, executor = _run([heavy])
    assert code == 4 and "input-token limit" in output
    assert executor.runs == 0 and len(sdk.messages.calls) == 1


def test_oversized_tool_result_is_replaced_by_an_error():
    bars = [{"session_date": date(2026, 11, 2), "open": "1" * 2000}] * 20
    executor = FakeExecutor(_sql_runner({ex.DAILY_BARS_SQL: bars}))
    block = _tool_use("daily_bars", {"symbol": "TMO", "start_date": "2026-11-02",
                                     "end_date": "2026-11-20"})
    code, _output, sdk, _ = _run([_message("tool_use", [block]), _answer()], executor=executor)
    assert code == 0
    result = sdk.messages.calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert json.loads(result["content"])["error"] == "RESULT_TOO_LARGE"


def test_refusal_is_a_reported_failure_and_content_is_not_read():
    refusal = _message("refusal", _Unreadable(),
                       stop_details=SimpleNamespace(category="cyber"))
    code, output, _sdk, _ = _run([refusal])
    assert code == 3
    assert output.startswith("The model declined to answer (category cyber).")


def test_max_tokens_is_a_reported_limit():
    code, output, _sdk, _ = _run([_message("max_tokens", _Unreadable())])
    assert code == 4
    assert "output-token limit for one turn" in output


def test_end_turn_without_text_is_incomplete():
    code, _output, _sdk, _ = _run([_message("end_turn", [_thinking()])])
    assert code == 6


def test_provider_error_maps_and_exits_nonzero():
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    error = anthropic.APIConnectionError(request=request)
    code, output, _sdk, _ = _run([error])
    assert code == 5
    assert output.startswith("Provider error: Anthropic connection failed.")


def test_fallback_answer_counts_only_the_served_model_text():
    fallback = _message("end_turn", [
        SimpleNamespace(type="text", text="draft from the first model"),
        SimpleNamespace(type="fallback"),
        SimpleNamespace(type="text", text="Answer from the fallback model."),
    ], model="claude-opus-4-8")
    code, output, _sdk, _ = _run([fallback])
    assert code == 0
    assert output.startswith("Answer from the fallback model.")
    assert "draft" not in output
    assert "Model claude-opus-4-8" in output


def test_openai_provider_is_refused_before_any_call():
    sdk = FakeSDK([])
    out = io.StringIO()
    code = cli.main(["--question", "x"], env={**ENV, "LLM_PROVIDER": "openai"},
                    sdk_client=sdk, executor=FakeExecutor(), now=NOW, out=out)
    assert code == 2
    assert "supports only LLM_PROVIDER=anthropic" in out.getvalue()
    assert sdk.messages.calls == []


def test_model_call_gate_and_missing_key_are_configuration_errors():
    out = io.StringIO()
    assert cli.main(["--question", "x"], env={**ENV, "OPENAI_RESEARCH_ENABLED": "false"},
                    executor=FakeExecutor(), now=NOW, out=out) == 2
    assert "Model calls are disabled" in out.getvalue()
    env = {key: value for key, value in ENV.items() if key != "ANTHROPIC_API_KEY"}
    assert cli.main(["--question", "x"], env=env, executor=FakeExecutor(), now=NOW,
                    out=io.StringIO()) == 2


def test_request_params_are_strict_auto_and_from_settings():
    responses = [_message("tool_use", [_tool_use("strategy_status", {})]), _answer()]
    _code, _output, sdk, _ = _run(responses, env={**ENV, "ADVISOR_MODEL": "claude-opus-5-5"})
    settings = Settings.from_env(ENV)
    route = settings.llm_route("advisor")
    assert route is not None
    for call in sdk.messages.calls:
        assert call["model"] == route.model == "claude-opus-5-5"
        assert call["output_config"] == {"effort": "high"}
        assert call["thinking"] == {"type": "adaptive"}
        assert call["tool_choice"] == {"type": "auto"}
        assert call["fallbacks"] == "default"
        assert call["betas"] == [FALLBACK_BETA]
        assert call["timeout"] == 180
        assert call["max_tokens"] <= 8000
        assert call["system"] == ex.SYSTEM_PROMPT
        for forbidden in ("temperature", "top_p", "top_k", "budget_tokens"):
            assert forbidden not in call
            assert forbidden not in json.dumps(call["thinking"])
        names = [tool["name"] for tool in call["tools"]]
        assert names == [tool.name for tool in ex.TOOLS]
        assert 7 <= len(names) <= 9
        for tool in call["tools"]:
            assert tool["strict"] is True
            schema = tool["input_schema"]
            assert schema["type"] == "object"
            assert schema["additionalProperties"] is False
            assert sorted(schema["required"]) == sorted(schema["properties"])


def test_default_effort_comes_from_the_provider_default():
    env = {key: value for key, value in ENV.items() if key != "ADVISOR_EFFORT"}
    _code, _output, sdk, _ = _run([_answer()], env=env)
    assert sdk.messages.calls[0]["output_config"] == {"effort": "medium"}


def test_json_output_carries_the_same_facts():
    responses = [_message("tool_use", [_tool_use("strategy_status", {})]), _answer("Frozen.")]
    code, output, _sdk, _ = _run(responses, argv=["--question", "Why frozen?", "--json"])
    assert code == 0
    document = json.loads(output)
    assert document["status"] == "ANSWERED"
    assert document["answer"] == "Frozen."
    assert document["sources"] == [{"tool": "strategy_status", "arguments": {},
                                    "result": "OK", "rows": 0, "truncated": False}]
    assert document["models_served"] == ["claude-opus-5-5"]
    assert document["usage"]["input_tokens"] == 2000
    assert document["cost_usd"] is not None


def test_question_must_be_short_and_non_empty():
    with pytest.raises(SystemExit):
        cli.main(["--question", "   "], env=ENV, executor=FakeExecutor(), now=NOW,
                 out=io.StringIO())
    with pytest.raises(SystemExit):
        cli.main(["--question", "x" * 1001], env=ENV, executor=FakeExecutor(), now=NOW,
                 out=io.StringIO())


def test_query_failure_is_an_error_result_without_details():
    def boom(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError(f"connection to {DB_SECRET} failed")

    responses = [_message("tool_use", [_tool_use("system_status", {})]), _answer()]
    _code, output, sdk, _ = _run(responses, executor=FakeExecutor(boom))
    result = sdk.messages.calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert json.loads(result["content"]) == {"error": "QUERY_FAILED",
                                             "detail": "The query failed (RuntimeError)."}
    assert "db-PASSWORD" not in json.dumps(sdk.messages.calls[1]["messages"], default=str)
    assert "Not run (1): system_status: QUERY_FAILED" in output


# --- validation and caps ---


CTX = ex.ToolContext(now=NOW)


@pytest.mark.parametrize(("raw", "code"), [
    ({"start_date": "2026-11-01"}, "INVALID_INPUT"),
    ({"start_date": "2026-11-01", "end_date": "2026-11-02", "x": 1}, "INVALID_INPUT"),
    ({"start_date": "11/01/2026", "end_date": "2026-11-02"}, "INVALID_DATE"),
    ({"start_date": "2026-02-30", "end_date": "2026-03-02"}, "INVALID_DATE"),
    ({"start_date": "2026-11-05", "end_date": "2026-11-01"}, "INVALID_RANGE"),
    ({"start_date": "2026-08-01", "end_date": "2026-10-30"}, "RANGE_TOO_LONG"),
    ({"start_date": 20261101, "end_date": "2026-11-02"}, "INVALID_DATE"),
])
def test_range_validation(raw, code):
    with pytest.raises(ex.ToolInputError) as error:
        ex._range_args(raw)
    assert error.value.code == code


def test_range_accepts_exactly_ninety_days():
    args = ex._range_args({"start_date": "2026-08-23", "end_date": "2026-11-20"})
    assert (args["end_date"] - args["start_date"]).days + 1 == 90


@pytest.mark.parametrize("symbol", ["tmo", "TMO1", "", "TOOLONGXX", "TM O", "BRK-B", 5, None])
def test_symbol_validation(symbol):
    with pytest.raises(ex.ToolInputError):
        ex._detail_args({"symbol": symbol, "lookback_days": 30})


@pytest.mark.parametrize("days", [0, 91, -1, True, 1.5, "30"])
def test_lookback_validation(days):
    with pytest.raises(ex.ToolInputError):
        ex._detail_args({"symbol": "TMO", "lookback_days": days})


def test_trade_detail_lookback_is_described_as_publication_dates():
    # W-31: on 2026-11-23 the model asked for 5 days about positions entered 11-10/11-11.
    tool = ex.TOOLS_BY_NAME["trade_detail"]
    lookback = tool.schema["properties"]["lookback_days"]["description"]
    for text in (tool.description, lookback):
        assert "published" in text
        assert "not by entry or exit date" in text


def test_bar_range_is_short():
    assert ex._bar_args({"symbol": "BRK.B", "start_date": "2026-10-21",
                         "end_date": "2026-11-20"})["symbol"] == "BRK.B"
    with pytest.raises(ex.ToolInputError, match="31"):
        ex._bar_args({"symbol": "TMO", "start_date": "2026-10-01", "end_date": "2026-11-20"})


def test_no_input_tools_reject_any_input():
    with pytest.raises(ex.ToolInputError):
        ex._no_args({"symbol": "TMO"})
    assert ex._no_args({}) == {}


def test_row_caps_set_truncated():
    bars = [{"session_date": date(2026, 10, 1) + timedelta(days=i), "close": "1"}
            for i in range(ex.MAX_ROWS + 1)]
    data = ex.daily_bars(_sql_runner({ex.DAILY_BARS_SQL: bars}),
                         {"symbol": "TMO", "start_date": date(2026, 10, 1),
                          "end_date": date(2026, 10, 31)}, CTX)
    assert data["row_count"] == ex.MAX_ROWS and data["truncated"] is True
    positions = ex.open_positions(
        _sql_runner({ex.OPEN_POSITIONS_SQL: [_position_row(f"S{i}") for i in range(51)]}),
        {}, CTX)
    assert positions["row_count"] == 50 and positions["truncated"] is True


# --- the tools on fixture rows ---


def _plan_runner(data: Mapping[str, list[dict[str, Any]]], extra: Mapping[str, Any] = {},
                 ) -> Callable[..., Any]:
    keys = {ee.PLANS_SQL: "plans", ee.BUCKETS_SQL: "buckets", ee.FILLS_SQL: "fills",
            ee.COMMAND_KINDS_SQL: "kinds"}

    def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        assert sql is not ee.TRADED_PLAN_BARS_SQL, "no daily bar read"
        if sql in keys:
            return [dict(row) for row in data[keys[sql]]]
        return [dict(row) for row in extra.get(sql, [])]
    return run


OLD_CTX = ex.ToolContext(now=datetime(2026, 10, 20, tzinfo=UTC))


def test_plans_in_range_reports_outcomes_and_reasons():
    data = ex.plans_in_range(_plan_runner(_fixture()),
                             {"start_date": date(2026, 9, 28), "end_date": date(2026, 9, 30)},
                             OLD_CTX)
    by_symbol = {plan["symbol"]: plan for plan in data["plans"]}
    assert data["outcome_counts"] == {"FILLED_CLOSED": 2, "FILLED_OPEN": 1,
                                      "CANCELLED_BEFORE_SUBMISSION": 1, "CLAIM_BLOCKED": 2,
                                      "NEVER_TRIGGERED": 1, "EXPIRED": 1}
    assert "III" not in by_symbol  # signal session 10-02 is outside the range
    assert by_symbol["DDD"]["reason_codes"] == ["MAXIMUM_ENTRY_EXCEEDED"]
    assert by_symbol["EEE"]["claim_block_reason_codes"] == [
        "PLAN_CONTEXT_GATES_BLOCKED", "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT"]
    assert data["truncated"] is False


def test_closed_trades_by_exit_date_with_totals():
    data = ex.closed_trades(_plan_runner(_fixture()),
                            {"start_date": date(2026, 9, 30), "end_date": date(2026, 10, 15)},
                            OLD_CTX)
    trades = {trade["symbol"]: trade for trade in data["trades"]}
    assert set(trades) == {"AAA", "BBB"}
    assert trades["AAA"]["exit_reason"] == "TIME_EXIT"
    assert trades["AAA"]["realized_r"] == Decimal("0.31")
    assert trades["AAA"]["realized_dollars"] == Decimal("16.00")
    assert trades["BBB"]["realized_dollars"] == Decimal("-48.00")
    assert data["totals"]["closed_trades"] == 2
    assert data["totals"]["winners"] == 1 and data["totals"]["losers"] == 1
    only_aaa = ex.closed_trades(_plan_runner(_fixture()),
                                {"start_date": date(2026, 10, 12),
                                 "end_date": date(2026, 10, 12)}, OLD_CTX)
    assert [trade["symbol"] for trade in only_aaa["trades"]] == ["AAA"]


def test_trade_detail_one_symbol_with_exit_timeline():
    extra = {
        ex.PLAN_META_SQL: [{"plan_id": "plan-AAA", "planned_risk": "52", "pivot_session":
                            date(2026, 9, 25), "maximum_notional": "1010", "atr14": "2"}],
        ex.EXIT_COMMANDS_SQL: [{"plan_id": "plan-AAA", "kind": "TIME_EXIT", "quantity": 10,
                                "created_at": datetime(2026, 10, 12, 19, 45, tzinfo=UTC),
                                "stop_price": None}],
        ex.EXIT_PHASES_SQL: [{"plan_id": "plan-AAA", "phase": "FULL_EXIT_PENDING",
                              "occurred_at": datetime(2026, 10, 12, 19, 45, tzinfo=UTC),
                              "discrepancy_codes": "[]", "hold_day": None,
                              "time_exit_due": None}],
    }
    data = ex.trade_detail(_plan_runner(_fixture(), extra),
                           {"symbol": "AAA", "lookback_days": 30}, OLD_CTX)
    assert data["row_count"] == 1
    plan = data["plans"][0]
    assert plan["exit_reason"] == "TIME_EXIT"
    assert plan["exit_commands"][0]["kind"] == "TIME_EXIT"
    assert plan["exit_phase_changes"][0]["phase"] == "FULL_EXIT_PENDING"
    assert plan["planned_risk_dollars"] == Decimal("52")
    assert ex.trade_detail(_plan_runner(_fixture(), extra),
                           {"symbol": "ZZZ", "lookback_days": 30}, OLD_CTX)["plans"] == []


def test_trade_detail_caps_plans_per_symbol():
    plans = [_plan("TMO", state="CLOSED", signal=date(2026, 9, 20) + timedelta(days=i),
                   has_intent=True, closed_at="2026-10-12T19:46:00") for i in range(7)]
    for index, plan in enumerate(plans):
        plan["plan_id"] = f"plan-TMO-{index}"
    data = {"plans": plans, "buckets": [], "fills": [], "kinds": []}
    result = ex.trade_detail(_plan_runner(data), {"symbol": "TMO", "lookback_days": 90},
                             OLD_CTX)
    assert result["row_count"] == ex.MAX_DETAIL_PLANS and result["truncated"] is True
    assert result["total_plans"] == 7


def test_strategy_status_reads_frozen_and_guard_metrics():
    rows = {
        ex.ACTIVATIONS_SQL: [{"action": "FROZEN", "version": "research-conditional-hold-v1",
                              "strategy_id": "champion", "prior_version": "1.3.0",
                              "reason_codes": '["PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED"]',
                              "paper_authority": False,
                              "occurred_at": datetime(2026, 11, 20, 15, tzinfo=UTC)}],
        ex.ASSESSMENTS_SQL: [{"version": "research-conditional-hold-v1", "status": "ROLLBACK",
                              "reason_codes": ["X"], "metrics": {"closed_trades": 20},
                              "evidence_cutoff": NOW, "complete": True, "created_at": NOW}],
    }
    data = ex.strategy_status(_sql_runner(rows), {}, CTX)
    assert data["frozen"] is True
    assert data["current"]["reason_codes"] == ["PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED"]
    assert data["latest_runtime_assessments"][0]["metrics"] == {"closed_trades": 20}
    assert data["runtime_guard_limits"]["freeze_after_consecutive_losses"] == 5
    assert ex.strategy_status(_sql_runner({}), {}, CTX)["frozen"] is None


def test_signal_loss_reads_the_stored_rollup():
    row = {key: 1 for key in ex.SIGNAL_LOSS_COUNTS}
    row.update(signal_session=date(2026, 11, 10), as_of=NOW,
               claim_block_reasons='{"SAME_SYMBOL_ACTIVE_PLAN": 1}', cancel_other_reasons={},
               plan_check_stale_while_eligible=0, slowest_claim_seconds=Decimal("97.0"),
               longest_unclaimed_eligible_seconds=None,
               plans=[{"symbol": "TMO", "category": "FILLED_CLOSED", "terminal_reason": None,
                       "claim_block_reason_codes": [], "time_to_claim_seconds": "97.0",
                       "plan_id": "hidden"}])
    data = ex.signal_loss(_sql_runner({ex.SIGNAL_LOSS_SQL: [row, row]}),
                          {"start_date": date(2026, 11, 1), "end_date": date(2026, 11, 20)},
                          CTX)
    assert data["totals"]["plans_published"] == 2
    assert data["sessions"][0]["claim_block_reasons"] == {"SAME_SYMBOL_ACTIVE_PLAN": 1}
    assert data["plans"][0] == {"signal_session": date(2026, 11, 10), "symbol": "TMO",
                                "outcome": "FILLED_CLOSED", "outcome_reason": None,
                                "claim_block_reason_codes": [],
                                "time_to_claim_seconds": "97.0"}


def test_scorecard_summary_runs_on_the_scorecard_reader():
    data = ex.scorecard_summary(_sql_runner({}), {}, CTX)
    assert data["windows"] == []
    assert len(data["safety_flags"]) == 4
    assert data["paper_minus_qqq_points"] == {"since_start": None, "month_to_date": None}


def test_system_status_reports_database_activity_only():
    rows = {ex.PLANNER_SQL: [{"outcome": "IDLE_FROZEN", "updated_at": NOW}],
            ex.ACCOUNT_SQL: [{"broker_observed_at": NOW, "equity": Decimal("100000"),
                              "trading_blocked": False}]}
    data = ex.system_status(_sql_runner(rows), {}, CTX)
    assert data["planner"][0]["outcome"] == "IDLE_FROZEN"
    assert data["paper_account"]["equity"] == Decimal("100000")
    assert "not visible" in data["note"]


def test_no_tool_result_contains_a_settings_or_environment_value(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    settings = Settings.from_env(ENV)
    secrets = [value for value in (settings.anthropic_api_key, settings.openai_api_key,
                                   settings.database_url, *ENV.values())
               if isinstance(value, str) and len(value) > 8]
    fixture = _fixture()
    extra = {ex.OPEN_POSITIONS_SQL: [_position_row()],
             ex.DAILY_BARS_SQL: [{"session_date": date(2026, 11, 2), "close": "1"}]}
    executor = FakeExecutor(_plan_runner(fixture, extra))
    dispatch = ex.make_dispatcher(executor, ex.ToolContext(now=OLD_CTX.now,
                                                           dividend_source="massive"))
    inputs = {
        "open_positions": {}, "strategy_status": {}, "scorecard_summary": {},
        "system_status": {},
        "plans_in_range": {"start_date": "2026-09-28", "end_date": "2026-10-02"},
        "closed_trades": {"start_date": "2026-09-28", "end_date": "2026-10-15"},
        "signal_loss": {"start_date": "2026-09-28", "end_date": "2026-10-15"},
        "trade_detail": {"symbol": "AAA", "lookback_days": 30},
        "daily_bars": {"symbol": "AAA", "start_date": "2026-11-01", "end_date": "2026-11-05"},
    }
    assert set(inputs) == set(ex.TOOLS_BY_NAME)
    for name, raw in inputs.items():
        outcome = dispatch(name, raw)
        assert outcome.is_error is False, (name, outcome.content)
        for secret in secrets:
            assert secret not in outcome.content, (name, secret)
        assert "massive" not in outcome.content  # the dividend-source setting
    assert executor.runs == len(inputs)


def test_plain_renders_pacific_time_and_decimal_text():
    assert ex.plain(datetime(2026, 11, 20, 21, 0, tzinfo=UTC)) == "2026-11-20T13:00-08:00"
    assert ex.plain(Decimal("1E+2")) == "100"
    assert ex.plain({"a": (Decimal("0.50"), date(2026, 1, 2))}) == {"a": ["0.50", "2026-01-02"]}


def test_read_only_executor_sets_read_only_first_and_rolls_back():
    statements: list[str] = []

    class Session:
        def __enter__(self) -> Session:
            return self

        def __exit__(self, *args: object) -> None:
            statements.append("CLOSE")

        def execute(self, statement: Any, params: Any = None) -> Any:
            statements.append(str(statement))
            return SimpleNamespace(mappings=lambda: [{"x": 1}])

        def rollback(self) -> None:
            statements.append("ROLLBACK")

    execute = ex.read_only_executor(lambda: Session())  # type: ignore[arg-type,return-value]
    assert execute(lambda run: {"rows": run("SELECT 1", {})}) == {"rows": [{"x": 1}]}
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert statements[1].startswith("SET LOCAL statement_timeout")
    assert statements[-2:] == ["ROLLBACK", "CLOSE"]
    assert "default_transaction_read_only=on" in ex.READ_ONLY_CONNECT_ARGS["options"]


def test_limits_must_be_consistent():
    with pytest.raises(ValueError):
        LoopLimits(max_tokens_per_turn=30_000)


# --- review follow-up: provider error detail, fallback iterations, query-failure stop ---


def _status_error(body: Any, *, request_id: str | None = "req_011CTest") -> Exception:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages",
                             headers={"x-api-key": SECRET})
    headers = {} if request_id is None else {"request-id": request_id}
    response = httpx2.Response(400, request=request, headers=headers)
    return anthropic.BadRequestError("Error code: 400", response=response, body=body)


def test_provider_400_shows_api_message_and_request_id_in_text_and_json():
    body = {"type": "error", "error": {
        "type": "invalid_request_error",
        "message": "tools.0: strict is not supported " + "x" * 900}}
    code, output, _sdk, _ = _run([_status_error(body)])
    assert code == 5
    first = output.splitlines()[0]
    assert first.startswith("Provider error: Anthropic HTTP 400. API message: tools.0: strict")
    assert first.endswith("(request id req_011CTest)")
    assert SECRET not in output and "x-api-key" not in output
    code, output, _sdk, _ = _run([_status_error(body)], argv=["--question", "x", "--json"])
    detail = json.loads(output)["provider_error"]
    assert detail["http_status"] == 400 and detail["request_id"] == "req_011CTest"
    assert detail["error_type"] == "invalid_request_error"
    assert len(detail["api_message"]) == 500 and detail["api_message"].endswith("...")
    assert detail["error_class"] == "BadRequestError"
    assert SECRET not in output


def test_provider_error_without_body_or_request_id_still_prints_a_clear_line():
    code, output, _sdk, _ = _run([_status_error(None, request_id=None)])
    assert code == 5
    assert output.splitlines()[0] == ("Provider error: Anthropic HTTP 400. "
                                      "API message: Error code: 400")
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    code, output, _sdk, _ = _run([anthropic.APITimeoutError(request=request)],
                                 argv=["--question", "x", "--json"])
    document = json.loads(output)
    assert code == 5
    assert document["provider_error"]["http_status"] is None
    assert document["provider_error"]["request_id"] is None
    assert document["provider_error"]["api_message"].startswith("Request timed out")
    assert document["message"].startswith("Provider error: Anthropic request timed out.")


def _iteration(kind: str, model: str | None, input_tokens: int, output_tokens: int) -> Any:
    return SimpleNamespace(type=kind, model=model, input_tokens=input_tokens,
                           output_tokens=output_tokens, cache_read_input_tokens=0,
                           cache_creation_input_tokens=0)


def test_fallback_iterations_count_the_declined_attempt():
    usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0, iterations=[
                                _iteration("message", None, 1000, 50),
                                _iteration("fallback_message", "claude-opus-5-5", 1000, 200)])
    message = _message("end_turn", [SimpleNamespace(type="fallback"),
                                    SimpleNamespace(type="text", text="Answer.")], usage=usage)
    code, output, _sdk, _ = _run([message], argv=["--question", "x", "--json"])
    document = json.loads(output)
    assert code == 0
    assert document["usage"]["input_tokens"] == 2000
    assert document["usage"]["output_tokens"] == 250
    assert Decimal(document["cost_usd"]) == Decimal("0.013")  # 2000 x $4/M + 250 x $20/M


def test_iterations_without_a_fallback_keep_the_top_level_usage():
    usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0,
                            iterations=[_iteration("message", "claude-opus-5-5", 1000, 200)])
    answer = _message("end_turn", [SimpleNamespace(type="text", text="A.")], usage=usage)
    code, output, _sdk, _ = _run([answer], argv=["--question", "x", "--json"])
    document = json.loads(output)
    assert code == 0
    assert document["usage"] == {"input_tokens": 1000, "output_tokens": 200,
                                 "cache_read_input_tokens": 0}
    assert Decimal(document["cost_usd"]) == Decimal("0.008")


def test_two_query_failures_in_a_row_stop_the_run():
    def boom(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("down")

    responses = [_message("tool_use", [_tool_use("system_status", {}, "t1")]),
                 _message("tool_use", [_tool_use("strategy_status", {}, "t2"),
                                       _tool_use("open_positions", {}, "t3")]),
                 _answer()]
    executor = FakeExecutor(boom)
    code, output, sdk, _ = _run(responses, executor=executor)
    assert code == 7
    assert output.startswith("Stopped: two database queries in a row failed")
    assert len(sdk.messages.calls) == 2  # no third turn
    assert executor.runs == 2  # the third call ran nothing
    assert "open_positions: QUERY_SKIPPED" in output


def test_a_successful_query_resets_the_failure_count():
    calls = {"n": 0}

    def flaky(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("blip")
        return []

    dispatch = ex.make_dispatcher(FakeExecutor(flaky), CTX)
    bars = {"symbol": "TMO", "start_date": "2026-11-02", "end_date": "2026-11-06"}
    first, second = dispatch("daily_bars", bars), dispatch("daily_bars", bars)
    assert first.is_error and first.stop_run is None
    assert not second.is_error and second.stop_run is None
    rejected = dispatch("daily_bars", {"symbol": "bad"})
    assert rejected.is_error and rejected.stop_run is None


# --- W-30: statement timeouts are not an outage; how a freeze is lifted ---


def _statement_timeout() -> Exception:
    """What SQLAlchemy raises when PostgreSQL cancels on ``statement_timeout``."""
    from psycopg import errors as pg_errors
    from sqlalchemy.exc import OperationalError

    cause = pg_errors.QueryCanceled("canceling statement due to statement timeout")
    return OperationalError("SELECT secret_column FROM audit_events", {"x": DB_SECRET}, cause)


def test_statement_timeout_is_detected_through_the_sqlalchemy_wrapper():
    from psycopg import errors as pg_errors
    from sqlalchemy.exc import OperationalError

    error = _statement_timeout()
    assert ex.is_statement_timeout(error)
    chained = RuntimeError("outer")
    chained.__cause__ = error
    assert ex.is_statement_timeout(chained)
    assert not ex.is_statement_timeout(RuntimeError("down"))
    other = OperationalError("SELECT 1", {}, pg_errors.AdminShutdown("terminating"))
    assert not ex.is_statement_timeout(other)


def test_two_statement_timeouts_stop_with_took_too_long_not_unavailable():
    def slow(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        raise _statement_timeout()

    responses = [_message("tool_use", [_tool_use("trade_detail",
                                                 {"symbol": "TMO", "lookback_days": 30}, "t1")]),
                 _message("tool_use", [_tool_use("closed_trades",
                                                 {"start_date": "2026-11-01",
                                                  "end_date": "2026-11-20"}, "t2"),
                                       _tool_use("open_positions", {}, "t3")]),
                 _answer()]
    executor = FakeExecutor(slow)
    code, output, sdk, _ = _run(responses, executor=executor)
    assert code == 7
    assert output.startswith(ex.QUERY_TIMEOUT_STOP)
    assert "took too long" in output and "asking again usually works" in output
    assert "unavailable" not in output
    first = sdk.messages.calls[1]["messages"][-1]["content"][0]
    body = json.loads(first["content"])
    assert first["is_error"] is True and body["error"] == "QUERY_TIMED_OUT"
    assert "15-second" in body["detail"]
    assert "trade_detail: QUERY_TIMED_OUT" in output
    assert "open_positions: QUERY_SKIPPED" in output
    assert executor.runs == 2
    transcript = output + json.dumps(sdk.messages.calls[-1]["messages"], default=str)
    for leaked in ("secret_column", "SELECT", "db-PASSWORD", "statement timeout"):
        assert leaked not in transcript


def test_a_non_timeout_failure_in_the_streak_keeps_the_unavailable_stop():
    calls = {"n": 0}

    def mixed(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise _statement_timeout()
        raise RuntimeError("connection refused")

    dispatch = ex.make_dispatcher(FakeExecutor(mixed), CTX)
    first, second = dispatch("system_status", {}), dispatch("strategy_status", {})
    assert json.loads(first.content)["error"] == "QUERY_TIMED_OUT" and first.stop_run is None
    assert json.loads(second.content)["error"] == "QUERY_FAILED"
    assert second.stop_run == ex.QUERY_FAILURE_STOP
    skipped = dispatch("open_positions", {})
    assert skipped.stop_run == ex.QUERY_FAILURE_STOP
    assert json.loads(skipped.content)["detail"] == "Not run: the database is failing."


def test_a_success_resets_the_streak_kind():
    calls = {"n": 0}

    def flaky(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("blip")
        if calls["n"] in (3, 4):
            raise _statement_timeout()
        return []

    dispatch = ex.make_dispatcher(FakeExecutor(flaky), CTX)
    bars = {"symbol": "TMO", "start_date": "2026-11-02", "end_date": "2026-11-06"}
    outcomes = [dispatch("daily_bars", bars) for _ in range(5)]
    assert [json.loads(o.content).get("error") for o in outcomes] == [
        "QUERY_FAILED", None, "QUERY_TIMED_OUT", "QUERY_TIMED_OUT", "QUERY_SKIPPED"]
    assert [o.stop_run for o in outcomes] == [None, None, None, ex.QUERY_TIMEOUT_STOP,
                                              ex.QUERY_TIMEOUT_STOP]
    assert json.loads(outcomes[4].content)["detail"] == "Not run: earlier queries took too long."


def _activation(action: str, reason_codes: Any) -> dict[str, Any]:
    return {"action": action, "version": "research-conditional-hold-v1",
            "strategy_id": "champion", "prior_version": "1.3.0",
            "reason_codes": reason_codes, "paper_authority": action != "FROZEN",
            "occurred_at": datetime(2026, 11, 20, 15, tzinfo=UTC)}


def test_strategy_status_says_how_a_freeze_is_lifted_only_when_frozen():
    from swing_trading_assistant.strategy import paper_autopilot, promotion

    frozen = ex.strategy_status(_sql_runner({ex.ACTIVATIONS_SQL: [
        _activation("FROZEN", '["PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED"]'),
        _activation("EXPERIMENTAL", '["OWNER_AUTHORIZED_UNPROVEN_PAPER_RESEARCH"]')]}),
        {}, CTX)
    assert frozen["frozen"] is True
    assert frozen["frozen_note"] == ex.FROZEN_NOTE
    assert frozen["governor_reason_while_frozen"] == promotion.FROZEN_AWAITING_OWNER_REACTIVATION
    assert "owner explicitly re-activates" in frozen["frozen_note"]
    assert "No restart date is set" in frozen["frozen_note"]

    hard = ex.strategy_status(_sql_runner({ex.ACTIVATIONS_SQL: [
        _activation("FROZEN", json.dumps([paper_autopilot.HARD_FREEZE_REASON]))]}), {}, CTX)
    assert hard["frozen_note"] == ex.HARD_FREEZE_NOTE
    assert hard["governor_reason_while_frozen"] == paper_autopilot.HARD_FREEZE_REASON

    for rows in ([_activation("EXPERIMENTAL", '["OWNER_REACTIVATED_FROZEN_PAPER_RELEASE"]'),
                  _activation("FROZEN", '["X"]')], []):
        data = ex.strategy_status(_sql_runner({ex.ACTIVATIONS_SQL: rows}), {}, CTX)
        assert "frozen_note" not in data and "governor_reason_while_frozen" not in data


def test_freeze_notes_promise_nothing_and_advise_nothing():
    for note in (ex.FROZEN_NOTE, ex.HARD_FREEZE_NOTE):
        lowered = note.lower()
        assert not any(word in lowered for word in ("will be lifted", "soon", "buy", "sell",
                                                    "should", "recommend"))
        assert not any(char.isdigit() for char in note)
    assert ex.SYSTEM_PROMPT.count("frozen_note") == 1
