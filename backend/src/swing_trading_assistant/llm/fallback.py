"""The no-model path: no I/O, always the deterministic fallback report.

``complete_json`` raises an ``LLMError`` carrying ``reason_code``, which the
advisor turns into its existing deterministic fallback report
(``advisor._weekly_fallback_report``), unchanged by W-16.
"""

from __future__ import annotations

from swing_trading_assistant.llm.base import LLMError, LLMRequest, LLMResult


class DeterministicFallback:
    provider = "deterministic"

    def __init__(self, reason_code: str = "MODEL_CALLS_DISABLED") -> None:
        self.reason_code = reason_code

    def complete_json(self, request: LLMRequest, *, model: str, effort: str) -> LLMResult:
        del request, model, effort
        raise LLMError(self.provider, "unavailable", "No model call is configured.", False,
                       reason_code=self.reason_code)

    def close(self) -> None:
        return None
