"""Ask a plain-English question about the Paper lab; Claude answers from read-only tools.

Usage (advisor container, workdir /app/backend):

    python -m scripts.explain --question "Why did we sell TMO?"
    python -m scripts.explain --question "What are we holding?" --json

Claude may call only the fixed read-only query tools in
``swing_trading_assistant.explain``; it cannot write, place orders or send mail.
The command writes nothing (no audit row, no usage ledger row, no file). It needs
LLM_PROVIDER=anthropic, ANTHROPIC_API_KEY, OPENAI_RESEARCH_ENABLED=true (the
model-call gate) and DATABASE_URL; model and effort are the advisor's
(ADVISOR_MODEL / ADVISOR_EFFORT, default claude-opus-5-5 / medium). Each question
costs API credit. This explains the lab; it is not advice.

Exit codes: 0 answered; 2 configuration error; 3 the model declined; 4 a limit
stopped the run; 5 provider error; 6 the run ended without an answer; 7 two database
queries in a row failed or timed out, which stopped the run.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, TextIO

from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.explain import (
    READ_ONLY_CONNECT_ARGS,
    SYSTEM_PROMPT,
    Executor,
    ToolContext,
    make_dispatcher,
    plain,
    read_only_executor,
    tool_definitions,
    user_message,
)
from swing_trading_assistant.llm.tool_loop import (
    ANSWERED,
    LIMIT,
    PROVIDER_ERROR,
    REFUSED,
    TOOLS_FAILED,
    LoopLimits,
    LoopResult,
    build_sdk_client,
    run_tool_loop,
)

MAX_QUESTION_CHARS = 1_000
EXIT_CODES = {ANSWERED: 0, REFUSED: 3, LIMIT: 4, PROVIDER_ERROR: 5, TOOLS_FAILED: 7}
CONFIG_ERROR = 2
INCOMPLETE_EXIT = 6


def _question(value: str) -> str:
    value = " ".join(value.split())
    if not value:
        raise argparse.ArgumentTypeError("--question must not be empty")
    if len(value) > MAX_QUESTION_CHARS:
        raise argparse.ArgumentTypeError(f"--question is limited to {MAX_QUESTION_CHARS} "
                                         "characters")
    return value


def sources(result: LoopResult) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """(executed, rejected) tool calls, built from what the dispatcher recorded."""
    executed = [call for call in result.calls if call.get("result") == "OK"]
    rejected = [call for call in result.calls if call.get("result") != "OK"]
    return executed, rejected


def _usage_line(result: LoopResult, requested_model: str) -> str:
    served = ", ".join(result.served_models) or requested_model
    tokens_in = "unknown" if result.input_tokens is None else f"{result.input_tokens:,}"
    tokens_out = "unknown" if result.output_tokens is None else f"{result.output_tokens:,}"
    cost = ("unknown" if result.cost_usd is None
            else f"${float(result.cost_usd):.4f} (estimate)")
    return (f"Model {served} | {result.turns} turn(s) | tokens in {tokens_in} "
            f"(cache read {result.cache_read_input_tokens:,}) out {tokens_out} | cost {cost}")


def render_text(result: LoopResult, requested_model: str) -> str:
    lines: list[str] = []
    if result.status == ANSWERED and result.answer:
        lines.append(result.answer)
    else:
        lines.append(result.message or "No answer.")
        if result.partial_text:
            lines += ["", "What the model had written before it stopped:", result.partial_text]
    executed, rejected = sources(result)
    lines += ["", "Sources"]
    if not executed:
        lines.append("  (no tool was run)")
    for number, call in enumerate(executed, 1):
        arguments = json.dumps(call.get("arguments") or {}, sort_keys=True)
        truncated = ", truncated" if call.get("truncated") else ""
        lines.append(f"  {number}. {call['tool']} {arguments} -> {call.get('rows')} rows"
                     f"{truncated}")
    if rejected:
        reasons = ", ".join(f"{call.get('tool')}: {call.get('result')}" for call in rejected)
        lines.append(f"  Not run ({len(rejected)}): {reasons}")
    lines += ["", _usage_line(result, requested_model)]
    return "\n".join(lines)


def render_json(result: LoopResult, requested_model: str) -> dict[str, Any]:
    executed, rejected = sources(result)
    return {
        "status": result.status,
        "answer": result.answer,
        "message": result.message,
        "partial_text": result.partial_text or None,
        "sources": plain(executed),
        "rejected_calls": plain(rejected),
        "turns": result.turns,
        "model_requested": requested_model,
        "models_served": result.served_models,
        "usage": {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                  "cache_read_input_tokens": result.cache_read_input_tokens},
        "cost_usd": result.cost_usd,
        "cost_status": result.cost_status,
        "refusal_category": result.refusal_category,
        "provider_error": (None if result.provider_error is None
                           else dict(result.provider_error)),
    }


def _fail(message: str, out: TextIO, as_json: bool) -> int:
    if as_json:
        out.write(json.dumps({"status": "CONFIGURATION_ERROR", "message": message}) + "\n")
    else:
        out.write(message + "\n")
    return CONFIG_ERROR


def main(
    argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
    sdk_client: Any = None, executor: Executor | None = None, now: datetime | None = None,
    out: TextIO | None = None, limits: LoopLimits | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--question", required=True, type=_question)
    parser.add_argument("--json", action="store_true", help="Print one JSON object")
    args = parser.parse_args(argv)
    out = out or sys.stdout
    try:
        settings = Settings.from_env(env)
        route = settings.llm_route("advisor")
        prices = settings.model_price_table
    except ConfigurationError as error:
        return _fail(f"Configuration error: {error}", out, args.json)
    if route is None or route.provider != "anthropic":
        return _fail("The explain command supports only LLM_PROVIDER=anthropic.", out, args.json)
    if not settings.openai_research_enabled:
        return _fail("Model calls are disabled (OPENAI_RESEARCH_ENABLED is not true).", out,
                     args.json)
    if sdk_client is None and not settings.anthropic_api_key:
        return _fail("ANTHROPIC_API_KEY is required.", out, args.json)
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    engine = None
    if executor is None:
        from swing_trading_assistant.database import build_session_factory

        factory = build_session_factory(settings, connect_args=READ_ONLY_CONNECT_ARGS)
        engine = factory.kw.get("bind")
        executor = read_only_executor(factory)
    sdk = sdk_client or build_sdk_client(str(settings.anthropic_api_key),
                                         timeout_seconds=settings.llm_request_timeout_seconds)
    try:
        result = run_tool_loop(
            sdk, model=route.model, effort=route.effort, system=SYSTEM_PROMPT,
            tools=tool_definitions(), user_message=user_message(args.question, moment),
            dispatch=make_dispatcher(executor, ToolContext(
                now=moment, dividend_source=settings.benchmark_dividend_source)),
            limits=limits, timeout_seconds=settings.llm_request_timeout_seconds,
            price_table=prices,
        )
    finally:
        if sdk_client is None:
            sdk.close()
        if engine is not None:
            engine.dispose()
    if args.json:
        out.write(json.dumps(render_json(result, route.model), sort_keys=True) + "\n")
    else:
        out.write(render_text(result, route.model) + "\n")
    return EXIT_CODES.get(result.status, INCOMPLETE_EXIT)


if __name__ == "__main__":
    sys.exit(main())
