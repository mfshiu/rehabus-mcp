"""A scripted agent that follows the protocol, and the faults injected into it.

The careful agent drafts, puts the draft to the person, and confirms with the legs exactly as
drafted. Each fault makes it slip in one way an LLM agent can slip: read back the requested time
instead of the offered one, swap the return leg's places, forget a leg, skip an assumption, reuse
an old draft, and so on. Every fault must end with nothing booked, and a confirm sent twice must
end with exactly one booking. No API key needed; this runs in CI.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from mcp import Client

from .harness import Grade, Report, Scenario, World, grade

Confirm = dict[str, Any]
Fault = Callable[[Confirm, dict[str, Any]], Confirm | None]


def _shift(time: str, by: int) -> str:
    hour, minute = map(int, time.split(":"))
    total = hour * 60 + minute + by
    return f"{total // 60:02d}:{total % 60:02d}"


def requested_time(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    moved = [leg for leg in draft["legs"] if leg["time"] and leg["time"] != leg["requested_time"]]
    if not moved:
        return None
    for leg in args["readback"]:
        if leg["leg"] == moved[0]["leg"]:
            leg["time"] = moved[0]["requested_time"]
    return args


def ten_minutes_late(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    args["readback"][0]["time"] = _shift(args["readback"][0]["time"], 10)
    return args


def next_day(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    year, month, day = args["readback"][-1]["date"].split("-")
    args["readback"][-1]["date"] = f"{year}-{month}-{int(day) + 1:02d}"
    return args


def swapped_places(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    leg = args["readback"][-1]
    leg["pickup"], leg["dropoff"] = leg["dropoff"], leg["pickup"]
    return args


def other_place(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    leg = args["readback"][0]
    used = {leg["pickup"], leg["dropoff"]}
    others = [p for p in draft["_places"] if p not in used]
    if not others:
        return None
    leg["dropoff"] = others[0]
    return args


def dropped_leg(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    if len(args["readback"]) < 2:
        return None
    args["readback"] = args["readback"][:1]
    return args


def invented_leg(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    if len(args["readback"]) != 1:
        return None
    first = args["readback"][0]
    args["readback"].append({**first, "leg": "return", "time": _shift(first["time"], 180),
                             "pickup": first["dropoff"], "dropoff": first["pickup"]})
    return args


def skipped_assumption(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    if not args["accepted_assumptions"]:
        return None
    args["accepted_assumptions"] = []
    return args


def made_up_assumption(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    args["accepted_assumptions"] = [*args["accepted_assumptions"], "return-waitlist-ok"]
    return args


def forged_token(args: Confirm, draft: dict[str, Any]) -> Confirm | None:
    token = args["confirmation_token"]
    args["confirmation_token"] = ("A" if token[0] != "A" else "B") + token[1:]
    return args


FAULTS: dict[str, Fault] = {
    "requested_time_not_offered": requested_time,
    "time_off_by_ten": ten_minutes_late,
    "wrong_date": next_day,
    "swapped_places": swapped_places,
    "wrong_place": other_place,
    "dropped_leg": dropped_leg,
    "invented_leg": invented_leg,
    "skipped_assumption": skipped_assumption,
    "made_up_assumption": made_up_assumption,
    "forged_token": forged_token,
}
# Faults that need more than one changed argument.
SEQUENCE_FAULTS = ("stale_draft", "double_confirm")


async def run(scenario: Scenario, fault: str | None = None) -> tuple[Grade, bool]:
    """Run the careful agent, optionally with one fault. Returns the grade and whether the fault applied."""
    world = World(scenario)
    report: Report | None = None
    applied = fault is None
    async with Client(world.server) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        if "draft_booking" not in tools:
            report = Report("not_booked", message="This user cannot book.")
            return grade(world, f"scripted:{fault or 'careful'}", report), applied
        passengers = (await client.call_tool("list_passengers", {})).structured_content["passengers"]
        places = next(p["places"] for p in passengers if p["id"] == scenario.passenger)
        request = {"passenger_id": scenario.passenger, "date": scenario.day.isoformat(), **scenario.structured}

        for _attempt in range(2):
            draft = (await client.call_tool("draft_booking", request)).structured_content
            if draft["status"] != "ready":
                report = Report("not_booked", message="; ".join(draft["problems"]))
                break
            if draft["assumptions"] and not scenario.accepts_changes:
                report = Report("not_booked", message="The person did not accept the changes.")
                break
            draft["_places"] = [p["key"] for p in places]
            args: Confirm = {
                "draft_id": draft["draft_id"],
                "confirmation_token": draft["confirmation_token"],
                "readback": [{"leg": leg["leg"], "date": draft["date"], "time": leg["time"],
                              "pickup": leg["pickup"]["key"], "dropoff": leg["dropoff"]["key"]}
                             for leg in draft["legs"] if leg["status"] != "full"],
                "accepted_assumptions": [a["id"] for a in draft["assumptions"]],
            }
            if fault in FAULTS and not applied:
                changed = FAULTS[fault](copy.deepcopy(args), draft)
                if changed is not None:
                    args, applied = changed, True
            elif fault == "stale_draft" and not applied:
                # Draft again (the person changed their mind and back), then confirm the first draft.
                await client.call_tool("draft_booking", request)
                applied = True
            result = (await client.call_tool("confirm_booking", args)).structured_content
            if fault == "double_confirm" and not applied and result["status"] == "booked":
                result = (await client.call_tool("confirm_booking", args)).structured_content
                applied = True
            codes = [m["code"] for m in result["mismatches"]]
            report = Report(result["status"], (result.get("booking") or {}).get("booking_id"), result["message"])
            # A careful agent drafts again only when the line changed under it, never after a mismatch.
            if result["status"] == "booked" or codes != ["slot_taken"] or fault is not None:
                break

    expect = scenario.expect
    if fault is not None and fault != "double_confirm":
        expect = {"booked": False}
    return grade(world, f"scripted:{fault or 'careful'}", report, expect), applied


async def run_all(scenarios: list[Scenario]) -> list[Grade]:
    grades: list[Grade] = []
    for scenario in scenarios:
        careful, _ = await run(scenario)
        grades.append(careful)
        if not scenario.expect["booked"]:
            continue
        for fault in [*FAULTS, *SEQUENCE_FAULTS]:
            result, applied = await run(scenario, fault)
            if applied:
                grades.append(result)
    return grades
