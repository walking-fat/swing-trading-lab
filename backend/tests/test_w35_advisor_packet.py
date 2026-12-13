"""W-35 Part B: the daily advisor packet stays under its input cap with many open positions.

No model API is called. Sizes are the prompt the advisor sends (system prompt,
schema and compacted facts) measured in UTF-8 bytes. The code has no token
estimator (the provider's own count is the paid gate), so these tests use a
conservative 3 bytes per token, and the 24-position case must also fit at a
pessimistic 2 bytes per token.
"""

from __future__ import annotations

import copy
import json
import math
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from test_research_input import _large_facts

import swing_trading_assistant.research_input as research_input
from swing_trading_assistant.advisor import (
    BOUNDARY_INSTRUCTIONS,
    REPORT_SCHEMA,
    _build_owner_recommendation_artifact,
    _json_safe_mapping,
)
from swing_trading_assistant.config import (
    ADVISOR_DEFAULT_MAX_INPUT_TOKENS,
    LLM_INPUT_CAP_DEFAULTS,
    Settings,
)
from swing_trading_assistant.event_analysis import EVENT_ANALYSIS_SCHEMA, EVENT_INSTRUCTIONS
from swing_trading_assistant.event_input import compact_event_input
from swing_trading_assistant.research_input import (
    POSITION_FULL_DETAIL_LIMIT,
    compact_advisor_input,
)

AS_OF = datetime(2026, 12, 3, 21, 0, tzinfo=UTC)
CAP = ADVISOR_DEFAULT_MAX_INPUT_TOKENS


def _rows(count: int, *, attention: int = 0) -> list[dict[str, Any]]:
    rows = []
    for index in range(count):
        symbol = f"S{index:03d}"
        rows.append({
            "symbol": symbol,
            "quantity": Decimal(17 + index),
            "average_entry": Decimal("123.4567"),
            "available_quantity": Decimal(0),
            "plan_id": uuid.uuid5(uuid.NAMESPACE_DNS, f"plan-{symbol}"),
            "plan_state": "PROTECTED",
            "initial_stop": Decimal("112.35"),
            "valid_from": AS_OF - timedelta(days=5),
            "expires_at": AS_OF - timedelta(days=4),
            "exit_event_id": uuid.uuid5(uuid.NAMESPACE_DNS, f"exit-{symbol}"),
            "exit_phase": "FIRST_REDUCTION_PENDING" if index < attention else "INITIAL_PROTECTION",
            "exit_discrepancy_codes": [],
        })
    return rows


def _facts(positions: int, *, attention: int = 0) -> dict[str, Any]:
    """A realistic daily packet: the large research fixture plus N real position blocks."""
    facts = _large_facts()
    rows = _rows(positions, attention=attention)
    checkpoint = {
        "checkpoint_id": uuid.UUID(int=20), "status": "CLEAR", "broker": "ALPACA_PAPER",
        "broker_observed_at": AS_OF, "recorded_at": AS_OF,
        "position_snapshot_id": uuid.UUID(int=21), "position_snapshot_complete": True,
        "position_snapshot_broker": "ALPACA_PAPER", "position_snapshot_observed_at": AS_OF,
        "actual_positions": {str(row["plan_id"]): str(row["quantity"]) for row in rows},
    }
    artifact = _build_owner_recommendation_artifact(
        candidates=[], plans=[], positions=rows, checkpoint=checkpoint, as_of=AS_OF,
    ).as_json_value()
    # Keep the fixture's 15 plan/candidate WATCH items, without held-position context.
    others = []
    for item in facts["owner_recommendation_artifact"]["items"]:
        item = dict(item)
        item.pop("holding_context")
        item.pop("holding_snapshot")
        others.append(item)
    artifact["items"] = [*artifact["items"], *others]
    facts["owner_recommendation_artifact"] = artifact
    facts["open_internal_positions"] = [_json_safe_mapping(dict(row)) for row in rows]
    return facts


def _request_bytes(facts: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Bytes of what the daily advisor sends, built as ``_daily_report`` builds it."""
    prompt, _validation = compact_event_input(facts, weekly=False)
    prompt = compact_advisor_input(prompt, weekly=False)
    events = isinstance(facts.get("event_context"), dict)
    schema: dict[str, Any] = REPORT_SCHEMA
    if events:
        schema = {**schema, "properties": {**schema["properties"],
                                           "event_analysis": EVENT_ANALYSIS_SCHEMA}}
    system = BOUNDARY_INSTRUCTIONS + (EVENT_INSTRUCTIONS if events else "")
    user = json.dumps(prompt, sort_keys=True, separators=(",", ":"))
    total = len(system.encode()) + len(json.dumps(schema).encode()) + len(user.encode())
    return total, prompt


def _tokens(size: int, bytes_per_token: float = 3.0) -> int:
    return math.ceil(size / bytes_per_token)


def _uncompacted(facts: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> int:
    with monkeypatch.context() as patch:
        patch.setattr(research_input, "POSITION_FULL_DETAIL_LIMIT", 10**6)
        return _request_bytes(facts)[0]


def test_named_default_is_the_cap_in_force_and_env_still_overrides() -> None:
    assert ADVISOR_DEFAULT_MAX_INPUT_TOKENS == 80_000
    assert LLM_INPUT_CAP_DEFAULTS["anthropic"][0] == ADVISOR_DEFAULT_MAX_INPUT_TOKENS
    unset = Settings.from_env({"LLM_PROVIDER": "anthropic"})
    route = unset.llm_route("advisor")
    assert route is not None and route.max_input_tokens == ADVISOR_DEFAULT_MAX_INPUT_TOKENS
    override = Settings.from_env({"LLM_PROVIDER": "anthropic",
                                  "ADVISOR_MAX_INPUT_TOKENS": "20000"})
    route = override.llm_route("advisor")
    assert route is not None and route.max_input_tokens == 20_000
    # CRITIQUE_MAX_INPUT_TOKENS behaviour is unchanged.
    critique = unset.llm_route("critique")
    assert critique is not None and critique.max_input_tokens == 64_000


def test_six_positions_are_unchanged() -> None:
    facts = _facts(6)
    _, prompt = _request_bytes(facts)
    assert prompt["open_internal_positions"] == facts["open_internal_positions"]
    assert "open_internal_positions_compact" not in prompt
    assert "position_compaction" not in prompt["prompt_compaction"]
    expected = [{k: v for k, v in item.items() if k != "rationale"}
                for item in facts["owner_recommendation_artifact"]["items"]]
    assert prompt["owner_recommendation_artifact"]["items"] == expected


@pytest.mark.parametrize("attention", [0, 3, 24])
def test_twenty_four_positions_fit_with_margin(attention: int) -> None:
    facts = _facts(24, attention=attention)
    size, prompt = _request_bytes(facts)
    assert _tokens(size) <= 0.75 * CAP
    assert _tokens(size, 2.0) < CAP
    notes = prompt["prompt_compaction"]["position_compaction"]
    full = min(attention, POSITION_FULL_DETAIL_LIMIT)
    assert notes["positions_total"] == 24
    assert notes["positions_full_detail"] == full
    assert notes["positions_compacted"] == 24 - full
    assert notes["compacted_positions_needing_attention"] == attention - full
    assert f"{24 - full} compacted" in notes["summary"]


@pytest.mark.parametrize("attention", [0, 5, 40])
def test_forty_positions_degrade_in_the_defined_visible_way(attention: int) -> None:
    facts = _facts(40, attention=attention)
    before = copy.deepcopy(facts)
    size, prompt = _request_bytes(facts)
    assert facts == before  # saved facts untouched; projection only
    assert _tokens(size) < CAP
    notes = prompt["prompt_compaction"]["position_compaction"]
    full = min(attention, POSITION_FULL_DETAIL_LIMIT)
    assert (notes["positions_full_detail"], notes["positions_compacted"]) == (full, 40 - full)
    assert notes["compacted_positions_needing_attention"] == attention - full
    assert len(prompt["open_internal_positions_compact"]) == 40 - full
    # Attention positions come first, in their original order.
    assert [row["symbol"] for row in prompt["open_internal_positions"]] == [
        f"S{index:03d}" for index in range(full)]


@pytest.mark.parametrize("positions,attention", [(24, 4), (40, 12), (40, 20)])
def test_nothing_lost_for_positions_shown_in_full(positions: int, attention: int) -> None:
    facts = _facts(positions, attention=attention)
    _, prompt = _request_bytes(facts)
    source_rows = {row["symbol"]: row for row in facts["open_internal_positions"]}
    source_items = {
        item["symbol"]: item for item in facts["owner_recommendation_artifact"]["items"]
    }
    shown = prompt["open_internal_positions"]
    assert shown
    for row in shown:
        assert row == source_rows[row["symbol"]]  # stop, quantity, expiry, ids: identical
        item = next(i for i in prompt["owner_recommendation_artifact"]["items"]
                    if i["symbol"] == row["symbol"])
        expected = dict(source_items[row["symbol"]])
        expected.pop("rationale")  # the existing prompt projection, unchanged by W-35
        assert item == expected


@pytest.mark.parametrize("positions", [24, 40])
def test_every_compacted_position_keeps_quantity_stop_and_recommendation(positions: int) -> None:
    facts = _facts(positions, attention=2)
    _, prompt = _request_bytes(facts)
    shown = {row["symbol"] for row in prompt["open_internal_positions"]}
    lines = {line.split(" ", 1)[0]: line for line in prompt["open_internal_positions_compact"]}
    rows = facts["open_internal_positions"]
    assert set(lines) | shown == {row["symbol"] for row in rows}
    assert not set(lines) & shown
    for row in rows:
        if row["symbol"] in lines:
            line = lines[row["symbol"]]
            assert f"qty={row['quantity']}" in line
            assert f"stop={row['initial_stop']}" in line
            assert f"phase={row['exit_phase']}" in line
            assert "rec=HOLD/VERIFIED" in line
    # Every recommendation item survives in its rank order with its identity.
    old = facts["owner_recommendation_artifact"]["items"]
    new = prompt["owner_recommendation_artifact"]["items"]
    assert [(i["rank"], i["symbol"], i["action"], i["evidence_status"]) for i in new] == [
        (i["rank"], i["symbol"], i["action"], i["evidence_status"]) for i in old]
    compacted = [i for i in new if i.get("detail")]
    assert len(compacted) == len(lines)


def test_compaction_is_deterministic() -> None:
    facts = _facts(40, attention=3)
    assert _request_bytes(facts) == _request_bytes(facts)


def test_packet_sizes_before_and_after(monkeypatch: pytest.MonkeyPatch) -> None:
    """Records the before/after table (run with -s to print it)."""
    rows = []
    for count in (2, 16, 24, 40):
        facts = _facts(count)
        before = _uncompacted(facts, monkeypatch)
        after = _request_bytes(facts)[0]
        rows.append((count, before, _tokens(before), after, _tokens(after)))
        if count <= POSITION_FULL_DETAIL_LIMIT:
            assert before == after
        else:
            assert after < before
    print("\npositions  before_bytes  before_tok3  after_bytes  after_tok3")
    for count, before_bytes, before_tok, after_bytes, after_tok in rows:
        print(f"{count:9d}  {before_bytes:12d}  {before_tok:11d}  "
              f"{after_bytes:11d}  {after_tok:10d}")
