"""W-01g research disposition ledger: pure logic, capture mapping, scorecard block, CLI."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from test_scorecard import _fixture
from test_weekly_advisor import Budget, _client, _critique, _weekly_source

from scripts import record_disposition
from swing_trading_assistant.advisor import weekly_experiment_disposition
from swing_trading_assistant.persistence.research_dispositions import (
    MODEL_REVIEW_PENDING_REASON,
    MONTH_COUNTS_SQL,
    OPEN_PROPOSALS_SQL,
    SHADOW_PENDING_REASON,
    TABLE_PRESENT_SQL,
    OpenProposal,
    ResearchDisposition,
    ResearchDispositionSummary,
    collect_disposition_summary,
    open_proposal_rows,
    trial_disposition,
    weekly_experiment_proposal_id,
)
from swing_trading_assistant.scorecard import collect_scorecard_facts, render_scorecard_email

NOW = datetime(2026, 10, 5, 16, tzinfo=UTC)


def _record(**overrides: Any) -> ResearchDisposition:
    values: dict[str, Any] = {
        "proposal_id": "p-1", "proposal_source": "MANUAL", "proposed_at": NOW,
        "disposition": "DEFERRED", "reason": "awaiting review", "reviewer": "coordinator",
        "recorded_at": NOW, "idempotency_key": "k-1",
    }
    return ResearchDisposition(**{**values, **overrides})


def test_disposition_record_validates_vocabulary_and_required_text() -> None:
    assert _record().row_id == _record().row_id  # deterministic from the key
    for field, value in (("proposal_source", "AI"), ("disposition", "ACCEPTED"),
                         ("reason", " "), ("reviewer", ""), ("idempotency_key", "")):
        with pytest.raises(ValueError):
            _record(**{field: value})
    with pytest.raises(ValueError, match="timezone-aware"):
        _record(proposed_at=datetime(2026, 10, 5))
    with pytest.raises(ValueError, match="precedes"):
        _record(recorded_at=NOW - timedelta(seconds=1))
    with pytest.raises(ValueError):
        _record(evidence_ref="  ")


def test_weekly_experiment_id_is_sha256_of_canonical_json() -> None:
    experiment = _critique()["next_experiment"]
    reordered = dict(reversed(list(experiment.items())))
    proposal_id = weekly_experiment_proposal_id(experiment)
    assert proposal_id == weekly_experiment_proposal_id(reordered)
    assert len(proposal_id) == 64 and int(proposal_id, 16) >= 0
    changed = {**experiment, "checkpoint": "20 prospective sessions."}
    assert weekly_experiment_proposal_id(changed) != proposal_id


@pytest.mark.parametrize(
    ("status", "promotable", "codes", "expected"),
    [
        ("QUALIFIED", True, (), ("DEFERRED", SHADOW_PENDING_REASON)),
        ("REJECTED", False, ("HOLDOUT_AVERAGE_R_BELOW_BASE", "A_FIRST"),
         ("REJECTED", "trial REJECTED: A_FIRST,HOLDOUT_AVERAGE_R_BELOW_BASE")),
        ("INCOMPLETE", False, ("BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE",),
         ("REJECTED", "trial INCOMPLETE: BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE")),
        ("REJECTED", False, (), ("REJECTED", "trial REJECTED: NO_REASON_CODES")),
    ],
)
def test_terminal_trial_verdict_maps_to_a_disposition(
    status: str, promotable: bool, codes: tuple[str, ...], expected: tuple[str, str],
) -> None:
    assert trial_disposition(status=status, promotable=promotable, reason_codes=codes) == (
        expected)


def _weekly_report() -> Any:
    client = _client(Budget(), [])
    try:
        return client.analyze(_weekly_source())
    finally:
        client.close()


def test_weekly_critique_experiment_becomes_a_deferred_proposal() -> None:
    report = _weekly_report()
    source = _weekly_source()
    report_id = uuid.uuid4()
    record = weekly_experiment_disposition(
        report, report_id=report_id, source=source, created_at=NOW)
    assert record is not None
    proposal_id = weekly_experiment_proposal_id(_critique()["next_experiment"])
    assert (record.proposal_id, record.proposal_source, record.disposition) == (
        proposal_id, "WEEKLY_CRITIQUE", "DEFERRED")
    assert record.reason == MODEL_REVIEW_PENDING_REASON == "awaiting model review"
    assert record.proposed_at == record.recorded_at == NOW
    assert record.evidence_ref == f"advisor_reports:{report_id}"
    assert record.data_hash == source.source_set_hash
    # A retry of the same experiment keeps the same key, so it is refused.
    again = weekly_experiment_disposition(
        report, report_id=uuid.uuid4(), source=source, created_at=NOW + timedelta(days=7))
    assert again is not None and again.idempotency_key == record.idempotency_key
    # No experiment (or no weekly critique): nothing to record.
    no_experiment = replace(report, weekly_critique={**report.weekly_critique,
                                                     "verdict": "KEEP",
                                                     "next_experiment": None})
    assert weekly_experiment_disposition(
        no_experiment, report_id=report_id, source=source, created_at=NOW) is None
    assert weekly_experiment_disposition(
        replace(report, weekly_critique=None), report_id=report_id, source=source,
        created_at=NOW) is None


def test_open_proposal_age_is_whole_elapsed_days_and_accepts_psql_strings() -> None:
    rows = [
        {"proposal_id": "a", "proposal_source": "HYPOTHESIS",
         "proposed_at": NOW - timedelta(days=7, seconds=1)},
        {"proposal_id": "b", "proposal_source": "HYPOTHESIS",
         "proposed_at": "2026-09-01T16:00:00+00:00"},
        {"proposal_id": "c", "proposal_source": "HYPOTHESIS",
         "proposed_at": "2026-09-26 09:00:00-07:00"},
    ]
    assert open_proposal_rows(rows, as_of=NOW) == (
        OpenProposal("a", "HYPOTHESIS", NOW - timedelta(days=7, seconds=1), 7),
        OpenProposal("b", "HYPOTHESIS", datetime(2026, 9, 1, 16, tzinfo=UTC), 34),
        OpenProposal("c", "HYPOTHESIS", datetime(2026, 9, 26, 16, tzinfo=UTC), 9),
    )


def _ledger_runner(*, present: bool = True) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        calls.append((sql, dict(params)))
        if sql == TABLE_PRESENT_SQL:
            return [{"research_dispositions_present": present}]
        if sql == MONTH_COUNTS_SQL:
            return [{"disposition": "REJECTED", "rows": 3},
                    {"disposition": "DEFERRED", "rows": 1}]
        if sql == OPEN_PROPOSALS_SQL:
            return [{"proposal_id": "h-1", "proposal_source": "HYPOTHESIS",
                     "proposed_at": "2026-09-20T00:00:00+00:00"}]
        raise AssertionError(sql)

    return run, calls


def test_disposition_summary_counts_the_month_and_lists_past_due() -> None:
    run, calls = _ledger_runner()
    start, end = datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC)
    summary = collect_disposition_summary(
        run, as_of=NOW, month_start=start, month_end=end, month="2026-09")
    assert summary == ResearchDispositionSummary(
        month="2026-09", counts={"REGISTERED": 0, "REJECTED": 3, "DEFERRED": 1},
        past_due=(OpenProposal("h-1", "HYPOTHESIS", datetime(2026, 9, 20, tzinfo=UTC), 15),),
    )
    assert calls[1][1] == {"month_start": start, "month_end": end, "as_of": NOW}
    assert calls[2][1] == {"due_before": NOW - timedelta(days=7), "as_of": NOW}
    missing, _ = _ledger_runner(present=False)
    assert collect_disposition_summary(
        missing, as_of=NOW, month_start=start, month_end=end, month="2026-09") is None


def test_scorecard_carries_the_disposition_block_but_never_mails_it() -> None:
    days = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 9, 30)]
    market = _fixture(days, [100000, 100500, 101000], [0, 20000, 40000],
                      {"SPY": [600, 603, 606], "QQQ": [500, 505, 505],
                       "IEF": [95, 95, 95.5], "BIL": [91.5, 91.51, 91.52]})
    ledger, calls = _ledger_runner()

    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        if "research_dispositions" in sql:
            return ledger(sql, params)
        return market(sql, params)

    as_of = datetime(2026, 10, 1, 15, tzinfo=UTC)
    facts = collect_scorecard_facts(run, month_end=as_of, generated_at=as_of)
    block = facts.research_dispositions
    assert block is not None and block.month == "2026-09"
    assert block.counts == {"REGISTERED": 0, "REJECTED": 3, "DEFERRED": 1}
    assert [(item.proposal_id, item.proposal_source, item.age_days)
            for item in block.past_due] == [("h-1", "HYPOTHESIS", 11)]
    month_call = next(params for sql, params in calls if sql == MONTH_COUNTS_SQL)
    assert month_call["month_start"] == datetime(2026, 9, 1, tzinfo=UTC)
    assert month_call["month_end"] == datetime(2026, 10, 1, tzinfo=UTC)
    _, body = render_scorecard_email(facts, month="2026-09")
    without = replace(facts, research_dispositions=None)
    assert render_scorecard_email(without, month="2026-09")[1] == body
    assert "h-1" not in body and "disposition" not in body.lower()


def test_scorecard_block_degrades_to_none_when_the_ledger_is_unreadable() -> None:
    days = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 9, 30)]
    run = _fixture(days, [100000, 100500, 101000], [0, 20000, 40000],
                   {"SPY": [600, 603, 606], "QQQ": [500, 505, 505]})
    as_of = datetime(2026, 10, 1, 15, tzinfo=UTC)
    assert collect_scorecard_facts(run, month_end=as_of, generated_at=as_of)\
        .research_dispositions is None


class _FakeRepository:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.first_seen: dict[tuple[str, str], datetime] = {}

    def proposed_at_for(self, proposal_id: str, proposal_source: str) -> datetime | None:
        return self.first_seen.get((proposal_id, proposal_source))

    def append(self, **kwargs: Any) -> bool:
        key = kwargs["idempotency_key"]
        if key in self.rows:
            return False
        self.rows[key] = kwargs
        self.first_seen.setdefault(
            (kwargs["proposal_id"], kwargs["proposal_source"]), kwargs["proposed_at"])
        return True

    def open_proposals(self, due_days: int) -> tuple[OpenProposal, ...]:
        return (OpenProposal("h-9", "HYPOTHESIS", NOW - timedelta(days=9), due_days + 2),)

    def history(self, proposal_id: str) -> tuple[ResearchDisposition, ...]:
        return ()


def test_cli_appends_refuses_a_rerun_and_reuses_the_first_proposal_time(
    capsys: pytest.CaptureFixture[str],
) -> None:
    repository: Any = _FakeRepository()
    base = ["--proposal-id", "owner-decisions#t9", "--source", "MANUAL",
            "--disposition", "DEFERRED", "--reason", "Needs a pre-registration.",
            "--reviewer", "fable51", "--evidence-ref", "docs/owner-decisions.md"]
    with pytest.raises(SystemExit):  # a new manual proposal needs its time
        record_disposition.run(base, repository)
    first = [*base, "--proposed-at", "2026-10-01T16:00:00+00:00"]
    assert record_disposition.run(first, repository) == 0
    assert record_disposition.run(first, repository) == 1  # same event: refused
    registered = [arg if arg != "DEFERRED" else "REGISTERED" for arg in base]
    assert record_disposition.run(registered, repository) == 0
    rows = list(repository.rows.values())
    assert [row["disposition"] for row in rows] == ["DEFERRED", "REGISTERED"]
    assert rows[1]["proposed_at"] == datetime(2026, 10, 1, 16, tzinfo=UTC)
    assert rows[0]["idempotency_key"] != rows[1]["idempotency_key"]
    assert rows[1]["reviewer"] == "fable51"
    assert rows[1]["evidence_ref"] == "docs/owner-decisions.md"
    with pytest.raises(SystemExit):
        record_disposition.run([*base[:-2], "--proposed-at", "2026-10-01T16:00"], repository)
    capsys.readouterr()
    assert record_disposition.run(["--list-open"], repository) == 0
    assert '"proposal_id": "h-9"' in capsys.readouterr().out
