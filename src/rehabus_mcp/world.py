"""Loading passengers, users and the booking line from JSON, and keeping bookings on disk."""

from __future__ import annotations

import json
import os
from importlib import resources
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from .booking_line import BookingLine
from .domain import Booking, Passenger, User
from .service import BookingService

_BOOKINGS = TypeAdapter(list[Booking])


def demo_data() -> dict[str, Any]:
    return json.loads(resources.files("rehabus_mcp").joinpath("data/demo.json").read_text(encoding="utf-8"))


def load_data(path: str | None) -> dict[str, Any]:
    if path is None:
        return demo_data()
    return json.loads(Path(path).read_text(encoding="utf-8"))


def build_service(data: dict[str, Any], **overrides: Any) -> BookingService:
    line = BookingLine(**data.get("booking_line", {}))
    options: dict[str, Any] = {}
    if "booking_window_days" in data:
        options["booking_window_days"] = tuple(data["booking_window_days"])
    options.update(overrides)
    return BookingService(
        passengers=[Passenger.model_validate(p) for p in data["passengers"]],
        users=[User.model_validate(u) for u in data["users"]],
        line=line,
        **options,
    )


class StateFile:
    """Bookings saved as JSON after every change, written to a temp file and renamed into place."""

    def __init__(self, path: str) -> None:
        self.path = Path(path)

    def load(self) -> list[Booking]:
        if not self.path.exists():
            return []
        return _BOOKINGS.validate_json(self.path.read_bytes())

    def save(self, bookings: list[Booking]) -> None:
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        temp.write_bytes(_BOOKINGS.dump_json(bookings, indent=2))
        os.replace(temp, self.path)
