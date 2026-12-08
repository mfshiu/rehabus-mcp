"""Passengers, places and bookings: the records the tools read and write."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field

# Taiwan has no daylight saving time, so a fixed offset is enough.
TAIPEI = timezone(timedelta(hours=8))

Role = Literal["admin", "family", "viewer"]
LegName = Literal["outbound", "return"]
SlotStatus = Literal["available", "waitlist", "full"]

_HHMM = re.compile(r"^\s*(\d{1,2})[:：](\d{2})\s*$")


class Place(BaseModel):
    """A place registered for a passenger. Agents may only book registered places."""

    key: str
    name: str
    address: str
    aliases: list[str] = Field(default_factory=list)

    def answers_to(self, text: str) -> bool:
        wanted = normalize(text)
        return any(wanted == normalize(said) for said in (self.key, self.name, self.address, *self.aliases))


class Consent(BaseModel):
    """The passenger's signed consent to have rides booked for them."""

    signed: date
    until: date
    scope: str


class Passenger(BaseModel):
    id: str
    name: str
    active: bool = True
    consent: Consent | None = None
    places: list[Place]

    def place(self, text: str) -> Place | None:
        return next((p for p in self.places if p.answers_to(text)), None)

    def consent_covers(self, day: date) -> bool:
        return self.consent is not None and self.consent.signed <= day <= self.consent.until


class User(BaseModel):
    """Someone who may call the tools: an office admin, a family member or a read-only viewer."""

    id: str
    role: Role
    # The passengers this user acts for. Admins act for everyone.
    passengers: list[str] = Field(default_factory=list)
    # SHA-256 hex digests of the user's bearer tokens; the tokens themselves are never stored.
    token_sha256: list[str] = Field(default_factory=list)


class BookedLeg(BaseModel):
    leg: LegName
    time: str
    pickup: Place
    dropoff: Place
    status: Literal["booked", "waitlisted"]


class Booking(BaseModel):
    booking_id: str
    passenger_id: str
    date: date
    legs: list[BookedLeg]
    status: Literal["active", "cancelled"] = "active"
    created_by: str
    created_at: datetime
    accepted_assumptions: list[str] = Field(default_factory=list)
    cancelled_by: str | None = None
    cancelled_at: datetime | None = None


def normalize(text: str) -> str:
    """Compare places the way a person would: ignore case, width, spaces and punctuation."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in folded if ch.isalnum())


def parse_time(text: str) -> str:
    """'9:05' and '09:05' are the same pick-up time; anything else is an error."""
    match = _HHMM.match(text)
    if not match:
        raise ValueError(f"time must look like HH:MM, got {text!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise ValueError(f"no such time: {text!r}")
    return f"{hour:02d}:{minute:02d}"


def parse_date(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise ValueError(f"date must look like YYYY-MM-DD, got {text!r}") from None


def minutes(hhmm: str) -> int:
    hour, minute = hhmm.split(":")
    return int(hour) * 60 + int(minute)


def hhmm(total_minutes: int) -> str:
    return f"{total_minutes // 60:02d}:{total_minutes % 60:02d}"
