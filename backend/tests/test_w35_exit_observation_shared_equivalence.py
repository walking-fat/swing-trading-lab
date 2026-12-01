"""W-35 equivalence: every existing exit-observation scenario, through the shared read.

This module re-collects the whole of ``test_paper_exit_observation`` and runs it with
``facts_for_exit`` given a fresh per-cycle ``ExitCycleBrokerReads`` whenever the
test did not pass one. Every existing assertion (facts, reason paths, call counts)
must therefore hold unchanged when positions and the broker clock come from the
shared read instead of the per-plan reads.
"""

from __future__ import annotations

import pytest
from test_paper_exit_observation import *  # noqa: F403  (re-collect every scenario)

from swing_trading_assistant.paper_exit_observation import PostgresPaperExitObservationSource


@pytest.fixture(autouse=True)
def _through_shared_cycle_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    original = PostgresPaperExitObservationSource.facts_for_exit

    def shared(self, *, plan, exit, now, cycle_reads=None):  # type: ignore[no-untyped-def]
        if cycle_reads is None:
            cycle_reads = self.begin_exit_cycle()
        return original(self, plan=plan, exit=exit, now=now, cycle_reads=cycle_reads)

    monkeypatch.setattr(PostgresPaperExitObservationSource, "facts_for_exit", shared)

