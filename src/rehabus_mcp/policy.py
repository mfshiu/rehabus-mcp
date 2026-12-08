"""Who may call which tool for which passenger, and how often."""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from mcp.server.mcpserver.exceptions import ToolError

from .domain import Role, User

READ = "bookings:read"
WRITE = "bookings:write"
ALL_PASSENGERS = "passengers:all"

ROLE_SCOPES: dict[Role, frozenset[str]] = {
    "admin": frozenset({READ, WRITE, ALL_PASSENGERS}),
    "family": frozenset({READ, WRITE}),
    "viewer": frozenset({READ}),
}

# The scope each tool needs. A caller never sees a tool it lacks the scope for, and the
# tool checks again when called, so a client that skips tools/list gains nothing.
TOOL_SCOPES = {
    "list_passengers": READ,
    "list_bookings": READ,
    "get_booking": READ,
    "draft_booking": WRITE,
    "confirm_booking": WRITE,
    "cancel_booking": WRITE,
}


class PermissionDenied(ToolError):
    """The caller may not do this. Raised as a tool error, so the agent sees why."""


class RateLimited(ToolError):
    """Too many write calls; protects the booking line from a runaway agent loop."""


@dataclass(frozen=True)
class Principal:
    user_id: str
    role: Role
    passengers: frozenset[str]

    @classmethod
    def of(cls, user: User) -> Principal:
        return cls(user_id=user.id, role=user.role, passengers=frozenset(user.passengers))

    @property
    def scopes(self) -> frozenset[str]:
        return ROLE_SCOPES[self.role]

    def may(self, scope: str) -> bool:
        return scope in self.scopes

    def acts_for(self, passenger_id: str) -> bool:
        return self.may(ALL_PASSENGERS) or passenger_id in self.passengers

    def require(self, scope: str, passenger_id: str | None = None) -> None:
        if not self.may(scope):
            raise PermissionDenied(f"Permission denied: {self.user_id} ({self.role}) lacks {scope}.")
        if passenger_id is not None and not self.acts_for(passenger_id):
            raise PermissionDenied(f"Permission denied: {self.user_id} does not act for passenger {passenger_id}.")


class WriteBudget:
    """At most `limit` write calls per principal in any `per_seconds` window."""

    def __init__(self, limit: int = 30, per_seconds: float = 60.0, clock=time.monotonic) -> None:
        self.limit = limit
        self.per_seconds = per_seconds
        self._clock = clock
        self._calls: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def spend(self, principal: Principal) -> None:
        now = self._clock()
        with self._lock:
            calls = self._calls[principal.user_id]
            while calls and now - calls[0] >= self.per_seconds:
                calls.popleft()
            if len(calls) >= self.limit:
                wait = self.per_seconds - (now - calls[0])
                raise RateLimited(
                    f"Rate limited: {principal.user_id} made {self.limit} write calls in "
                    f"{self.per_seconds:.0f} s; retry in {wait:.0f} s."
                )
            calls.append(now)
