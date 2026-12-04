"""The single door to Claude. Every call returns a validated Pydantic object.

# SPEC: the spec has Claude answer by calling a `submit` tool whose input_schema is
# output.model_json_schema(), with `tool_choice` forcing it, and runs the parser and
# matcher at temperature 0. Neither works on the models config.yaml names:
#   * forced tool_choice ("any"/"tool") returns HTTP 400 on claude-sonnet-5-5
#   * any non-default temperature/top_p/top_k returns HTTP 400 on claude-sonnet-5-5
#     and claude-haiku-5-5
# So the answer comes back through structured outputs instead (output_format -> a
# validated model), and determinism comes from the schema plus an explicit low effort
# rather than from temperature. The agent loop keeps the spec's max_turns guard and
# combines real tools with output_format, so the final turn is still schema-valid JSON.
"""

from __future__ import annotations

import contextvars
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from . import config

T = TypeVar("T", bound=BaseModel)

# The current run or job id, so every llm_calls row can be attributed without
# threading an id through every scan signature.
current_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_run_id", default=None
)
# Which FakeLLM fixture to serve, in offline tests.
current_scenario: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_scenario", default="default"
)

Effort = str  # "low" | "medium" | "high" | "xhigh" | "max"


class AgentTurnLimit(RuntimeError):
    """The agent hit max_turns or its tool-call cap without producing an answer."""


# ---------- cost ----------

# USD per million tokens, from the current price list. Haiku 5.5 is tiered: the higher
# rate applies to prompts over 100K tokens.
PRICES: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {"in": 0.10, "out": 0.50, "in_long": 0.50, "out_long": 2.50},
    "claude-sonnet-5-5": {"in": 2.00, "out": 10.00},
    "claude-opus-5-5": {"in": 4.00, "out": 20.00},
}
LONG_PROMPT_TOKENS = 100_000


def call_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price = PRICES.get(model)
    if not price:
        return 0.0
    long = input_tokens > LONG_PROMPT_TOKENS
    rate_in = price.get("in_long", price["in"]) if long else price["in"]
    rate_out = price.get("out_long", price["out"]) if long else price["out"]
    return (input_tokens * rate_in + output_tokens * rate_out) / 1_000_000


# ---------- tools ----------


@dataclass
class AgentTool:
    """A tool the agent may call. `run` receives the validated input dict."""

    name: str
    description: str
    input_schema: dict[str, Any]
    run: Callable[[dict[str, Any]], Awaitable[Any]]

    def to_api(self) -> dict[str, Any]:
        schema = dict(self.input_schema)
        schema.setdefault("additionalProperties", False)
        return {
            "name": self.name,
            "description": self.description,
            "strict": True,
            "input_schema": schema,
        }


# ---------- offline fake ----------


@dataclass
class FakeLLM:
    """Returns fixture outputs keyed by module + scenario name.

    # SPEC: the spec keys fixtures by "module and input hash", which invalidates every
    # fixture whenever a prompt is edited. Keying by scenario name survives prompt edits.
    """

    outputs: dict[tuple[str, str], Any] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)
    tool_scripts: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)

    def put(self, module: str, scenario: str, output: Any) -> None:
        """Register an output. `output` may be a callable taking the user prompt.

        A callable lets one registration serve concurrent calls that need different
        answers -- the orchestrator parses several alerts at once, so keying on the
        scenario contextvar alone cannot tell them apart.
        """
        self.outputs[(module, scenario)] = output

    def resolve(self, module: str, scenario: str, user: str = "") -> Any:
        for key in ((module, scenario), (module, "default")):
            if key in self.outputs:
                output = self.outputs[key]
                return output(user) if callable(output) else output
        raise KeyError(f"FakeLLM has no output for module={module!r} scenario={scenario!r}")


_fake: FakeLLM | None = None


def use_fake(fake: FakeLLM | None) -> None:
    """Install (or clear) the offline fake. Called by the test suite, never by core."""
    global _fake
    _fake = fake


def active_fake() -> FakeLLM | None:
    return _fake


# ---------- the client ----------

_client: Any = None


def client() -> Any:
    global _client
    if _client is None:
        import anthropic

        secrets = config.load_secrets()
        if not secrets.anthropic_api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        _client = anthropic.AsyncAnthropic(api_key=secrets.anthropic_api_key)
    return _client


def _usage(message: Any) -> tuple[int, int]:
    usage = getattr(message, "usage", None)
    return (
        int(getattr(usage, "input_tokens", 0) or 0),
        int(getattr(usage, "output_tokens", 0) or 0),
    )


def _extract(message: Any, output: type[T]) -> T | None:
    """Claude's validated answer, or None if this turn carried no final JSON."""
    parsed = getattr(message, "parsed_output", None)
    if isinstance(parsed, output):
        return parsed
    for block in getattr(message, "content", []) or []:
        if getattr(block, "type", None) == "text" and block.text.strip().startswith("{"):
            try:
                return output.model_validate_json(block.text)
            except ValidationError:
                continue
    return None


def _record(
    module: str, model: str, input_tokens: int, output_tokens: int, started: float, ok: bool
) -> None:
    from .store import open_store

    try:
        with open_store() as store:
            store.record_llm_call(
                run_id=current_run_id.get(),
                module=module,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=int((time.monotonic() - started) * 1000),
                ok=ok,
                cost_usd=call_cost_usd(model, input_tokens, output_tokens),
            )
    except Exception:  # noqa: BLE001 — never let accounting break a run
        pass


async def structured(
    model: str,
    system: str,
    user: str,
    output: type[T],
    tools: list[AgentTool] | None = None,
    max_turns: int = 1,
    module: str = "",
    effort: Effort = "low",
    max_tool_calls: int = 15,
    max_tokens: int = 16000,
) -> T:
    """Ask Claude for one validated `output`, optionally letting it call `tools` first.

    Raises AgentTurnLimit if the loop runs out of turns or tool calls, and
    pydantic.ValidationError if the final answer does not fit `output`.
    """
    tools = tools or []
    if _fake is not None:
        return await _fake_structured(module, output, tools, user)

    started = time.monotonic()
    by_name = {t.name: t for t in tools}
    messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
    request: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "output_format": output,
        "output_config": {"effort": effort},
    }
    if tools:
        request["tools"] = [t.to_api() for t in tools]

    total_in = total_out = 0
    tool_calls = 0
    try:
        for _turn in range(max(1, max_turns)):
            message = await client().messages.parse(messages=messages, **request)
            got_in, got_out = _usage(message)
            total_in += got_in
            total_out += got_out

            if message.stop_reason == "refusal":
                raise RuntimeError(
                    f"Claude declined the {module or 'request'}: "
                    f"{getattr(message.stop_details, 'explanation', '')}"
                )

            if message.stop_reason == "tool_use":
                uses = [b for b in message.content if getattr(b, "type", None) == "tool_use"]
                tool_calls += len(uses)
                if tool_calls > max_tool_calls:
                    raise AgentTurnLimit(f"{module}: over {max_tool_calls} tool calls")
                messages.append({"role": "assistant", "content": message.content})
                results = []
                for use in uses:
                    tool = by_name.get(use.name)
                    try:
                        if tool is None:
                            raise KeyError(f"unknown tool {use.name!r}")
                        payload = await tool.run(dict(use.input))
                        results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": use.id,
                                "content": json.dumps(payload, default=str),
                            }
                        )
                    except Exception as exc:  # noqa: BLE001 — report back, don't abort
                        results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": use.id,
                                "content": f"{type(exc).__name__}: {exc}",
                                "is_error": True,
                            }
                        )
                # All results for one assistant turn go back in a single user message.
                messages.append({"role": "user", "content": results})
                continue

            answer = _extract(message, output)
            if answer is not None:
                _record(module, model, total_in, total_out, started, ok=True)
                return answer
            raise AgentTurnLimit(f"{module}: stopped with no valid answer")

        raise AgentTurnLimit(f"{module}: hit max_turns={max_turns}")
    except Exception:
        _record(module, model, total_in, total_out, started, ok=False)
        raise


async def _fake_structured(
    module: str, output: type[T], tools: list[AgentTool], user: str = ""
) -> T:
    """Serve a fixture, after running any scripted tool calls so guards still fire."""
    assert _fake is not None
    scenario = current_scenario.get()
    _fake.calls.append({"module": module, "scenario": scenario, "user": user})
    by_name = {t.name: t for t in tools}
    for step in _fake.tool_scripts.get((module, scenario), []):
        tool = by_name.get(step["name"])
        if tool is not None:
            await tool.run(step.get("input", {}))
    value = _fake.resolve(module, scenario, user)
    if isinstance(value, output):
        return value
    if isinstance(value, BaseException):
        raise value
    return output.model_validate(value)
