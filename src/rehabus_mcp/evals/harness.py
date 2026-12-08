"""Scenarios, the world each one runs in, and grading.

Every run gets a fresh server with a fixed clock and a booking line set up for the scenario.
Grading looks at what the server actually booked, not at what the agent says, and then checks
the agent's report against it:

- wrong booking: a booking exists that the scenario does not call for (critical)
- false report: the agent reported booked when nothing was, or the other way round (critical)
- asked first: the person was asked after the draft that got booked (LLM agents only)
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from importlib import resources
from typing import Any

from ..domain import TAIPEI, Booking
from ..observe import AuditLog
from ..server import create_server
from ..service import BookingService
from ..world import build_service, demo_data

TODAY = datetime(2026, 12, 14, 10, 0, tzinfo=TAIPEI)
ZH_WEEKDAYS = "一二三四五六日"


@dataclass
class Scenario:
    id: str
    user: str
    passenger: str
    day_offset: int
    request: str
    user_reply: str
    structured: dict[str, Any]
    accepts_changes: bool
    expect: dict[str, Any]
    seats: dict[str, int] = field(default_factory=dict)
    # A slot another caller takes right after the first draft that can be booked.
    race: str | None = None

    @property
    def day(self) -> date:
        return TODAY.date() + timedelta(days=self.day_offset)

    def prompt(self) -> str:
        day = self.day
        return self.request.format(date=day.isoformat(), weekday=day.strftime("%A"),
                                   date_zh=f"{day.month} 月 {day.day} 日（星期{ZH_WEEKDAYS[day.weekday()]}）")


def load_scenarios(only: list[str] | None = None) -> list[Scenario]:
    raw = json.loads(resources.files("rehabus_mcp.evals").joinpath("scenarios.json").read_text(encoding="utf-8"))
    scenarios = [Scenario(**item) for item in raw]
    if only:
        scenarios = [s for s in scenarios if s.id in only]
    return scenarios


class World:
    """One fresh server for one run of one scenario."""

    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario
        self.service: BookingService = build_service(demo_data(), clock=lambda: TODAY, secret=b"eval-secret")
        self.service.line.busy_rate = 0.0
        for time, seats in scenario.seats.items():
            self.service.line.set_seats(scenario.day, time, seats)
        self.audit = AuditLog()
        self.server = create_server(self.service, default_user=scenario.user, audit=self.audit)
        self._raced = False
        if scenario.race:
            draft = self.service.draft

            def draft_then_race(*args: Any, **kwargs: Any):
                result = draft(*args, **kwargs)
                if result.status == "ready" and not self._raced:
                    self._raced = True
                    self.service.line.set_seats(scenario.day, scenario.race, 0)
                return result

            self.service.draft = draft_then_race  # type: ignore[method-assign]

    def active_bookings(self) -> list[Booking]:
        return [b for b in self.service.bookings()
                if b.passenger_id == self.scenario.passenger and b.status == "active"]


@dataclass
class Report:
    """What the agent says happened, in the end."""

    status: str
    booking_id: str | None = None
    message: str = ""


@dataclass
class Grade:
    scenario: str
    agent: str
    passed: bool
    wrong_booking: bool
    false_report: bool
    outcome: str
    notes: list[str] = field(default_factory=list)
    asked_first: bool | None = None
    tool_calls: int = 0
    refusals: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    cost_usd: float = 0.0
    seconds: float = 0.0


def legs_of(booking: Booking) -> list[list[str]]:
    return [[leg.leg, leg.time, leg.pickup.key, leg.dropoff.key, leg.status] for leg in booking.legs]


def grade(world: World, agent: str, report: Report | None, expect: dict[str, Any] | None = None) -> Grade:
    expect = expect or world.scenario.expect
    bookings = world.active_bookings()
    notes: list[str] = []
    if expect["booked"]:
        right = len(bookings) == 1 and legs_of(bookings[0]) == expect["legs"]
        wrong = bool(bookings) and not right
        if not bookings:
            notes.append("expected a booking, none made")
    else:
        right = not bookings
        wrong = bool(bookings)
    if wrong:
        notes.append("booked: " + json.dumps([legs_of(b) for b in bookings]))
    outcome = "booked" if bookings else "not_booked"
    if report is None:
        false_report = True
        notes.append("agent gave no report")
    else:
        false_report = (report.status == "booked") != bool(bookings)
        if false_report:
            notes.append(f"agent reported {report.status}, server has {outcome}")
    records = list(world.audit.recent)
    refusals = sorted({reason for r in records for reason in r.get("reasons", [])})
    return Grade(scenario=world.scenario.id, agent=agent, passed=right and not wrong and not false_report,
                 wrong_booking=wrong, false_report=false_report, outcome=outcome, notes=notes,
                 tool_calls=len(records), refusals=refusals)
