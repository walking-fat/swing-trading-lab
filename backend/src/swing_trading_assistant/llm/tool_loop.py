"""Manual client-tool loop on the Anthropic Messages API (W-20 explain command).

Additive to W-16: the advisor and weekly-critique paths (``AnthropicClient``)
are untouched. This module reuses their request conventions: the SDK client is
built with ``max_retries=0`` and the configured timeout, every request carries
adaptive thinking, ``output_config.effort`` from config and the server-side
refusal fallback (``fallbacks="default"`` + ``FALLBACK_BETA``), SDK errors map
through ``anthropic_client._sdk_error`` and cost is priced per response by the
model that actually served it (``pricing.priced_usage``).

The loop itself:

- the caller supplies a fixed tool list and one ``dispatch(name, input)``
  function; the model can only choose among those tools (``tool_choice`` auto:
  forced tool choice is a 400 on the current models);
- each turn checks ``stop_reason`` before any content is read; ``tool_use``
  runs every ``tool_use`` block and returns all ``tool_result`` blocks in ONE
  user message, after appending the assistant's ``response.content`` unchanged
  (thinking and fallback blocks included);
- ``refusal``, ``max_tokens`` and every other non-final stop end the run as a
  reported failure; hard limits (turns, output tokens, input tokens, tool-result
  size) end it with ``LIMIT`` and keep what was gathered.

No writes: no usage ledger row, no audit event. One prompt-cache breakpoint
(top-level ``cache_control``): a run resends the same tools, system prompt and
growing history several times within seconds, so turn 2 onward reads the prefix
from the cache instead of paying for it again.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import anthropic

from swing_trading_assistant.llm.anthropic_client import (
    FALLBACK_BETA,
    SDK_MAX_RETRIES,
    _sdk_error,
    _usage,
    request_timeout_seconds,
)
from swing_trading_assistant.llm.base import LLMError
from swing_trading_assistant.llm.pricing import priced_usage
from swing_trading_assistant.model_usage import COST_KNOWN, COST_UNKNOWN, ModelPrice

ANSWERED = "ANSWERED"
REFUSED = "REFUSED"
LIMIT = "LIMIT"
PROVIDER_ERROR = "PROVIDER_ERROR"
INCOMPLETE = "INCOMPLETE"
TOOLS_FAILED = "TOOLS_FAILED"  # the dispatcher asked to stop (e.g. the database is down)
# Longest API error message carried into the explain output.
MAX_PROVIDER_MESSAGE_CHARS = 500


@dataclass(frozen=True, slots=True)
class LoopLimits:
    """Hard limits for one run; every one ends the run with ``LIMIT``."""

    max_turns: int = 8
    # Per request (non-streaming). Adaptive thinking counts against it, so it is
    # well above a short plain-English answer; 8000 keeps a non-streaming request
    # inside the 180 s timeout at the SDK's assumed generation rate.
    max_tokens_per_turn: int = 8_000
    # Whole run: about three full turns of output. A request is never sent with
    # less than ``min_turn_tokens`` of output budget left.
    max_output_tokens_total: int = 24_000
    min_turn_tokens: int = 2_000
    # Whole run, as reported by the API (cached tokens included): the input guard.
    max_input_tokens_total: int = 200_000
    # Tool results, in characters of the JSON text sent back (about 4 per token).
    max_result_chars: int = 24_000
    max_result_chars_total: int = 96_000

    def __post_init__(self) -> None:
        if not (self.max_turns > 0 and self.max_input_tokens_total > 0
                and 0 < self.min_turn_tokens <= self.max_tokens_per_turn
                <= self.max_output_tokens_total
                and 0 < self.max_result_chars <= self.max_result_chars_total):
            raise ValueError("LoopLimits are inconsistent.")


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    """What one tool call sends back, plus what the Sources section records."""

    content: str  # JSON text
    is_error: bool
    record: Mapping[str, Any]
    # Set by the dispatcher to end the run after this turn's tool results (for
    # example repeated query failures); the text is the stop message.
    stop_run: str | None = None


Dispatch = Callable[[str, object], ToolOutcome]


@dataclass(slots=True)
class LoopResult:
    status: str  # ANSWERED | REFUSED | LIMIT | PROVIDER_ERROR | INCOMPLETE | TOOLS_FAILED
    answer: str | None
    message: str | None  # why the run stopped, when it did not answer
    partial_text: str  # model text gathered before a stop
    calls: list[Mapping[str, Any]] = field(default_factory=list)
    turns: int = 0
    input_tokens: int | None = 0
    output_tokens: int | None = 0
    cache_read_input_tokens: int = 0
    served_models: list[str] = field(default_factory=list)
    cost_usd: str | None = "0"
    cost_status: str = COST_KNOWN
    refusal_category: str | None = None
    # PROVIDER_ERROR only: status, request id, error type and the API's own
    # message (truncated). Never request parameters, headers or keys.
    provider_error: Mapping[str, Any] | None = None


def provider_error_detail(error: anthropic.APIError) -> dict[str, Any]:
    """Diagnostic detail of a caught SDK error, for the explain output only.

    Reads only the response status, the ``request-id`` header the SDK exposes and
    the error object of the response body (or the SDK's own message when there is
    no body, as for a connection error or a timeout).
    """
    status = getattr(error, "status_code", None)
    request_id = getattr(error, "request_id", None)
    body = getattr(error, "body", None)
    error_type: object = getattr(error, "type", None)
    api_message: object = None
    if isinstance(body, Mapping):
        inner = body.get("error")
        if isinstance(inner, Mapping):
            api_message = inner.get("message")
            error_type = error_type or inner.get("type")
        else:
            api_message = body.get("message")
    elif isinstance(body, str):
        api_message = body
    if not isinstance(api_message, str) or not api_message.strip():
        api_message = getattr(error, "message", None) or type(error).__name__
    text = " ".join(str(api_message).split())
    if len(text) > MAX_PROVIDER_MESSAGE_CHARS:
        text = text[:MAX_PROVIDER_MESSAGE_CHARS - 3] + "..."
    return {
        "http_status": status if isinstance(status, int) else None,
        "request_id": request_id if isinstance(request_id, str) else None,
        "error_type": error_type if isinstance(error_type, str) else None,
        "api_message": text,
        "error_class": type(error).__name__,
    }


def strict_tool(name: str, description: str, schema: Mapping[str, Any]) -> dict[str, Any]:
    """A strict client tool. The schema goes through the SDK's ``transform_schema``
    (as the W-16 structured-output path does), so constraints the API does not
    enforce become description text; the dispatcher validates them in code."""
    return {
        "name": name,
        "description": description,
        "input_schema": anthropic.transform_schema(dict(schema)),
        "strict": True,
    }


def build_params(*, model: str, effort: str, system: str, tools: Sequence[Mapping[str, Any]],
                 messages: Sequence[Any], max_tokens: int) -> dict[str, Any]:
    return {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "tools": list(tools),
        "tool_choice": {"type": "auto"},
        "messages": list(messages),
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort},
        "cache_control": {"type": "ephemeral"},
        "fallbacks": "default",
        "betas": [FALLBACK_BETA],
    }


def build_sdk_client(api_key: str, *, timeout_seconds: float) -> Any:
    return anthropic.Anthropic(api_key=api_key, timeout=timeout_seconds,
                               max_retries=SDK_MAX_RETRIES)


def _texts(content: object) -> list[str]:
    """Text blocks of one response; after a server-side fallback only the served
    model's blocks (those after the last ``fallback`` block) count."""
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for block in content:
        kind = getattr(block, "type", None)
        if kind == "fallback":
            texts = []
        elif kind == "text":
            value = getattr(block, "text", None)
            if isinstance(value, str) and value.strip():
                texts.append(value.strip())
    return texts


def _tool_input(raw: object) -> object:
    """The tool input as a JSON object; a string is parsed, never matched."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None
    return raw


_ATTEMPT_ITERATIONS = frozenset({"message", "fallback_message"})


def _attempts(message: object, served: str, requested: str) -> list[tuple[str, object]]:
    """(model, usage) per billed attempt of one response.

    After a server-side refusal fallback, ``usage.iterations`` is the per-attempt
    record and the top-level usage covers only the attempt that produced the
    message, so a declined attempt would go uncounted. When the iterations carry
    a ``fallback_message`` entry, every ``message`` / ``fallback_message`` entry is
    counted at its own model (an entry without one ran on the requested model).
    Otherwise the top-level usage is used, exactly as before.
    """
    usage = getattr(message, "usage", None)
    iterations = getattr(usage, "iterations", None)
    if isinstance(iterations, list) and any(
            getattr(item, "type", None) == "fallback_message" for item in iterations):
        attempts: list[tuple[str, object]] = []
        for item in iterations:
            kind = getattr(item, "type", None)
            if kind not in _ATTEMPT_ITERATIONS:
                continue
            model = getattr(item, "model", None)
            if not isinstance(model, str) or not model:
                model = served if kind == "fallback_message" else requested
            attempts.append((model, item))
        return attempts
    return [(served, usage)]


class _Accounting:
    def __init__(self, price_table: Mapping[str, ModelPrice] | None,
                 requested_model: str = "") -> None:
        self.price_table = price_table
        self.requested_model = requested_model
        self.input: int | None = 0
        self.output: int | None = 0
        self.cache_read = 0
        self.cost: Decimal | None = Decimal("0")
        self.models: list[str] = []

    def add(self, message: object) -> None:
        served = getattr(message, "model", None)
        served_model = served if isinstance(served, str) else ""
        if served_model and served_model not in self.models:
            self.models.append(served_model)
        for model, raw in _attempts(message, served_model, self.requested_model):
            usage = _usage(raw)
            for name in ("input", "output"):
                value = usage.get(f"{name}_tokens")
                current = getattr(self, name)
                setattr(self, name,
                        None if current is None or value is None else current + value)
            self.cache_read += usage.get("cache_read_input_tokens") or 0
            cost, status = priced_usage(model, usage, self.price_table)
            self.cost = None if self.cost is None or status != COST_KNOWN or cost is None \
                else self.cost + Decimal(cost)

    def fill(self, result: LoopResult) -> LoopResult:
        result.input_tokens = self.input
        result.output_tokens = self.output
        result.cache_read_input_tokens = self.cache_read
        result.served_models = list(self.models)
        result.cost_usd = None if self.cost is None else str(self.cost)
        result.cost_status = COST_KNOWN if self.cost is not None else COST_UNKNOWN
        return result


def run_tool_loop(
    sdk: Any, *, model: str, effort: str, system: str, tools: Sequence[Mapping[str, Any]],
    user_message: str, dispatch: Dispatch, limits: LoopLimits | None = None,
    timeout_seconds: float, price_table: Mapping[str, ModelPrice] | None = None,
) -> LoopResult:
    limits = limits or LoopLimits()
    timeout = request_timeout_seconds(limits.max_tokens_per_turn, timeout_seconds)
    messages: list[Any] = [{"role": "user", "content": user_message}]
    accounting = _Accounting(price_table, model)
    calls: list[Mapping[str, Any]] = []
    gathered: list[str] = []
    result_chars = 0
    turns = 0

    def finish(status: str, *, answer: str | None = None, message: str | None = None,
               category: str | None = None,
               provider_error: Mapping[str, Any] | None = None) -> LoopResult:
        return accounting.fill(LoopResult(
            status=status, answer=answer, message=message, partial_text="\n\n".join(gathered),
            calls=calls, turns=turns, refusal_category=category,
            provider_error=provider_error,
        ))

    while True:
        if turns >= limits.max_turns:
            return finish(LIMIT, message=f"Stopped: the {limits.max_turns}-turn limit was "
                                         "reached before the model answered.")
        used = accounting.output or 0
        budget = min(limits.max_tokens_per_turn, limits.max_output_tokens_total - used)
        if accounting.output is None or budget < limits.min_turn_tokens:
            return finish(LIMIT, message="Stopped: the per-run output-token limit was reached "
                                         "before the model answered.")
        params = build_params(model=model, effort=effort, system=system, tools=tools,
                              messages=messages, max_tokens=budget)
        try:
            response = sdk.beta.messages.create(**params, timeout=timeout)
        except anthropic.APIError as error:
            mapped: LLMError = _sdk_error(error)
            detail = provider_error_detail(error)
            line = f"Provider error: {mapped.message} API message: {detail['api_message']}"
            if detail["request_id"]:
                line += f" (request id {detail['request_id']})"
            return finish(PROVIDER_ERROR, message=line, provider_error=detail)
        turns += 1
        accounting.add(response)
        stop_reason = str(getattr(response, "stop_reason", None))
        # The stop reason is checked before any content is read.
        if stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            return finish(REFUSED, message="The model declined to answer "
                                           f"(category {category}).",
                          category=category if isinstance(category, str) else None)
        if stop_reason in {"max_tokens", "model_context_window_exceeded"}:
            return finish(LIMIT, message="Stopped: the model reached its output-token limit "
                                         "for one turn before finishing.")
        if stop_reason == "end_turn":
            texts = _texts(getattr(response, "content", None))
            if not texts:
                return finish(INCOMPLETE, message="The model finished without any answer text.")
            return finish(ANSWERED, answer="\n\n".join(texts))
        if stop_reason != "tool_use":
            return finish(INCOMPLETE, message=f"Stopped: unexpected stop reason {stop_reason}.")
        content = getattr(response, "content", None)
        if not isinstance(content, list):
            return finish(INCOMPLETE, message="Stopped: a tool turn carried no content.")
        gathered.extend(_texts(content))
        if accounting.input is None or accounting.input > limits.max_input_tokens_total:
            return finish(LIMIT, message="Stopped: the per-run input-token limit was reached.")
        uses = [block for block in content if getattr(block, "type", None) == "tool_use"]
        if not uses:
            return finish(INCOMPLETE, message="Stopped: tool_use stop without a tool call.")
        results: list[dict[str, Any]] = []
        stop_message: str | None = None
        for block in uses:
            outcome = dispatch(str(getattr(block, "name", "")),
                               _tool_input(getattr(block, "input", None)))
            text = outcome.content
            is_error = outcome.is_error
            record = dict(outcome.record)
            stop_message = stop_message or outcome.stop_run
            if len(text) > limits.max_result_chars:
                text = json.dumps({"error": "RESULT_TOO_LARGE",
                                   "detail": "Narrow the date range and ask again."})
                is_error = True
                record["result"] = "RESULT_TOO_LARGE"
            calls.append(record)
            result_chars += len(text)
            item: dict[str, Any] = {"type": "tool_result", "tool_use_id": block.id,
                                    "content": text}
            if is_error:
                item["is_error"] = True
            results.append(item)
        if stop_message is not None:
            return finish(TOOLS_FAILED, message=stop_message)
        if result_chars > limits.max_result_chars_total:
            return finish(LIMIT, message="Stopped: the tool results of this run exceeded the "
                                         "per-run size limit.")
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": results})
