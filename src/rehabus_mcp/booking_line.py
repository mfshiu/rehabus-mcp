"""The paratransit dispatch line, simulated.

In production the agent phones a human operator, who offers the nearest free slot, a place
on the waitlist, or nothing. This class plays that operator so the server can run anywhere.
Seats are counted per pick-up time; a slot taken by another caller between a draft and its
confirmation is what `hold` reports as False.
"""

from __future__ import annotations

import hashlib
import threading
from datetime import date

from pydantic import BaseModel

from .domain import SlotStatus, hhmm, minutes


class Quote(BaseModel):
    status: SlotStatus
    # The pick-up time the operator offers; None when the leg cannot be booked.
    time: str | None


class BookingLine:
    def __init__(
        self,
        *,
        seats_per_slot: int = 1,
        slot_minutes: int = 10,
        opens: str = "06:00",
        closes: str = "21:00",
        busy_rate: float = 0.0,
        waitlist_open: bool = True,
    ) -> None:
        self.seats_per_slot = seats_per_slot
        self.slot_minutes = slot_minutes
        self.opens = minutes(opens)
        self.closes = minutes(closes)
        # Share of slots already taken by other passengers, picked by a hash so a given
        # date and time is always busy or always free.
        self.busy_rate = busy_rate
        self.waitlist_open = waitlist_open
        self._seats: dict[tuple[date, str], int] = {}
        self._lock = threading.Lock()

    def set_seats(self, day: date, time: str, seats: int) -> None:
        with self._lock:
            self._seats[(day, time)] = seats

    def seats(self, day: date, time: str) -> int:
        with self._lock:
            return self._seats_unlocked(day, time)

    def quote(self, day: date, time: str, window_minutes: int, accept_waitlist: bool) -> Quote:
        """The nearest free pick-up time within the window, earlier first on a tie."""
        wanted = minutes(time)
        with self._lock:
            for offset in self._offsets(window_minutes):
                candidate = wanted + offset
                if not self.opens <= candidate <= self.closes:
                    continue
                if self._seats_unlocked(day, hhmm(candidate)) > 0:
                    return Quote(status="available", time=hhmm(candidate))
        if accept_waitlist and self.waitlist_open and self.opens <= wanted <= self.closes:
            return Quote(status="waitlist", time=time)
        return Quote(status="full", time=None)

    def hold(self, day: date, time: str) -> bool:
        with self._lock:
            left = self._seats_unlocked(day, time)
            if left <= 0:
                return False
            self._seats[(day, time)] = left - 1
            return True

    def release(self, day: date, time: str) -> None:
        with self._lock:
            self._seats[(day, time)] = self._seats_unlocked(day, time) + 1

    def _offsets(self, window_minutes: int) -> list[int]:
        steps = [0]
        for distance in range(self.slot_minutes, window_minutes + 1, self.slot_minutes):
            steps += [-distance, distance]
        return steps

    def _seats_unlocked(self, day: date, time: str) -> int:
        if (day, time) in self._seats:
            return self._seats[(day, time)]
        if self.busy_rate and _share(f"{day.isoformat()} {time}") < self.busy_rate:
            return 0
        return self.seats_per_slot


def _share(key: str) -> float:
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:4], "big") / 2**32
