"""W-05 step 3: the N-02 generation manifest and admission identity.

Exactly B0 plus three variants derived as stated; documented B0 hash versus the
actual active-authority hash; four programs on one start session with
independent USD 100,000 ledgers; duplicate admission, foreign members and
mid-run identity changes fail closed.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from test_shadow_generation_lifecycle import CALENDAR

from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID
from swing_trading_assistant.strategy.shadow_challenger import (
    GENERATION_INITIAL_EQUITY,
    ShadowCohort,
)
from swing_trading_assistant.strategy.shadow_generation import (
    GENERATION_SAFETY_STOP,
    TERMINAL,
    GenerationCalendar,
    GenerationIdentityError,
    GenerationSession,
)
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    ADMISSION_ALREADY_OPEN,
    ADMISSION_CALENDAR_MISMATCH,
    ADMISSION_NOT_PROSPECTIVE,
    B0_PARAMETERS,
    ActiveAuthority,
    GenerationAdmissionRefused,
    GenerationRegistration,
    build_generation_manifest,
    derived_parameter_sets,
    verify_generation_members,
    verify_parameter_sets,
)

DOC_HASH = "4" * 64
UNIVERSE_HASH = "5" * 64


def registration(calendar: GenerationCalendar = CALENDAR, **changes: object):
    value = GenerationRegistration(
        strategy_id=STRATEGY_ID,
        registration_doc_path="docs/24-shadow-generation-1.md",
        registration_doc_hash=DOC_HASH,
        parameter_sets=derived_parameter_sets(),
        calendar=calendar,
        universe_release_hash=UNIVERSE_HASH,
        frozen_at=calendar.sessions[0].open_at - timedelta(hours=16),
    )
    return replace(value, **changes)


AUTHORITY = ActiveAuthority(
    STRATEGY_ID, "research-conditional-hold-v1", B0_PARAMETERS.parameter_hash
)


def test_b0_is_the_documented_n02_set_and_variants_derive_exactly() -> None:
    assert B0_PARAMETERS.as_json_value() == {
        "pullback_depth_min": "0.02", "pullback_depth_max": "0.10",
        "confirmation_minimum": 2, "close_location_minimum": "0.65",
        "maximum_entry_atr_multiple": "0.50", "maximum_entry_close_fraction": "0.02",
        "stop_atr_multiple": "0.25", "maximum_risk_fraction": "0.08",
        "exit_policy": "conditional-hold-v1",
    }
    sets = derived_parameter_sets()
    assert sets["V1"].changed_fields(sets["B0"]) == ("exit_policy",)
    assert sets["V1"].exit_policy == "trailing-dead-money-v2"
    assert sets["V2"].changed_fields(sets["V1"]) == ("stop_atr_multiple",)
    assert sets["V2"].stop_atr_multiple == Decimal("0.50")
    assert sets["V3"].changed_fields(sets["B0"]) == ("stop_atr_multiple",)
    verify_parameter_sets(sets)


@pytest.mark.parametrize(
    "broken",
    [
        {"B0": replace(B0_PARAMETERS, pullback_depth_min=Decimal("0.03"))},
        {"V1": replace(derived_parameter_sets()["V1"], confirmation_minimum=3)},
        {"V2": replace(derived_parameter_sets()["V2"], stop_atr_multiple=Decimal("0.35"))},
        {"V3": derived_parameter_sets()["V2"]},
        {"V4": B0_PARAMETERS},
    ],
)
def test_wrong_or_extra_parameter_sets_are_refused(broken: dict[str, object]) -> None:
    sets = {**derived_parameter_sets(), **broken}
    with pytest.raises(GenerationIdentityError):
        verify_parameter_sets(sets)  # type: ignore[arg-type]
    without = {key: value for key, value in derived_parameter_sets().items() if key != "V3"}
    with pytest.raises(GenerationIdentityError):
        verify_parameter_sets(without)


def test_manifest_admits_four_independent_ledgers_on_one_start_session() -> None:
    manifest = build_generation_manifest(registration(), authority=AUTHORITY)
    programs = manifest.programs
    assert [program.cohort_label for program in programs] == ["B0", "V1", "V2", "V3"]
    assert len({program.id for program in programs}) == 4
    assert len({program.program_hash for program in programs}) == 4
    assert {program.holdout_started_on for program in programs} == {CALENDAR.start_session}
    assert {program.frozen_calendar_hash for program in programs} == {CALENDAR.calendar_hash}
    assert {program.historical_evidence_hash for program in programs} == {manifest.manifest_hash}
    assert len({program.initial_checkpoint_hash for program in programs}) == 4
    for program in programs:
        assert program.initial_equity == program.initial_cash == GENERATION_INITIAL_EQUITY
        assert program.cohorts == (ShadowCohort.CHALLENGER,)
        assert program.base_parameter_hash == AUTHORITY.parameter_hash
        assert program.generation_id == manifest.generation_id
    assert manifest.program("V2").challenger_parameter_hash == (
        derived_parameter_sets()["V2"].parameter_hash
    )
    assert manifest.manifest["autopilot_policy_version"] == "paper-auto-promotion-v3"
    assert not manifest.b0_is_research_reference
    # Same registration, same identity: re-admission is idempotent.
    again = build_generation_manifest(registration(), authority=AUTHORITY)
    assert again == manifest


def test_b0_differs_from_actual_authority_is_a_research_reference() -> None:
    incumbent = ActiveAuthority(STRATEGY_ID, "paper-abc", "8" * 64)
    manifest = build_generation_manifest(registration(), authority=incumbent)
    assert manifest.b0_documented_hash == B0_PARAMETERS.parameter_hash
    assert manifest.b0_active_authority_hash == "8" * 64
    assert manifest.b0_is_research_reference
    assert manifest.manifest["b0_is_research_reference"] is True
    assert manifest.program("B0").base_parameter_hash == "8" * 64
    # Both hashes are archived and the manifest hash binds the authority.
    assert manifest.manifest_hash != build_generation_manifest(
        registration(), authority=AUTHORITY
    ).manifest_hash


def test_registration_after_the_start_opens_or_with_foreign_authority_is_refused() -> None:
    with pytest.raises(GenerationIdentityError):
        build_generation_manifest(
            registration(frozen_at=CALENDAR.sessions[0].open_at), authority=AUTHORITY
        )
    with pytest.raises(GenerationIdentityError):
        build_generation_manifest(
            registration(), authority=replace(AUTHORITY, strategy_id="other_strategy")
        )


def _row(manifest) -> dict[str, object]:
    return {
        "generation_id": manifest.generation_id,
        "manifest": manifest.manifest,
        "manifest_hash": manifest.manifest_hash,
        "frozen_calendar_hash": CALENDAR.calendar_hash,
        "b0_active_authority_hash": manifest.b0_active_authority_hash,
        "start_session": CALENDAR.start_session,
        "admission_end_session": CALENDAR.admission_end_session,
    }


def _hashes(programs) -> dict[uuid.UUID, str]:
    return {program.id: program.program_hash for program in programs}


def test_members_verify_and_foreign_or_duplicate_members_fail_closed() -> None:
    manifest = build_generation_manifest(registration(), authority=AUTHORITY)
    programs = manifest.programs
    verify_generation_members(
        manifest_row=_row(manifest), programs=programs, stored_program_hashes=_hashes(programs)
    )
    # Duplicate admission of a cohort (a fifth member) fails closed.
    with pytest.raises(GenerationIdentityError):
        verify_generation_members(
            manifest_row=_row(manifest), programs=(*programs, programs[1]),
            stored_program_hashes=_hashes(programs),
        )
    # A program carrying a different manifest hash is refused.
    other = build_generation_manifest(
        registration(frozen_at=CALENDAR.sessions[0].open_at - timedelta(hours=2)),
        authority=AUTHORITY,
    )
    mixed = (*programs[:3], other.programs[3])
    with pytest.raises(GenerationIdentityError):
        verify_generation_members(
            manifest_row=_row(manifest), programs=mixed,
            stored_program_hashes={**_hashes(programs), **_hashes(other.programs)},
        )
    # A mid-run identity change: the stored hash no longer recomputes.
    with pytest.raises(GenerationIdentityError):
        verify_generation_members(
            manifest_row=_row(manifest), programs=programs,
            stored_program_hashes={**_hashes(programs), programs[2].id: "0" * 64},
        )
    # A tampered manifest no longer matches its stored hash.
    tampered = {**_row(manifest), "manifest": {**manifest.manifest, "cost_per_side": "0"}}
    with pytest.raises(GenerationIdentityError):
        verify_generation_members(
            manifest_row=tampered, programs=programs, stored_program_hashes=_hashes(programs)
        )


# --- PostgreSQL admission ----------------------------------------------------

NEW_YORK = ZoneInfo("America/New_York")


def _far_calendar() -> GenerationCalendar:
    start = datetime(2032, 1, 5).date()
    days = [start + timedelta(days=index) for index in range(1070)]
    return GenerationCalendar(tuple(
        GenerationSession(
            day,
            datetime.combine(day, time(9, 30), NEW_YORK).astimezone(UTC),
            datetime.combine(day, time(16, 0), NEW_YORK).astimezone(UTC),
        )
        for day in days
    ))


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_postgres_admission_is_idempotent_unique_and_closes_once() -> None:
    from swing_trading_assistant.strategy.shadow_generation_store import (
        append_generation_read,
    )
    from swing_trading_assistant.strategy.shadow_repository import (
        PostgresShadowChallengerRepository,
    )

    calendar = _far_calendar()
    request = registration(calendar)
    now = calendar.sessions[0].open_at - timedelta(hours=10)
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection, connection.begin() as transaction:
        factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        version_id = uuid.uuid4()
        connection.execute(text(
            "INSERT INTO strategy_versions (id, strategy_id, version, parameter_hash, "
            "code_hash, status, activated_at) VALUES (:id, :sid, :version, :hash, :code, "
            "'ACTIVE', :at)"
        ), {"id": version_id, "sid": STRATEGY_ID, "version": f"w05-{version_id.hex[:12]}",
            "hash": B0_PARAMETERS.parameter_hash, "code": "a" * 64, "at": now})
        connection.execute(text(
            "INSERT INTO paper_strategy_activation_events (id, strategy_version_id, "
            "prior_strategy_version_id, trial_id, action, reason_codes, idempotency_key, "
            "paper_authority, live_authority, occurred_at) VALUES (:id, :version_id, NULL, "
            "NULL, 'BASELINE', '[\"W05_TEST\"]'::jsonb, :key, true, false, :at)"
        ), {"id": uuid.uuid4(), "version_id": version_id, "key": f"w05:{version_id}",
            "at": now - timedelta(minutes=1)})
        for item in calendar.sessions[:5]:
            connection.execute(text(
                "INSERT INTO market_sessions (session_date, open_at, close_at, source, "
                "calendar_version, ingested_at) VALUES (:day, :open, :close, 'alpaca', "
                "'alpaca-v2', :at) ON CONFLICT (session_date) DO NOTHING"
            ), {"day": item.session_date, "open": item.open_at, "close": item.close_at,
                "at": now})
        repository = PostgresShadowChallengerRepository(factory)
        try:
            # A frozen calendar that disagrees with stored sessions is refused.
            moved = list(calendar.sessions)
            moved[2] = replace(moved[2], close_at=moved[2].close_at - timedelta(hours=3))
            with pytest.raises(GenerationAdmissionRefused) as refused:
                repository.register_generation(
                    registration(GenerationCalendar(tuple(moved))), now=now
                )
            assert refused.value.reason_code == ADMISSION_CALENDAR_MISMATCH
            # Admission after the start session opened is refused.
            with pytest.raises(GenerationAdmissionRefused) as refused:
                repository.register_generation(request, now=calendar.sessions[0].open_at)
            assert refused.value.reason_code == ADMISSION_NOT_PROSPECTIVE

            manifest = repository.register_generation(request, now=now)
            assert repository.register_generation(request, now=now) == manifest
            count = connection.execute(text(
                "SELECT count(*) FROM paper_shadow_challenger_programs "
                "WHERE generation_id=:id"), {"id": manifest.generation_id}).scalar_one()
            assert count == 4
            planned = [p for p in repository.planning_programs()
                       if p.generation_id == manifest.generation_id]
            assert [p.cohort_label for p in planned] == ["B0", "V1", "V2", "V3"]
            # Each cohort starts from its own USD 100,000 ledger.
            ledgers = [
                repository.planning_commitments(
                    program_id=program.id, cohort=ShadowCohort.CHALLENGER,
                    signal_session=calendar.start_session, as_of=now,
                )
                for program in planned
            ]
            assert {ledger.equity for ledger in ledgers} == {GENERATION_INITIAL_EQUITY}
            assert len({ledger.ledger_snapshot["program_hash"] for ledger in ledgers}) == 4

            # A different second generation while one is open is refused.
            with pytest.raises(GenerationAdmissionRefused) as refused:
                repository.register_generation(
                    replace(request, frozen_at=request.frozen_at + timedelta(minutes=5)),
                    now=now,
                )
            assert refused.value.reason_code == ADMISSION_ALREADY_OPEN
            # The database refuses a duplicate cohort in one generation.
            savepoint = connection.begin_nested()
            with pytest.raises(DBAPIError):
                connection.execute(text(
                    "INSERT INTO paper_shadow_challenger_programs "
                    "SELECT (md5(random()::text))::uuid, hypothesis_id, source_trial_id, "
                    "strategy_id, base_strategy_version, base_parameter_hash, "
                    "challenger_parameter_hash, challenger_parameters, risk_envelope_hash, "
                    "universe_release_hash, market_calendar_hash, planning_policy_hash, "
                    "historical_evidence_hash, initial_checkpoint_hash, initial_equity, "
                    "initial_cash, initial_buying_power, holdout_started_on, "
                    "holdout_planning_ends_on, frozen_at, md5(random()::text) || "
                    "md5(random()::text), state, paper_authority, live_authority, created_at, "
                    "lifecycle_version, admission_sessions, maturation_sessions, "
                    "terminal_session_index, descriptive_read_indexes, frozen_calendar_hash, "
                    "generation_id, cohort_label FROM paper_shadow_challenger_programs "
                    "WHERE generation_id=:id AND cohort_label='V1'"
                ), {"id": manifest.generation_id})
            savepoint.rollback()

            # A safety stop closes the generation as INCOMPLETE; nothing plans after it
            # and the terminal read can never follow (no second look).
            stop_at = calendar.sessions[40].close_at + timedelta(hours=1)
            repository.stop_generation(
                generation_id=manifest.generation_id,
                reason_codes=(GENERATION_SAFETY_STOP,), now=stop_at,
            )
            assert not [p for p in repository.planning_programs()
                        if p.generation_id == manifest.generation_id]
            with pytest.raises(DBAPIError), factory.begin() as session:
                append_generation_read(
                    session, generation_id=manifest.generation_id,
                    manifest_hash=manifest.manifest_hash, kind=TERMINAL, session_index=1070,
                    read_session=calendar.terminal_session, evidence_cutoff=stop_at,
                    status="INCOMPLETE", winner=None, reason_codes=(), report={},
                    created_at=stop_at,
                )
        finally:
            transaction.rollback()
    engine.dispose()
