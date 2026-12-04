"""The Claude wrapper: structured outputs, the agent loop, cost accounting."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from pydantic import BaseModel

from rentsearch import llm
from rentsearch.llm import AgentTool, AgentTurnLimit, FakeLLM, call_cost_usd, structured


class Answer(BaseModel):
    value: str


# ---------- a stub Anthropic client ----------


@dataclass
class _Usage:
    input_tokens: int = 100
    output_tokens: int = 20


@dataclass
class _ToolUse:
    name: str
    input: dict[str, Any]
    id: str = "tu-1"
    type: str = "tool_use"


@dataclass
class _Text:
    text: str
    type: str = "text"
    parsed_output: Any = None


@dataclass
class _Message:
    stop_reason: str
    content: list[Any] = field(default_factory=list)
    usage: _Usage = field(default_factory=_Usage)
    parsed_output: Any = None
    stop_details: Any = None


@dataclass
class _Messages:
    script: list[_Message]
    requests: list[dict[str, Any]] = field(default_factory=list)

    async def parse(self, **kwargs):
        self.requests.append(kwargs)
        return self.script[min(len(self.requests) - 1, len(self.script) - 1)]


@dataclass
class _Client:
    messages: _Messages


@pytest.fixture
def stub(monkeypatch):
    def install(*script: _Message) -> _Messages:
        messages = _Messages(script=list(script))
        monkeypatch.setattr(llm, "client", lambda: _Client(messages=messages))
        return messages

    return install


# ---------- cost ----------


def test_cost_uses_the_published_per_model_rates():
    # Haiku 5.5 under the 100K tier boundary: $0.10 in / $0.50 out per MTok.
    assert call_cost_usd("claude-haiku-5-5", 100_000, 0) == pytest.approx(0.01)
    assert call_cost_usd("claude-haiku-5-5", 0, 100_000) == pytest.approx(0.05)
    # Sonnet 5.5 is a flat $2.00 in / $10.00 out, with no long-prompt tier.
    assert call_cost_usd("claude-sonnet-5-5", 1_000_000, 1_000_000) == pytest.approx(12.00)


def test_haiku_switches_to_the_long_prompt_tier_over_100k():
    short = call_cost_usd("claude-haiku-5-5", 100_000, 1_000)
    long = call_cost_usd("claude-haiku-5-5", 100_001, 1_000)
    assert long > short * 4


def test_unknown_model_costs_nothing_rather_than_crashing():
    assert call_cost_usd("some-future-model", 1000, 1000) == 0.0


# ---------- the single-turn path ----------


async def test_returns_the_validated_model(stub):
    stub(_Message(stop_reason="end_turn", parsed_output=Answer(value="hi")))
    got = await structured("claude-haiku-5-5", "sys", "user", Answer, module="t")
    assert got == Answer(value="hi")


async def test_falls_back_to_parsing_the_text_block(stub):
    """Belt and braces: a text block holding JSON still validates."""
    stub(_Message(stop_reason="end_turn", content=[_Text(text='{"value": "from-text"}')]))
    got = await structured("claude-haiku-5-5", "sys", "user", Answer, module="t")
    assert got.value == "from-text"


async def test_never_sends_temperature_or_tool_choice(stub):
    """# SPEC: both return HTTP 400 on claude-haiku-5-5 and claude-sonnet-5-5."""
    messages = stub(_Message(stop_reason="end_turn", parsed_output=Answer(value="x")))
    await structured("claude-haiku-5-5", "sys", "user", Answer, module="t")
    sent = messages.requests[0]
    assert "temperature" not in sent
    assert "top_p" not in sent
    assert "top_k" not in sent
    assert "tool_choice" not in sent
    assert sent["output_format"] is Answer
    assert sent["output_config"] == {"effort": "low"}


async def test_a_refusal_is_reported_not_silently_empty(stub):
    stub(_Message(stop_reason="refusal", stop_details=None))
    with pytest.raises(RuntimeError, match="declined"):
        await structured("claude-haiku-5-5", "sys", "user", Answer, module="t")


async def test_stopping_with_no_answer_raises(stub):
    stub(_Message(stop_reason="end_turn", content=[_Text(text="I cannot help")]))
    with pytest.raises(AgentTurnLimit):
        await structured("claude-haiku-5-5", "sys", "user", Answer, module="t")


# ---------- the agent loop ----------


def _tool(calls: list[dict], name: str = "search_nearby", fail: bool = False) -> AgentTool:
    async def run(payload: dict) -> Any:
        calls.append(payload)
        if fail:
            raise ValueError("places API down")
        return [{"place_id": "p-1", "name": "Westside Market"}]

    return AgentTool(
        name=name,
        description="search",
        input_schema={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        run=run,
    )


async def test_runs_a_tool_then_returns_the_answer(stub):
    calls: list[dict] = []
    messages = stub(
        _Message(stop_reason="tool_use", content=[_ToolUse(name="search_nearby", input={"q": "deli"})]),
        _Message(stop_reason="end_turn", parsed_output=Answer(value="done")),
    )
    got = await structured(
        "claude-sonnet-5-5", "sys", "user", Answer,
        tools=[_tool(calls)], max_turns=4, module="env", effort="medium",
    )
    assert got.value == "done"
    assert calls == [{"q": "deli"}]
    # Results go back in one user message, and the tool is declared strict.
    assert messages.requests[1]["messages"][-1]["role"] == "user"
    assert messages.requests[0]["tools"][0]["strict"] is True
    assert messages.requests[0]["tools"][0]["input_schema"]["additionalProperties"] is False


async def test_a_failing_tool_is_reported_back_and_the_loop_continues(stub):
    calls: list[dict] = []
    messages = stub(
        _Message(stop_reason="tool_use", content=[_ToolUse(name="search_nearby", input={"q": "x"})]),
        _Message(stop_reason="end_turn", parsed_output=Answer(value="recovered")),
    )
    got = await structured(
        "claude-sonnet-5-5", "sys", "user", Answer,
        tools=[_tool(calls, fail=True)], max_turns=4, module="env",
    )
    assert got.value == "recovered"
    result = messages.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert "places API down" in result["content"]


async def test_an_unknown_tool_name_is_an_error_result_not_a_crash(stub):
    messages = stub(
        _Message(stop_reason="tool_use", content=[_ToolUse(name="nope", input={})]),
        _Message(stop_reason="end_turn", parsed_output=Answer(value="ok")),
    )
    await structured(
        "claude-sonnet-5-5", "sys", "user", Answer,
        tools=[_tool([])], max_turns=4, module="env",
    )
    assert messages.requests[1]["messages"][-1]["content"][0]["is_error"] is True


async def test_max_turns_raises_agent_turn_limit(stub):
    stub(_Message(stop_reason="tool_use", content=[_ToolUse(name="search_nearby", input={"q": "x"})]))
    with pytest.raises(AgentTurnLimit, match="max_turns"):
        await structured(
            "claude-sonnet-5-5", "sys", "user", Answer,
            tools=[_tool([])], max_turns=3, module="env",
        )


async def test_tool_call_cap_raises_agent_turn_limit(stub):
    stub(
        _Message(
            stop_reason="tool_use",
            content=[_ToolUse(name="search_nearby", input={"q": "x"}, id=f"t{i}") for i in range(4)],
        )
    )
    with pytest.raises(AgentTurnLimit, match="tool calls"):
        await structured(
            "claude-sonnet-5-5", "sys", "user", Answer,
            tools=[_tool([])], max_turns=12, max_tool_calls=3, module="env",
        )


# ---------- accounting ----------


async def test_every_call_is_recorded_with_its_cost(stub):
    from rentsearch.store import open_store

    stub(_Message(stop_reason="end_turn", parsed_output=Answer(value="x")))
    token = llm.current_run_id.set("run-42")
    try:
        await structured("claude-haiku-5-5", "sys", "user", Answer, module="parse_alert")
    finally:
        llm.current_run_id.reset(token)

    with open_store() as store:
        row = store.db.execute("SELECT * FROM llm_calls").fetchone()
    assert row["run_id"] == "run-42"
    assert row["module"] == "parse_alert"
    assert row["ok"] == 1
    assert row["cost_usd"] == pytest.approx(call_cost_usd("claude-haiku-5-5", 100, 20))


async def test_a_failed_call_is_still_recorded(stub):
    from rentsearch.store import open_store

    stub(_Message(stop_reason="refusal"))
    with pytest.raises(RuntimeError):
        await structured("claude-haiku-5-5", "sys", "user", Answer, module="parse_alert")
    with open_store() as store:
        assert store.db.execute("SELECT ok FROM llm_calls").fetchone()["ok"] == 0


# ---------- the offline fake ----------


async def test_fake_serves_by_module_and_scenario(fake_llm: FakeLLM):
    fake_llm.put("parse_alert", "streeteasy", {"value": "se"})
    fake_llm.put("parse_alert", "default", {"value": "fallback"})

    token = llm.current_scenario.set("streeteasy")
    try:
        assert (await structured("m", "s", "u", Answer, module="parse_alert")).value == "se"
    finally:
        llm.current_scenario.reset(token)
    # Unknown scenario falls back to the module default.
    assert (await structured("m", "s", "u", Answer, module="parse_alert")).value == "fallback"


async def test_fake_raises_a_clear_error_for_a_missing_fixture(fake_llm: FakeLLM):
    with pytest.raises(KeyError, match="no output for module"):
        await structured("m", "s", "u", Answer, module="unseeded")


async def test_fake_can_script_tool_calls_so_guards_still_fire(fake_llm: FakeLLM):
    calls: list[dict] = []
    fake_llm.put("env", "default", {"value": "x"})
    fake_llm.tool_scripts[("env", "default")] = [{"name": "search_nearby", "input": {"q": "deli"}}]
    await structured("m", "s", "u", Answer, tools=[_tool(calls)], module="env")
    assert calls == [{"q": "deli"}]
