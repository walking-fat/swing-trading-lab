"""W-47 Part B: shared constants and the full source identity of an evaluation cut.

Design: docs/reviews/2026-12-14-w47-kill-record-design.md, Part B (B-1 to B-6), section 18
and section 19 (19.9 governs 19.3 to 19.5). Owner line: docs/owner-decisions.md 2026-12-14
(Part B) and 2026-12-17 (section 19.7).

* ``EVALUATION_ONLY_EFFECTIVE_SESSION`` is Part B's switch, keyed on the **signal session**.
  Before it, the frozen cycle, the publication cut and the Shadow planning keys are those of
  main; outcomes of earlier signal sessions mature exactly as before (no state row).
* A **full source identity** (19.9.1) is ``strategy_id``, ``version``, ``parameter_hash``,
  ``code_hash`` and ``source_universe_policy_version``: the registered *complete* policy
  version of the universe-policy family of the signal session, fixed from the session date
  before any reservation. A release's actual ``policy_version`` (an unavailable-coverage
  version included) is stored separately and must belong to that family; it never makes a
  second identity.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date

from swing_trading_assistant.paper_universe import paper_universe_policy
from swing_trading_assistant.strategy.release import StrategyRelease

# Owner, 2026-12-23: the first Part B signal session is Monday 2027-01-04. Before its cut a
# rollback is plain. After it, a revision with a later date writes outcomes without state
# rows, which is permanent: docs/reviews/2026-12-23-w47b-switch-release.md, section 3.
EVALUATION_ONLY_EFFECTIVE_SESSION = date(2027, 1, 4)

ENTRY_AUTHORITY_DISABLED = "ENTRY_AUTHORITY_DISABLED"
# docs/27's setup-qualified admission statuses (B-4, Q12; docs27_schema ELIGIBLE_STATUSES).
SETUP_QUALIFIED_STATUSES = ("ACCEPTED", "CAPACITY_SKIPPED", ENTRY_AUTHORITY_DISABLED)
EVALUATION_ONLY_STATUSES = (ENTRY_AUTHORITY_DISABLED, "REJECTED")

CUT_MODE_PUBLICATION = "PUBLICATION"
CUT_MODE_EVALUATION_ONLY = "EVALUATION_ONLY"
CUT_MODES = (CUT_MODE_PUBLICATION, CUT_MODE_EVALUATION_ONLY)

RELEASE_TABLE_PUBLICATION = "paper_universe_releases"
RELEASE_TABLE_EVIDENCE = "paper_research_universe_evidence"
RELEASE_TABLES = (RELEASE_TABLE_PUBLICATION, RELEASE_TABLE_EVIDENCE)

# A publication cycle that finds the session's cut reserved in the other mode, or the
# reverse: the session keeps its first population and nothing else is evaluated (Q11).
CUT_MODE_CONFLICT = "EVALUATION_CUT_MODE_CONFLICT"
# A later cycle of a reserved cut runs under another deployed revision (14.1 item 6).
CUT_REVISION_CHANGED = "EVALUATION_CUT_REVISION_CHANGED"


def evaluation_only_effective(signal_session: date) -> bool:
    """Part B governs this signal session (read at call time, so tests can pin it)."""
    return signal_session >= EVALUATION_ONLY_EFFECTIVE_SESSION


@dataclass(frozen=True, slots=True)
class SourceIdentity:
    """The five-field source identity of 19.9.1."""

    strategy_id: str
    version: str
    parameter_hash: str
    code_hash: str
    source_universe_policy_version: str

    def __post_init__(self) -> None:
        if any(
            not isinstance(value, str) or not value.strip()
            for value in (
                self.strategy_id, self.version, self.parameter_hash, self.code_hash,
                self.source_universe_policy_version,
            )
        ):
            raise ValueError("Every source identity field is required.")

    @classmethod
    def for_release(cls, release: StrategyRelease, signal_session: date) -> SourceIdentity:
        """Fixed before reservation from the session's policy family (19.9.1)."""
        return cls(
            strategy_id=release.strategy_id,
            version=release.version,
            parameter_hash=release.parameter_hash,
            code_hash=release.code_hash,
            source_universe_policy_version=(
                paper_universe_policy(signal_session).complete_version
            ),
        )

    def as_json(self) -> dict[str, str]:
        return {
            "strategy_id": self.strategy_id,
            "version": self.version,
            "parameter_hash": self.parameter_hash,
            "code_hash": self.code_hash,
            "source_universe_policy_version": self.source_universe_policy_version,
        }

    @property
    def key(self) -> str:
        """sha256 of the canonical identity (cadence state and Shadow planning scope)."""
        return hashlib.sha256(
            json.dumps(self.as_json(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def admits_policy(self, policy_version: str | None) -> bool:
        """The release's actual policy belongs to this identity's family (19.9.1)."""
        from swing_trading_assistant.paper_universe import universe_policy_for_version

        if not isinstance(policy_version, str):
            return False
        try:
            family = universe_policy_for_version(policy_version)
        except ValueError:
            return False
        return family.complete_version == self.source_universe_policy_version
