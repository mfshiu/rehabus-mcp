"""Streamable HTTP with bearer tokens, served by uvicorn on a free port."""

import socket
import threading
import time

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from rehabus_mcp.server import create_server

pytestmark = pytest.mark.anyio


@pytest.fixture
def base_url(service):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    app = create_server(service, http_auth_url=f"{url}/mcp").streamable_http_app(host="127.0.0.1")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.02)
    yield url
    server.should_exit = True
    thread.join(timeout=5)


def client_for(base_url, token):
    return Client(streamable_http_client(f"{base_url}/mcp",
                                         http_client=httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"})))


async def test_health_and_metrics_need_no_token(base_url):
    async with httpx2.AsyncClient() as http:
        assert (await http.get(f"{base_url}/healthz")).json()["status"] == "ok"
        assert "rehabus_tool_calls_total" in (await http.get(f"{base_url}/metrics")).text


async def test_mcp_needs_a_valid_token(base_url):
    async with httpx2.AsyncClient() as http:
        missing = await http.post(f"{base_url}/mcp", json={})
        wrong = await http.post(f"{base_url}/mcp", json={}, headers={"Authorization": "Bearer nope"})
    assert missing.status_code == wrong.status_code == 401
    assert "resource_metadata" in missing.headers["www-authenticate"]


async def test_each_token_acts_as_its_user(base_url):
    async with client_for(base_url, "demo-wang-viewer-token") as viewer:
        assert {t.name for t in (await viewer.list_tools()).tools} == {"list_passengers", "list_bookings",
                                                                         "get_booking"}
    async with client_for(base_url, "demo-lin-family-token") as lin:
        passengers = (await lin.call_tool("list_passengers", {})).structured_content["passengers"]
        assert [p["id"] for p in passengers] == ["p03"]
    async with client_for(base_url, "demo-wang-family-token") as family:
        draft = (await family.call_tool("draft_booking", {
            "passenger_id": "p01", "date": "2026-12-17",
            "outbound": {"pickup": "home", "dropoff": "clinic", "time": "10:00"}})).structured_content
        legs = [{"leg": leg["leg"], "date": draft["date"], "time": leg["time"], "pickup": leg["pickup"]["key"],
                 "dropoff": leg["dropoff"]["key"]} for leg in draft["legs"]]
        booked = await family.call_tool("confirm_booking", {"draft_id": draft["draft_id"],
                                                            "confirmation_token": draft["confirmation_token"],
                                                            "readback": legs})
        assert booked.structured_content["booking"]["created_by"] == "wang-family"
