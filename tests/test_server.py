"""The tools as an MCP client sees them, over the in-process transport."""

import json

import pytest
from mcp import Client

from rehabus_mcp.observe import AuditLog, Metrics
from rehabus_mcp.server import create_server

from .conftest import RIDE_DAY

pytestmark = pytest.mark.anyio

WRITE_TOOLS = {"draft_booking", "confirm_booking", "cancel_booking"}
READ_TOOLS = {"list_passengers", "list_bookings", "get_booking"}

DRAFT_ARGS = {
    "passenger_id": "p01",
    "date": RIDE_DAY,
    "outbound": {"pickup": "家", "dropoff": "林口長庚", "time": "9:00"},
    "return_leg": {"pickup": "rehab", "dropoff": "home", "time": "16:00"},
}


def readback(draft):
    return [{"leg": leg["leg"], "date": draft["date"], "time": leg["time"], "pickup": leg["pickup"]["name"],
             "dropoff": leg["dropoff"]["address"]} for leg in draft["legs"]]


async def test_tools_are_scoped_per_caller(service):
    async with Client(create_server(service, default_user="wang-viewer")) as viewer:
        assert {t.name for t in (await viewer.list_tools()).tools} == READ_TOOLS
        # Hidden is not the only defence: calling a write tool anyway is refused.
        result = await viewer.call_tool("draft_booking", DRAFT_ARGS)
        assert result.is_error and "Permission denied" in result.content[0].text
    async with Client(create_server(service, default_user="wang-family")) as family:
        tools = {t.name: t for t in (await family.list_tools()).tools}
        assert set(tools) == READ_TOOLS | WRITE_TOOLS
        assert tools["list_bookings"].annotations.read_only_hint is True
        assert tools["cancel_booking"].annotations.destructive_hint is True
        assert tools["draft_booking"].output_schema["properties"]["status"]["enum"] == ["ready", "not_bookable"]


async def test_book_over_mcp_with_structured_results(service):
    metrics, audit = Metrics(), AuditLog()
    server = create_server(service, default_user="wang-family", metrics=metrics, audit=audit)
    async with Client(server) as client:
        draft = (await client.call_tool("draft_booking", DRAFT_ARGS)).structured_content
        assert draft["status"] == "ready"

        swapped = readback(draft)
        swapped[1]["pickup"], swapped[1]["dropoff"] = swapped[1]["dropoff"], swapped[1]["pickup"]
        refused = await client.call_tool("confirm_booking", {"draft_id": draft["draft_id"],
                                                             "confirmation_token": draft["confirmation_token"],
                                                             "readback": swapped})
        assert refused.is_error is False
        assert refused.structured_content["status"] == "not_booked"

        booked = await client.call_tool("confirm_booking", {"draft_id": draft["draft_id"],
                                                            "confirmation_token": draft["confirmation_token"],
                                                            "readback": readback(draft)})
        booking = booked.structured_content["booking"]
        assert booked.structured_content["status"] == "booked"

        listed = (await client.call_tool("list_bookings", {"passenger_id": "p01"})).structured_content
        assert [b["booking_id"] for b in listed["bookings"]] == [booking["booking_id"]]

        snapshot = json.loads((await client.read_resource("rehabus://metrics")).contents[0].text)
    assert snapshot["tools"]["confirm_booking"]["outcomes"] == {"booked": 1, "not_booked": 1}
    assert snapshot["refusal_reasons"] == {"dropoff_mismatch": 1, "pickup_mismatch": 1}

    records = list(audit.recent)
    assert [(r["tool"], r["outcome"]) for r in records] == [
        ("draft_booking", "ready"), ("confirm_booking", "not_booked"), ("confirm_booking", "booked"),
        ("list_bookings", "ok")]
    assert records[2]["booking_id"] == booking["booking_id"] and records[2]["user"] == "wang-family"
    # Ids and codes only: no names or addresses in the audit log.
    assert "Demo Lane" not in json.dumps(records) and "Wang" not in json.dumps(records)


async def test_denied_calls_are_audited(service):
    audit = AuditLog()
    async with Client(create_server(service, default_user="lin-family", audit=audit)) as client:
        result = await client.call_tool("draft_booking", DRAFT_ARGS)
    assert result.is_error
    assert audit.recent[-1]["outcome"] == "denied" and audit.recent[-1]["passenger_id"] == "p01"


async def test_no_user_means_no_tools(service):
    async with Client(create_server(service)) as client:
        assert (await client.list_tools()).tools == []
        result = await client.call_tool("list_passengers", {})
        assert result.is_error and "no user" in result.content[0].text
