"""End-to-end check of a running server over HTTP: draft, confirm, cancel.

  python -m rehabus_mcp.smoke http://localhost:8000 demo-wang-family-token
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from .domain import TAIPEI


async def smoke(base_url: str, token: str) -> None:
    async with httpx2.AsyncClient() as http:
        health = (await http.get(f"{base_url}/healthz")).json()
        assert health["status"] == "ok", health
        refused = await http.post(f"{base_url}/mcp", json={})
        assert refused.status_code == 401, refused.status_code

    headers = {"Authorization": f"Bearer {token}"}
    async with Client(streamable_http_client(f"{base_url}/mcp", http_client=httpx2.AsyncClient(headers=headers))) as c:
        tools = sorted(t.name for t in (await c.list_tools()).tools)
        print("tools:", ", ".join(tools))
        passenger = (await c.call_tool("list_passengers", {})).structured_content["passengers"][0]
        day = (datetime.now(TAIPEI) + timedelta(days=3)).date().isoformat()
        draft = (await c.call_tool("draft_booking", {
            "passenger_id": passenger["id"], "date": day,
            "outbound": {"pickup": passenger["places"][0]["key"], "dropoff": passenger["places"][1]["key"],
                         "time": "09:00"},
            "time_window_minutes": 60, "accept_waitlist": True})).structured_content
        assert draft["status"] == "ready", draft
        print("draft:", draft["readback"])
        readback = [{"leg": leg["leg"], "date": draft["date"], "time": leg["time"], "pickup": leg["pickup"]["key"],
                     "dropoff": leg["dropoff"]["key"]} for leg in draft["legs"]]
        booked = (await c.call_tool("confirm_booking", {
            "draft_id": draft["draft_id"], "confirmation_token": draft["confirmation_token"], "readback": readback,
            "accepted_assumptions": [a["id"] for a in draft["assumptions"]]})).structured_content
        assert booked["status"] == "booked", booked
        booking_id = booked["booking"]["booking_id"]
        print("booked:", booking_id)
        preview = (await c.call_tool("cancel_booking", {"booking_id": booking_id})).structured_content
        done = (await c.call_tool("cancel_booking", {"booking_id": booking_id,
                                                     "confirmation_token": preview["confirmation_token"]}))
        assert done.structured_content["status"] == "cancelled", done
        print("cancelled:", booking_id)

    async with httpx2.AsyncClient() as http:
        metrics = (await http.get(f"{base_url}/metrics")).text
        assert 'tool="confirm_booking",outcome="booked"' in metrics, metrics
    print("smoke test passed")


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    anyio.run(smoke, sys.argv[1].rstrip("/"), sys.argv[2])


if __name__ == "__main__":
    main()
