from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from rehabus_mcp.domain import TAIPEI
from rehabus_mcp.guard import ReadbackLeg
from rehabus_mcp.service import BookingService, DraftResult, LegRequest
from rehabus_mcp.world import build_service, demo_data

TODAY = datetime(2026, 12, 14, 10, 0, tzinfo=TAIPEI)
RIDE_DAY = "2026-12-17"


class Clock:
    def __init__(self) -> None:
        self.now = TODAY

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def service(clock: Clock) -> BookingService:
    svc = build_service(demo_data(), clock=clock, secret=b"test-secret")
    svc.line.busy_rate = 0.0
    return svc


def round_trip(out_time: str = "09:00", back_time: str = "16:00") -> tuple[LegRequest, LegRequest]:
    return (LegRequest(pickup="home", dropoff="rehab", time=out_time),
            LegRequest(pickup="rehab", dropoff="home", time=back_time))


def readback_of(draft: DraftResult) -> list[ReadbackLeg]:
    """The readback a careful agent sends: every bookable leg exactly as drafted."""
    return [ReadbackLeg(leg=leg.leg, date=draft.date, time=leg.time, pickup=leg.pickup.key, dropoff=leg.dropoff.key)
            for leg in draft.legs if leg.status != "full"]
