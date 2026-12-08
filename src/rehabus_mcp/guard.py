"""The readback guard: nothing is booked unless the agent repeats the draft back exactly.

A draft is what the booking line offered. Before it may be confirmed, the agent has to read it
to the person it acts for and then send the same legs back as its readback. Each leg is checked
on its own: date, pick-up time, pick-up place and drop-off place. A swapped pair of places, a
requested time where the operator offered another, or a leg the agent forgot all come back as
mismatches, and the booking is not made. This is the rule that kept the production voice agent
at zero wrong bookings: a booking the agent cannot verify is reported as not booked, never
assumed.

Confirmation tokens bind a draft to the user who made it and to its exact contents, so a token
cannot be replayed for another draft, another user or an edited draft.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import date
from typing import Literal

from pydantic import BaseModel

from .domain import LegName, Passenger, Place, parse_date, parse_time

MismatchCode = Literal[
    "draft_not_found",
    "draft_expired",
    "draft_superseded",
    "draft_voided",
    "not_your_draft",
    "token_invalid",
    "leg_missing",
    "leg_duplicated",
    "leg_unexpected",
    "date_mismatch",
    "time_mismatch",
    "pickup_mismatch",
    "dropoff_mismatch",
    "assumption_not_accepted",
    "assumption_unknown",
    "idempotency_key_reused",
    "consent_missing",
    "passenger_inactive",
    "already_booked",
    "slot_taken",
]


class ReadbackLeg(BaseModel):
    """One leg as the agent read it back to the person: pick-up time and both places."""

    leg: LegName
    date: str
    time: str
    pickup: str
    dropoff: str


class Mismatch(BaseModel):
    code: MismatchCode
    leg: LegName | None = None
    expected: str | None = None
    got: str | None = None
    detail: str


class GuardLeg(BaseModel):
    """The part of a drafted leg the readback must match."""

    leg: LegName
    time: str
    pickup: Place
    dropoff: Place


def check_readback(
    passenger: Passenger, day: date, legs: list[GuardLeg], readback: list[ReadbackLeg]
) -> list[Mismatch]:
    found: list[Mismatch] = []
    wanted = {leg.leg for leg in legs}
    for said in readback:
        if said.leg not in wanted:
            found.append(Mismatch(code="leg_unexpected", leg=said.leg, detail=f"The draft has no {said.leg} leg."))
    for leg in legs:
        said_legs = [said for said in readback if said.leg == leg.leg]
        if not said_legs:
            found.append(Mismatch(code="leg_missing", leg=leg.leg, detail=f"The {leg.leg} leg was not read back."))
            continue
        if len(said_legs) > 1:
            found.append(Mismatch(code="leg_duplicated", leg=leg.leg, detail=f"The {leg.leg} leg was read back twice."))
            continue
        found += _check_leg(passenger, day, leg, said_legs[0])
    return found


def _check_leg(passenger: Passenger, day: date, leg: GuardLeg, said: ReadbackLeg) -> list[Mismatch]:
    found: list[Mismatch] = []
    try:
        said_day = parse_date(said.date)
    except ValueError:
        said_day = None
    if said_day != day:
        found.append(
            Mismatch(code="date_mismatch", leg=leg.leg, expected=day.isoformat(), got=said.date,
                     detail=f"The {leg.leg} leg is on {day.isoformat()}.")
        )
    try:
        said_time = parse_time(said.time)
    except ValueError:
        said_time = None
    if said_time != leg.time:
        found.append(
            Mismatch(code="time_mismatch", leg=leg.leg, expected=leg.time, got=said.time,
                     detail=f"The {leg.leg} pick-up is at {leg.time}.")
        )
    for field, place in (("pickup", leg.pickup), ("dropoff", leg.dropoff)):
        text = getattr(said, field)
        if passenger.place(text) != place:
            found.append(
                Mismatch(code=f"{field}_mismatch", leg=leg.leg, expected=place.name, got=text,
                         detail=f"The {leg.leg} {_word(field)} is {place.name}.")
            )
    return found


def _word(field: str) -> str:
    return "pick-up place" if field == "pickup" else "drop-off place"


def sign(secret: bytes, payload: dict) -> str:
    message = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    digest = hmac.new(secret, message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:18]).decode()


def same_token(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode(), expected.encode())
