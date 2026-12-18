"""W-47 Part B scripts: the F5 adapter check (read-only) and migration 0053 offline.

F5 (design note 12.3, B-4): the release checklist runs ``scripts.check_split_adapter`` once on
the host against a known historical split; these tests pin what it checks with a fake
adapter: execution dates, complete pagination, empty-list shape and failure handling.
"""

from __future__ import annotations

import inspect
import io
from datetime import date

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from scripts import check_split_adapter as f5
from swing_trading_assistant.providers.massive import MassiveError, MassiveReferencePages
from swing_trading_assistant.readiness import ALEMBIC_HEAD

REVISION = "0053_evaluation_only_evidence"


class Reader:
    def __init__(self, pages: list[dict], *, complete: bool = True, fail: bool = False) -> None:
        self.pages, self.complete, self.fail = pages, complete, fail

    def __call__(self, symbol: str) -> MassiveReferencePages:
        if self.fail or " " in symbol:
            raise MassiveError("Massive splits request failed with HTTP 400.")
        results = tuple(item for page in self.pages for item in page.get("results", []))
        return MassiveReferencePages(symbol, "/v3/reference/splits", results,
                                     tuple(self.pages), self.complete)


def _page(dates: list[str], next_url: str | None = None) -> dict:
    page = {"status": "OK", "results": [{"ticker": "NVDA", "execution_date": day,
                                         "split_from": 1, "split_to": 10} for day in dates]}
    if next_url:
        page["next_url"] = next_url
    return page


def test_f5_known_split_execution_date_and_pagination() -> None:
    reader = Reader([_page(["2021-07-20"], "https://api.massive.com/x?cursor=1"),
                     _page(["2024-06-10"])])
    report = f5.check_case(reader, "NVDA", date(2024, 6, 10))
    assert report["result"] == "PASS" and report["page_count"] == 2
    assert report["execution_dates"] == ["2021-07-20", "2024-06-10"]
    missing = f5.check_case(Reader([_page(["2021-07-20"])]), "NVDA", date(2024, 6, 10))
    assert missing["result"] == "FAIL"


def test_f5_empty_answer_shape_and_failure_handling() -> None:
    present = f5.check_empty(Reader([{"status": "OK", "results": []}]), "EMPTY")
    assert present["result"] == "PASS" and present["every_page_has_results_list"] is True
    absent = f5.check_empty(Reader([{"status": "OK"}]), "EMPTY")
    assert absent["result"] == "REVIEW" and absent["pages_without_results_key"] == 1
    assert f5.check_failure(Reader([]))["result"] == "PASS"
    assert f5.check_failure(Reader([_page([])]), "NVDA")["result"] == "FAIL"
    assert f5.check_case(Reader([], fail=True), "NVDA", date(2024, 6, 10))["result"] == "FAIL"


def test_f5_check_is_read_only() -> None:
    source = inspect.getsource(f5)
    for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "commit()"):
        assert forbidden not in source
    assert "default_transaction_read_only=on" in source


def _offline(args: str) -> str:
    output = io.StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), args, sql=True)
    return output.getvalue()


def test_0053_is_the_readiness_head_and_adds_part_b_objects() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert ALEMBIC_HEAD == REVISION == script.get_current_head()
    assert script.get_revision(REVISION).down_revision == "0052_checkpoint_kill3_record"
    sql = _offline(f"0052_checkpoint_kill3_record:{REVISION}")
    for fragment in (
        "'ENTRY_AUTHORITY_DISABLED'",
        "CREATE TABLE evaluation_cut_markers",
        "uq_evaluation_cut_marker_identity_session",
        "CREATE TABLE universe_release_bindings",
        "uq_universe_release_binding_marker UNIQUE (marker_id)",
        "uq_universe_release_binding_release UNIQUE (release_table, release_id)",
        "CREATE TABLE paper_research_universe_evidence",
        "NOT (selection_snapshot ? 'paper_authority')",
        "CREATE TABLE evaluation_only_runtime_state",
        "CREATE TABLE split_reference_lookups",
        "CREATE TABLE split_reference_events",
        "CREATE TABLE shadow_candidate_outcome_states",
        "uq_outcome_state_evaluation_horizon",
        "CREATE TABLE shadow_maturation_passes",
        "criterion_id = 'w47b-post-refresh-maturation-v1'",
        "shadow_maturation_passes_append_only",
        "universe_release_bindings_no_truncate",
    ):
        assert fragment in sql, fragment
    # planner_runtime_state keeps its four-field key: 0053 never touches it (19.9.7).
    assert "planner_runtime_state" not in sql
    for forbidden in ("UPDATE strategy", "UPDATE paper", "DELETE FROM", "INSERT INTO"):
        assert forbidden not in sql


@pytest.mark.parametrize("function", ["plan_contract_authority_is_valid",
                                      "_next_qualified_challenger",
                                      "qualified_for_promotion", "_paused_release_cycle"])
def test_b3_no_authority_path_reads_evidence_releases(function: str) -> None:
    """B-3: no path from either release table reaches the authority functions."""
    from swing_trading_assistant import paper_worker_runtime
    from swing_trading_assistant.strategy import promotion, shadow_qualification

    owner = {
        "plan_contract_authority_is_valid": paper_worker_runtime,
        "_next_qualified_challenger": promotion,
        "qualified_for_promotion": shadow_qualification,
        "_paused_release_cycle": promotion,
    }[function]
    source = inspect.getsource(getattr(owner, function))
    assert "paper_research_universe_evidence" not in source
    assert "evaluation_release" not in source
