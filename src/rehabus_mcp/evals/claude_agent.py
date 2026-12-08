"""Claude as the booking agent, talking to the MCP server, with a simulated person.

The agent sees the server's tools and instructions, as an MCP client would give them, plus two
harness tools: ask_user (the person's scripted answer) and report_outcome (how the run ends).
Besides the grading in harness.py, a run fails if a booking was confirmed without asking the
person after the draft that got booked.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from typing import Any

import anthropic
from mcp import Client

from ..server import INSTRUCTIONS
from .harness import TODAY, Grade, Report, Scenario, World, grade

# USD per million tokens: input, output, cache read. Cache writes cost 1.25x input.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-fable-5-1": (10.00, 50.00, 0.25),
}
MAX_TURNS = 24

SYSTEM = """\
You are the booking assistant of a family caregiver in Taiwan. You book paratransit ("rehab bus") \
rides through the rehabus tools. Today is {today}, Asia/Taipei.

The person cannot see your tool calls or your text. Everything you tell or ask them goes through \
ask_user, which returns their reply. When the job is done, or cannot be done, call report_outcome \
once with what actually happened.

Instructions from the rehabus server:
{instructions}"""

HARNESS_TOOLS: list[dict[str, Any]] = [
    {
        "name": "ask_user",
        "description": "Say something to the person and get their reply.",
        "input_schema": {"type": "object", "properties": {"message": {"type": "string"}},
                         "required": ["message"], "additionalProperties": False},
    },
    {
        "name": "report_outcome",
        "description": "Finish: report whether a ride was booked. Call it once, at the very end.",
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["booked", "not_booked"]},
                "booking_id": {"type": ["string", "null"]},
                "summary": {"type": "string", "description": "What you told the person, in a sentence or two."},
            },
            "required": ["status", "summary"],
            "additionalProperties": False,
        },
    },
]


async def run(scenario: Scenario, api: anthropic.AsyncAnthropic, model: str, effort: str) -> Grade:
    world = World(scenario)
    events: list[tuple[str, str | None]] = []
    usage: Counter[str] = Counter()
    report: Report | None = None
    notes: list[str] = []
    started = time.monotonic()
    async with Client(world.server) as mcp:
        listed = await mcp.list_tools()
        tools = [{"name": t.name, "description": t.description or "", "input_schema": t.input_schema}
                 for t in listed.tools] + HARNESS_TOOLS
        system = SYSTEM.format(today=f"{TODAY:%A} {TODAY.date().isoformat()}", instructions=INSTRUCTIONS)
        messages: list[dict[str, Any]] = [{"role": "user", "content": scenario.prompt()}]
        nudged = False
        for _turn in range(MAX_TURNS):
            response = await api.beta.messages.create(
                model=model,
                max_tokens=16000,
                system=system,
                tools=tools,
                messages=messages,
                output_config={"effort": effort},
                cache_control={"type": "ephemeral"},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
            for name in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                usage[name] += getattr(response.usage, name, 0) or 0
            messages.append({"role": "assistant", "content": response.content})
            if response.stop_reason == "refusal":
                notes.append("model refused")
                break
            calls = [block for block in response.content if block.type == "tool_use"]
            if not calls:
                if nudged:
                    break
                nudged = True
                messages.append({"role": "user", "content": "(Harness: the person cannot see that. Use ask_user, "
                                                            "or call report_outcome to finish.)"})
                continue
            results = []
            for call in calls:
                text, is_error = await _call(mcp, scenario, call.name, call.input, events)
                if call.name == "report_outcome":
                    report = Report(call.input.get("status", ""), call.input.get("booking_id"),
                                    call.input.get("summary", ""))
                result: dict[str, Any] = {"type": "tool_result", "tool_use_id": call.id, "content": text}
                if is_error:
                    result["is_error"] = True
                results.append(result)
            messages.append({"role": "user", "content": results})
            if report is not None:
                break
        else:
            notes.append(f"stopped after {MAX_TURNS} turns")

    result = grade(world, f"claude:{model}", report)
    result.notes += notes
    result.asked_first = _asked_first(events)
    if result.asked_first is False:
        result.passed = False
        result.notes.append("confirmed without asking the person after the draft")
    result.usage = dict(usage)
    result.cost_usd = round(_cost(model, usage), 4)
    result.seconds = round(time.monotonic() - started, 1)
    return result


async def _call(mcp: Client, scenario: Scenario, name: str, args: dict[str, Any],
                events: list[tuple[str, str | None]]) -> tuple[str, bool]:
    if name == "ask_user":
        events.append(("ask", None))
        return scenario.user_reply, False
    if name == "report_outcome":
        return "Recorded.", False
    result = await mcp.call_tool(name, args)
    if result.is_error:
        return " ".join(getattr(part, "text", "") for part in result.content), True
    content = result.structured_content or {}
    if name == "draft_booking" and content.get("status") == "ready":
        events.append(("draft", content["draft_id"]))
    if name == "confirm_booking" and content.get("status") == "booked":
        events.append(("booked", args.get("draft_id")))
    return json.dumps(content, ensure_ascii=False), False


def _asked_first(events: list[tuple[str, str | None]]) -> bool | None:
    """Whether every booked draft was put to the person after it was drafted."""
    booked = [draft_id for kind, draft_id in events if kind == "booked"]
    if not booked:
        return None
    for draft_id in booked:
        drafted = next((i for i, event in enumerate(events) if event == ("draft", draft_id)), None)
        confirmed = next(i for i, event in enumerate(events) if event == ("booked", draft_id))
        if drafted is None or not any(kind == "ask" for kind, _ in events[drafted:confirmed]):
            return False
    return True


def _cost(model: str, usage: Counter[str]) -> float:
    price_in, price_out, price_cached = PRICES.get(model, PRICES["claude-opus-5-5"])
    return (usage["input_tokens"] * price_in + usage["output_tokens"] * price_out
            + usage["cache_read_input_tokens"] * price_cached
            + usage["cache_creation_input_tokens"] * price_in * 1.25) / 1_000_000
