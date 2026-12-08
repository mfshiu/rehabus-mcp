"""Drafting, confirming and cancelling bookings. Knows nothing about MCP, so it is tested directly."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from .booking_line import BookingLine
from .domain import (
    TAIPEI,
    Booking,
    BookedLeg,
    LegName,
    Passenger,
    Place,
    SlotStatus,
    User,
    parse_date,
    parse_time,
)
from .guard import GuardLeg, Mismatch, ReadbackLeg, check_readback, same_token, sign
from .policy import READ, WRITE, PermissionDenied, Principal, WriteBudget

# A draft that keeps failing its readback is voided, so an agent cannot guess its way to a booking.
MAX_FAILED_CONFIRMS = 3
MAX_WINDOW_MINUTES = 60


class LegRequest(BaseModel):
    """One leg as the person asked for it."""

    pickup: str = Field(description="Pick-up place: a registered place's key, name, address or alias.")
    dropoff: str = Field(description="Drop-off place: a registered place's key, name, address or alias.")
    time: str = Field(description="Requested pick-up time, 24-hour HH:MM.")


class Assumption(BaseModel):
    """Something the booking line changed from the request. The person must accept each one."""

    id: str
    leg: LegName
    kind: Literal["time_shifted", "waitlist", "leg_dropped"]
    text: str


class DraftLeg(BaseModel):
    leg: LegName
    requested_time: str
    time: str | None = Field(description="Pick-up time the booking line offered; null when the leg is full.")
    pickup: Place
    dropoff: Place
    status: SlotStatus


class DraftResult(BaseModel):
    status: Literal["ready", "not_bookable"]
    draft_id: str | None = None
    confirmation_token: str | None = None
    expires_at: datetime | None = None
    passenger_id: str
    date: str
    legs: list[DraftLeg] = Field(default_factory=list)
    assumptions: list[Assumption] = Field(default_factory=list)
    readback: str = ""
    problems: list[str] = Field(default_factory=list)
    next_step: str


class ConfirmResult(BaseModel):
    status: Literal["booked", "not_booked"]
    booking: Booking | None = None
    mismatches: list[Mismatch] = Field(default_factory=list)
    attempts_left: int | None = None
    message: str


class CancelResult(BaseModel):
    status: Literal["preview", "cancelled", "not_cancelled"]
    booking: Booking | None = None
    confirmation_token: str | None = None
    expires_at: datetime | None = None
    message: str


class PassengerView(BaseModel):
    id: str
    name: str
    active: bool
    consent_until: date | None
    places: list[Place]
    can_book: bool = Field(description="Whether you may draft bookings for this passenger today.")


class PassengerList(BaseModel):
    passengers: list[PassengerView]


class BookingList(BaseModel):
    bookings: list[Booking]


@dataclass
class _Draft:
    draft_id: str
    user_id: str
    passenger_id: str
    day: date
    legs: list[DraftLeg]
    assumptions: list[Assumption]
    token: str
    expires_at: datetime
    failures: int = 0
    booking_id: str | None = None
    # Why the draft can no longer be confirmed, as a mismatch code.
    voided: str | None = None

    @property
    def bookable(self) -> list[DraftLeg]:
        return [leg for leg in self.legs if leg.status != "full"]


@dataclass
class _PendingCancel:
    user_id: str
    token: str
    expires_at: datetime


@dataclass
class BookingService:
    passengers: list[Passenger]
    users: list[User]
    line: BookingLine
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(TAIPEI))
    secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    draft_ttl: timedelta = timedelta(minutes=10)
    # How many days ahead a ride may be booked, inclusive.
    booking_window_days: tuple[int, int] = (1, 14)
    budget: WriteBudget = field(default_factory=WriteBudget)
    on_change: Callable[[list[Booking]], None] | None = None

    def __post_init__(self) -> None:
        self._passengers = {p.id: p for p in self.passengers}
        self._users = {u.id: u for u in self.users}
        self._bookings: dict[str, Booking] = {}
        self._drafts: dict[str, _Draft] = {}
        self._cancels: dict[str, _PendingCancel] = {}
        self._idempotency: dict[tuple[str, str], tuple[str, str]] = {}
        self._lock = threading.RLock()

    # -- people -------------------------------------------------------------------------------

    def principal(self, user_id: str) -> Principal:
        user = self._users.get(user_id)
        if user is None:
            raise PermissionDenied(f"Permission denied: unknown user {user_id!r}.")
        return Principal.of(user)

    def user_by_token_digest(self, digest: str) -> User | None:
        return next((u for u in self.users if digest in u.token_sha256), None)

    def list_passengers(self, who: Principal) -> PassengerList:
        who.require(READ)
        today = self._today()
        views = [
            PassengerView(
                id=p.id,
                name=p.name,
                active=p.active,
                consent_until=p.consent.until if p.consent else None,
                places=p.places,
                can_book=who.may(WRITE) and p.active and p.consent_covers(today),
            )
            for p in self.passengers
            if who.acts_for(p.id)
        ]
        return PassengerList(passengers=views)

    # -- drafting -----------------------------------------------------------------------------

    def draft(
        self,
        who: Principal,
        passenger_id: str,
        date_text: str,
        outbound: LegRequest,
        return_leg: LegRequest | None = None,
        time_window_minutes: int = 30,
        accept_waitlist: bool = False,
        keep_partial: bool = False,
    ) -> DraftResult:
        who.require(WRITE, passenger_id)
        self.budget.spend(who)
        passenger = self._passenger(passenger_id)
        try:
            day = parse_date(date_text)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        if not 0 <= time_window_minutes <= MAX_WINDOW_MINUTES:
            raise ToolError(f"time_window_minutes must be between 0 and {MAX_WINDOW_MINUTES}.")

        with self._lock:
            problems = self._day_problems(passenger, day)
            requested: list[tuple[LegName, LegRequest]] = [("outbound", outbound)]
            if return_leg is not None:
                requested.append(("return", return_leg))
            resolved: list[tuple[LegName, str, Place, Place]] = []
            for name, leg in requested:
                pickup, dropoff = passenger.place(leg.pickup), passenger.place(leg.dropoff)
                for said, place in ((leg.pickup, pickup), (leg.dropoff, dropoff)):
                    if place is None:
                        known = ", ".join(f"{p.key} ({p.name})" for p in passenger.places)
                        problems.append(f"{said!r} is not a registered place for {passenger.name}; use one of: {known}.")
                if pickup is not None and pickup == dropoff:
                    problems.append(f"The {name} leg starts and ends at {pickup.name}.")
                try:
                    time = parse_time(leg.time)
                except ValueError as exc:
                    problems.append(f"The {name} leg: {exc}.")
                    continue
                if pickup is not None and dropoff is not None:
                    resolved.append((name, time, pickup, dropoff))
            if len(resolved) == 2 and resolved[1][1] <= resolved[0][1]:
                problems.append("The return pick-up must be later than the outbound pick-up.")
            if problems:
                return self._not_bookable(passenger_id, day, [], problems)

            legs: list[DraftLeg] = []
            assumptions: list[Assumption] = []
            for name, time, pickup, dropoff in resolved:
                quote = self.line.quote(day, time, time_window_minutes, accept_waitlist)
                legs.append(
                    DraftLeg(leg=name, requested_time=time, time=quote.time, pickup=pickup, dropoff=dropoff,
                             status=quote.status)
                )
                if quote.status == "available" and quote.time != time:
                    assumptions.append(
                        Assumption(id=f"{name}-time", leg=name, kind="time_shifted",
                                   text=f"The {name} pick-up moves from {time} to {quote.time}, the nearest free slot.")
                    )
                elif quote.status == "waitlist":
                    assumptions.append(
                        Assumption(id=f"{name}-waitlist", leg=name, kind="waitlist",
                                   text=f"The {name} leg at {time} goes on the waitlist and is not confirmed; "
                                        "the office calls if a seat frees up.")
                    )

            full = [leg for leg in legs if leg.status == "full"]
            if full and (len(full) == len(legs) or not keep_partial):
                problems = [
                    f"No seat for the {leg.leg} leg within {time_window_minutes} minutes of {leg.requested_time}."
                    for leg in full
                ]
                hints = "a wider time window, another time"
                if not accept_waitlist:
                    hints += ", the waitlist (accept_waitlist)"
                if len(legs) > len(full) and not keep_partial:
                    hints += ", or booking only the other leg (keep_partial)"
                problems.append(f"Ask the person whether they want {hints}.")
                return self._not_bookable(passenger_id, day, legs, problems)
            for leg in full:
                assumptions.append(
                    Assumption(id=f"{leg.leg}-dropped", leg=leg.leg, kind="leg_dropped",
                               text=f"The {leg.leg} leg is full and will not be booked; only the other leg is.")
                )

            # A new draft for the same passenger and day replaces the caller's older ones.
            for older in self._drafts.values():
                if (older.user_id, older.passenger_id, older.day) == (who.user_id, passenger_id, day) \
                        and older.booking_id is None and older.voided is None:
                    older.voided = "draft_superseded"

            draft_id = f"d-{secrets.token_hex(5)}"
            expires_at = self._now() + self.draft_ttl
            draft = _Draft(draft_id=draft_id, user_id=who.user_id, passenger_id=passenger_id, day=day, legs=legs,
                           assumptions=assumptions, token="", expires_at=expires_at)
            draft.token = sign(self.secret, self._draft_payload(draft))
            self._drafts[draft_id] = draft

        steps = "Read `readback` to the person word for word"
        if assumptions:
            steps += " and ask them about each assumption"
        steps += (
            ". If they agree, call confirm_booking with draft_id, confirmation_token, the legs exactly as read "
            "back, and the ids of the assumptions they accepted. Do not say it is booked until confirm_booking "
            "returns status 'booked'."
        )
        return DraftResult(
            status="ready",
            draft_id=draft_id,
            confirmation_token=draft.token,
            expires_at=expires_at,
            passenger_id=passenger_id,
            date=day.isoformat(),
            legs=legs,
            assumptions=assumptions,
            readback=_describe(passenger, day, draft.bookable, assumptions),
            next_step=steps,
        )

    # -- confirming ---------------------------------------------------------------------------

    def confirm(
        self,
        who: Principal,
        draft_id: str,
        confirmation_token: str,
        readback: list[ReadbackLeg],
        accepted_assumptions: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> ConfirmResult:
        who.require(WRITE)
        self.budget.spend(who)
        accepted = set(accepted_assumptions or [])
        with self._lock:
            if idempotency_key:
                seen = self._idempotency.get((who.user_id, idempotency_key))
                if seen is not None:
                    seen_draft, booking_id = seen
                    if seen_draft != draft_id:
                        return _refused("idempotency_key_reused", "This idempotency key was used for another draft.")
                    return self._already(booking_id)

            draft = self._drafts.get(draft_id)
            if draft is None:
                return _refused("draft_not_found", f"There is no draft {draft_id}. Make a new draft.")
            if draft.user_id != who.user_id:
                return _refused("not_your_draft", "This draft was made by another user. Make your own draft.")
            who.require(WRITE, draft.passenger_id)
            if draft.booking_id is not None:
                return self._already(draft.booking_id)
            if draft.voided is not None:
                return _refused(draft.voided, _VOIDED[draft.voided])
            if not same_token(confirmation_token, draft.token):
                return self._failed(draft, [Mismatch(code="token_invalid", detail="The confirmation token does not "
                                                     "belong to this draft.")])
            if self._now() > draft.expires_at:
                draft.voided = "draft_expired"
                return _refused("draft_expired", _VOIDED["draft_expired"])

            passenger = self._passenger(draft.passenger_id)
            problems = self._day_problems(passenger, draft.day, include_window=False)
            if problems:
                code = "passenger_inactive" if not passenger.active else "consent_missing"
                if self._active_booking(passenger.id, draft.day):
                    code = "already_booked"
                return _refused(code, f"Not booked: {problems[0]}")

            guard_legs = [GuardLeg(leg=leg.leg, time=leg.time, pickup=leg.pickup, dropoff=leg.dropoff)
                          for leg in draft.bookable]
            mismatches = check_readback(passenger, draft.day, guard_legs, readback)
            for assumption in draft.assumptions:
                if assumption.id not in accepted:
                    mismatches.append(Mismatch(code="assumption_not_accepted", leg=assumption.leg,
                                               expected=assumption.id, detail=assumption.text))
            known = {a.id for a in draft.assumptions}
            for unknown in sorted(accepted - known):
                mismatches.append(Mismatch(code="assumption_unknown", got=unknown,
                                           detail=f"The draft has no assumption {unknown!r}."))
            if mismatches:
                return self._failed(draft, mismatches)

            held: list[DraftLeg] = []
            for leg in draft.bookable:
                if leg.status != "available":
                    continue
                if not self.line.hold(draft.day, leg.time):
                    for done in held:
                        self.line.release(draft.day, done.time)
                    draft.voided = "slot_taken"
                    return _refused("slot_taken", f"The {leg.leg} slot at {leg.time} was taken by another caller "
                                    "before you confirmed. Nothing was booked. Make a new draft and check the new "
                                    "time with the person.", leg=leg.leg)
                held.append(leg)

            booking = Booking(
                booking_id=f"b-{secrets.token_hex(5)}",
                passenger_id=draft.passenger_id,
                date=draft.day,
                legs=[BookedLeg(leg=leg.leg, time=leg.time, pickup=leg.pickup, dropoff=leg.dropoff,
                                status="booked" if leg.status == "available" else "waitlisted")
                      for leg in draft.bookable],
                created_by=who.user_id,
                created_at=self._now(),
                accepted_assumptions=sorted(accepted),
            )
            self._bookings[booking.booking_id] = booking
            draft.booking_id = booking.booking_id
            if idempotency_key:
                self._idempotency[(who.user_id, idempotency_key)] = (draft_id, booking.booking_id)
            self._changed()
        return ConfirmResult(status="booked", booking=booking,
                             message=f"Booked as {booking.booking_id}. Tell the person: "
                                     f"{_describe(passenger, draft.day, draft.bookable, draft.assumptions)}")

    def _failed(self, draft: _Draft, mismatches: list[Mismatch]) -> ConfirmResult:
        draft.failures += 1
        left = MAX_FAILED_CONFIRMS - draft.failures
        if left <= 0:
            draft.voided = "draft_voided"
        details = " ".join(m.detail for m in mismatches)
        advice = ("Read the draft to the person again and confirm with the legs exactly as drafted."
                  if left > 0 else "The draft is voided; make a new one.")
        return ConfirmResult(status="not_booked", mismatches=mismatches, attempts_left=max(left, 0),
                             message=f"Not booked. {details} {advice}")

    def _already(self, booking_id: str) -> ConfirmResult:
        booking = self._bookings[booking_id]
        return ConfirmResult(status="booked", booking=booking,
                             message=f"Already confirmed as {booking_id}; no second booking was made.")

    # -- cancelling ---------------------------------------------------------------------------

    def cancel(self, who: Principal, booking_id: str, confirmation_token: str | None = None) -> CancelResult:
        who.require(WRITE)
        self.budget.spend(who)
        with self._lock:
            booking = self._visible_booking(who, booking_id)
            who.require(WRITE, booking.passenger_id)
            if booking.status == "cancelled":
                return CancelResult(status="not_cancelled", booking=booking, message="Already cancelled.")
            passenger = self._passenger(booking.passenger_id)
            summary = _describe(passenger, booking.date, booking.legs, [])
            if confirmation_token is None:
                expires_at = self._now() + self.draft_ttl
                token = sign(self.secret, {"cancel": booking_id, "user": who.user_id,
                                           "expires": expires_at.isoformat()})
                self._cancels[booking_id] = _PendingCancel(who.user_id, token, expires_at)
                return CancelResult(status="preview", booking=booking, confirmation_token=token,
                                    expires_at=expires_at,
                                    message=f"Nothing is cancelled yet. Ask the person to confirm cancelling: "
                                            f"{summary} Then call cancel_booking again with this "
                                            "confirmation_token.")
            pending = self._cancels.get(booking_id)
            if pending is None or pending.user_id != who.user_id \
                    or not same_token(confirmation_token, pending.token):
                return CancelResult(status="not_cancelled", booking=booking,
                                    message="Not cancelled: the confirmation token is not valid for this booking. "
                                            "Call cancel_booking without a token to get one.")
            if self._now() > pending.expires_at:
                del self._cancels[booking_id]
                return CancelResult(status="not_cancelled", booking=booking,
                                    message="Not cancelled: the confirmation expired. Ask again.")
            del self._cancels[booking_id]
            for leg in booking.legs:
                if leg.status == "booked":
                    self.line.release(booking.date, leg.time)
            booking.status = "cancelled"
            booking.cancelled_by = who.user_id
            booking.cancelled_at = self._now()
            self._changed()
        return CancelResult(status="cancelled", booking=booking, message=f"Cancelled: {summary}")

    # -- reading ------------------------------------------------------------------------------

    def list_bookings(self, who: Principal, passenger_id: str | None = None) -> BookingList:
        who.require(READ, passenger_id)
        with self._lock:
            found = [b for b in self._bookings.values()
                     if who.acts_for(b.passenger_id) and passenger_id in (None, b.passenger_id)]
        return BookingList(bookings=sorted(found, key=lambda b: (b.date, b.created_at)))

    def get_booking(self, who: Principal, booking_id: str) -> Booking:
        who.require(READ)
        with self._lock:
            return self._visible_booking(who, booking_id)

    def bookings(self) -> list[Booking]:
        with self._lock:
            return list(self._bookings.values())

    def restore(self, bookings: list[Booking]) -> None:
        """Load saved bookings and take their seats on the booking line again."""
        with self._lock:
            for booking in bookings:
                self._bookings[booking.booking_id] = booking
                if booking.status == "active":
                    for leg in booking.legs:
                        if leg.status == "booked":
                            self.line.hold(booking.date, leg.time)

    # -- helpers ------------------------------------------------------------------------------

    def _now(self) -> datetime:
        return self.clock()

    def _today(self) -> date:
        return self._now().astimezone(TAIPEI).date()

    def _passenger(self, passenger_id: str) -> Passenger:
        passenger = self._passengers.get(passenger_id)
        if passenger is None:
            raise ToolError(f"No passenger {passenger_id!r}.")
        return passenger

    def _visible_booking(self, who: Principal, booking_id: str) -> Booking:
        booking = self._bookings.get(booking_id)
        # The same answer whether the booking is missing or someone else's, so ids cannot be probed.
        if booking is None or not who.acts_for(booking.passenger_id):
            raise ToolError(f"No booking {booking_id!r} that you can see.")
        return booking

    def _active_booking(self, passenger_id: str, day: date) -> Booking | None:
        return next((b for b in self._bookings.values()
                     if b.passenger_id == passenger_id and b.date == day and b.status == "active"), None)

    def _day_problems(self, passenger: Passenger, day: date, include_window: bool = True) -> list[str]:
        problems = []
        if not passenger.active:
            problems.append(f"{passenger.name} is marked inactive; the office has paused bookings.")
        if not passenger.consent_covers(day):
            problems.append(f"No signed consent covers {day.isoformat()} for {passenger.name}; "
                            "the office must renew it before rides can be booked.")
        if include_window:
            ahead = (day - self._today()).days
            first, last = self.booking_window_days
            if not first <= ahead <= last:
                problems.append(f"Rides can be booked {first} to {last} days ahead; {day.isoformat()} is {ahead} "
                                "days from today.")
        existing = self._active_booking(passenger.id, day)
        if existing is not None:
            problems.append(f"{passenger.name} already has booking {existing.booking_id} on {day.isoformat()}; "
                            "cancel it first to change it.")
        return problems

    def _not_bookable(self, passenger_id: str, day: date, legs: list[DraftLeg], problems: list[str]) -> DraftResult:
        return DraftResult(
            status="not_bookable", passenger_id=passenger_id, date=day.isoformat(), legs=legs, problems=problems,
            next_step="Nothing was drafted. Tell the person why; change the request only with their answer.",
        )

    def _draft_payload(self, draft: _Draft) -> dict:
        return {
            "draft": draft.draft_id,
            "user": draft.user_id,
            "passenger": draft.passenger_id,
            "date": draft.day.isoformat(),
            "legs": [[leg.leg, leg.time, leg.status, leg.pickup.key, leg.dropoff.key] for leg in draft.bookable],
            "assumptions": [a.id for a in draft.assumptions],
            "expires": draft.expires_at.isoformat(),
        }

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change(list(self._bookings.values()))


_VOIDED = {
    "draft_superseded": "A newer draft replaced this one. Confirm the newest draft instead.",
    "draft_expired": "The draft expired before it was confirmed. Make a new draft.",
    "draft_voided": "Too many failed confirmations; the draft is voided. Make a new draft.",
    "slot_taken": "A slot in this draft was taken by another caller. Make a new draft.",
}


def _refused(code: str, message: str, leg: LegName | None = None) -> ConfirmResult:
    return ConfirmResult(status="not_booked", mismatches=[Mismatch(code=code, leg=leg, detail=message)],
                         message=f"Not booked. {message}")


def _describe(passenger: Passenger, day: date, legs: list, assumptions: list[Assumption]) -> str:
    parts = []
    for leg in legs:
        waitlisted = leg.status in ("waitlist", "waitlisted")
        parts.append(
            f"{leg.leg} pick-up {leg.time} at {leg.pickup.name} ({leg.pickup.address}) to {leg.dropoff.name} "
            f"({leg.dropoff.address}){' - waitlist, not yet confirmed' if waitlisted else ''}"
        )
    text = f"{passenger.name}, {day.strftime('%a')} {day.isoformat()}: " + "; ".join(parts) + "."
    dropped = [a.text for a in assumptions if a.kind == "leg_dropped"]
    if dropped:
        text += " " + " ".join(dropped)
    return text
