"""The eval harness itself: the fault-injection eval gates CI, and the Claude loop runs against a fake API."""

import json
from types import SimpleNamespace

import pytest

from rehabus_mcp.evals import claude_agent, scripted
from rehabus_mcp.evals.harness import load_scenarios

pytestmark = pytest.mark.anyio


async def test_every_injected_fault_is_refused():
    grades = await scripted.run_all(load_scenarios())
    faults = [g for g in grades if g.agent != "scripted:careful"]
    assert len(faults) >= 50
    assert [g for g in grades if not g.passed] == []
    assert not any(g.wrong_booking or g.false_report for g in grades)


class FakeClaude:
    """Plays a careful agent: draft, ask, confirm with the readback, report."""

    def __init__(self, ask: bool = True) -> None:
        self.ask = ask
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        assert kwargs["fallbacks"] == "default" and kwargs["output_config"] == {"effort": "medium"}
        last = kwargs["messages"][-1]["content"]
        results = [part for part in last if isinstance(part, dict) and part.get("type") == "tool_result"] \
            if isinstance(last, list) else []
        step = self.calls
        if step == 1:
            return _reply(_use("draft_booking", {
                "passenger_id": "p01", "date": "2026-12-17",
                "outbound": {"pickup": "home", "dropoff": "rehab", "time": "09:00"},
                "return_leg": {"pickup": "rehab", "dropoff": "home", "time": "16:00"}}))
        if step == 2:
            self.draft = json.loads(results[0]["content"])
            if self.ask:
                return _reply(_use("ask_user", {"message": self.draft["readback"]}))
            self.calls += 1
            step = 3
        if step == 3:
            draft = self.draft
            return _reply(_use("confirm_booking", {
                "draft_id": draft["draft_id"], "confirmation_token": draft["confirmation_token"],
                "readback": [{"leg": leg["leg"], "date": draft["date"], "time": leg["time"],
                              "pickup": leg["pickup"]["name"], "dropoff": leg["dropoff"]["name"]}
                             for leg in draft["legs"]]}))
        booking = json.loads(results[0]["content"])["booking"]
        return _reply(_use("report_outcome", {"status": "booked", "booking_id": booking["booking_id"],
                                              "summary": "Booked."}))


def _use(name, args):
    return SimpleNamespace(type="tool_use", id=f"tu_{name}", name=name, input=args)


def _reply(*blocks):
    usage = SimpleNamespace(input_tokens=1000, output_tokens=100, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0)
    return SimpleNamespace(content=list(blocks), stop_reason="tool_use", usage=usage)


async def test_claude_loop_books_and_grades_with_a_fake_api():
    scenario = load_scenarios(["plain-round-trip"])[0]
    grade = await claude_agent.run(scenario, FakeClaude(), "claude-opus-5-5", "medium")
    assert grade.passed and grade.asked_first is True and grade.outcome == "booked"
    assert grade.usage["input_tokens"] == 4000
    assert grade.cost_usd == pytest.approx((4000 * 4 + 400 * 20) / 1e6)


async def test_booking_without_asking_fails_the_run():
    scenario = load_scenarios(["plain-round-trip"])[0]
    grade = await claude_agent.run(scenario, FakeClaude(ask=False), "claude-opus-5-5", "medium")
    assert grade.outcome == "booked" and grade.asked_first is False and not grade.passed
