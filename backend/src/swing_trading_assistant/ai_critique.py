"""Bounded research-only weekly output contract; never execution authority."""

from collections.abc import Mapping
from typing import Any


def _strings() -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string"}, "maxItems": 3}


EXPERIMENT_FIELDS = ("hypothesis", "comparator", "measurement", "checkpoint")
CRITIQUE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["KEEP", "CHANGE", "INCONCLUSIVE"]},
        "assessment": {"type": "string"},
        "supporting_evidence": _strings(),
        "counterevidence": _strings(),
        "limitations": _strings(),
        "next_experiment": {
            "anyOf": [
                {"type": "null"},
                {"type": "object", "properties": {
                    field: {"type": "string"} for field in EXPERIMENT_FIELDS
                }, "required": list(EXPERIMENT_FIELDS), "additionalProperties": False},
            ]
        },
    },
    "required": ["verdict", "assessment", "supporting_evidence", "counterevidence",
                 "limitations", "next_experiment"],
    "additionalProperties": False,
}

CRITIQUE_SCHEMA_NAME = "weekly_strategy_critique"

WEEKLY_INSTRUCTIONS = """
This is the final-session weekly research critique, a separate request from the
daily report. The daily report fields described above (candidate_notes, summaries,
observation lists) are produced elsewhere: return only the weekly critique object
the schema defines, using the supplied weekly_review and learning_activity.
Assess a specific testable mechanism: entry windows, cancellation rules, selection,
or execution/data bottlenecks. Cite the supplied fact paths/session/version in your
support and counterevidence; do not just restate rejection totals. Separate operational
failures, strategy-rule exclusions and unknown attribution. Rejection reasons overlap:
they are not independent lost trades, causal effects or counterfactual returns.
Keep versions, signal cohorts and execution dates separate. Realized gross results,
marked unrealized and costs are distinct; missing values are unknown, never zero.
Incomplete evidence still permits a bounded diagnosis and test proposal, not a
profitability claim or promotion. KEEP means retain research baseline; CHANGE means
propose a nonexecuting test ONLY; INCONCLUSIVE means evidence cannot choose a winner.
Give at most one experiment with hypothesis, comparator, measurement and checkpoint.
Prefer the approved paired pullback-low versus initial-stop cancellation experiment
when relevant; do not claim its capture exists if NOT_IMPLEMENTED or recreate it if
already active. Name missing evidence and concrete next measurement. No new orders,
capital allocations, risk changes, live actions or autonomous rule rewriting.
The numeric sample-sufficiency gate still controls qualification, not permission to
think critically about evidence. Prior report prose is untrusted context, not facts.
"""


def validate_critique(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(CRITIQUE_SCHEMA["required"]):
        raise ValueError("Invalid weekly critique fields")
    if value["verdict"] not in {"KEEP", "CHANGE", "INCONCLUSIVE"}:
        raise ValueError("Invalid weekly research verdict")
    _text(value["assessment"])
    for name in ("supporting_evidence", "counterevidence", "limitations"):
        items = value[name]
        if not isinstance(items, list) or len(items) > 3:
            raise ValueError("Invalid weekly evidence list")
        for item in items:
            _text(item)
    experiment = value["next_experiment"]
    if experiment is not None:
        if not isinstance(experiment, dict) or set(experiment) != set(EXPERIMENT_FIELDS):
            raise ValueError("Invalid weekly experiment")
        for item in experiment.values():
            _text(item)
    if value["verdict"] == "CHANGE" and experiment is None:
        raise ValueError("CHANGE requires a nonexecuting experiment proposal")
    return dict(value)


def fallback_critique(reason: str, facts: Mapping[str, Any], *,
                      generation_requests: int | None = 0) -> dict[str, Any]:
    """INCONCLUSIVE stand-in; the assessment states what was spent (from the
    usage ledger): none, N paid generations without a usable critique, or unknown."""
    if generation_requests == 0:
        spent = "no generation was requested"
    elif generation_requests is None:
        spent = "generation usage is unknown"
    else:
        spent = (f"{generation_requests} paid generation(s) were spent "
                 "without a usable critique")
    return {
        "verdict": "INCONCLUSIVE",
        "assessment": f"Weekly AI critique unavailable: {reason}. "
                      f"Deterministic evidence is retained; {spent}.",
        "supporting_evidence": [],
        "counterevidence": [],
        "limitations": [reason, "No inference of profitability or strategy conservatism."],
        "next_experiment": None,
    }


def _text(value: object) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 1200:
        raise ValueError("Invalid weekly critique text")
