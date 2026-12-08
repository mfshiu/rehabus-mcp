"""The MCP server: six tools over BookingService, scoped per caller, every call audited."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Annotated

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from . import __version__
from .domain import Booking
from .guard import ReadbackLeg
from .observe import AuditLog, Metrics, ids_in, outcome_of
from .policy import TOOL_SCOPES, PermissionDenied, Principal, ROLE_SCOPES
from .service import (
    BookingList,
    BookingService,
    CancelResult,
    ConfirmResult,
    DraftResult,
    LegRequest,
    PassengerList,
)

INSTRUCTIONS = """\
Books paratransit rides for passengers you act for. Booking is a two-step protocol:
1. draft_booking asks the booking line and returns a draft with a `readback` and any `assumptions`
   (a moved pick-up time, a waitlist place, a dropped leg). Nothing is booked yet.
2. Read the readback to the person, ask about every assumption, and only with their yes call
   confirm_booking with the legs exactly as read back and the assumption ids they accepted.
A booking exists only when confirm_booking returns status "booked". On "not_booked", tell the person
it was not booked and why; never guess around a mismatch. Cancelling works the same way:
cancel_booking without a token previews, with the token it cancels."""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


class StaticTokenVerifier:
    """Bearer tokens checked against the SHA-256 digests stored per user."""

    def __init__(self, service: BookingService, resource: str | None = None) -> None:
        self.service = service
        self.resource = resource

    async def verify_token(self, token: str) -> AccessToken | None:
        user = self.service.user_by_token_digest(hashlib.sha256(token.encode()).hexdigest())
        if user is None:
            return None
        return AccessToken(token=token, client_id=user.id, subject=user.id, resource=self.resource,
                           scopes=sorted(ROLE_SCOPES[user.role]))


def create_server(
    service: BookingService,
    *,
    default_user: str | None = None,
    audit: AuditLog | None = None,
    metrics: Metrics | None = None,
    http_auth_url: str | None = None,
) -> MCPServer:
    """Build the server.

    `default_user` is who a call acts as when the transport carries no bearer token (stdio, or
    an in-process client). With `http_auth_url` set, HTTP callers must send a bearer token and
    act as its user; the URL is the server's public /mcp address.
    """
    audit = audit or AuditLog()
    metrics = metrics or Metrics()

    def caller() -> Principal:
        token = get_access_token()
        user_id = (token.subject or token.client_id) if token is not None else default_user
        if user_id is None:
            raise PermissionDenied("Permission denied: no user. Send a bearer token or start the server with --user.")
        return service.principal(user_id)

    async def observe(ctx, call_next):
        if ctx.method != "tools/call":
            return await call_next(ctx)
        params = ctx.params or {}
        tool = str(params.get("name"))
        started = time.perf_counter()
        try:
            result = await call_next(ctx)
        except Exception:
            metrics.record(tool, "protocol_error", (time.perf_counter() - started) * 1000, [])
            raise
        ms = (time.perf_counter() - started) * 1000
        outcome, reasons = outcome_of(result)
        metrics.record(tool, outcome, ms, reasons)
        ids = ids_in(params.get("arguments"))
        structured = result.get("structuredContent") if isinstance(result, dict) else None
        if isinstance(structured, dict):
            for key in ("draft_id", "passenger_id"):
                if structured.get(key):
                    ids.setdefault(key, str(structured[key]))
            booking = structured.get("booking")
            if isinstance(booking, dict) and booking.get("booking_id"):
                ids.setdefault("booking_id", booking["booking_id"])
        token = get_access_token()
        user = (token.subject or token.client_id) if token is not None else default_user
        audit.write({"user": user, "tool": tool, "outcome": outcome, "reasons": reasons, "ms": round(ms, 1), **ids})
        return result

    async def hide_unpermitted_tools(ctx, call_next):
        result = await call_next(ctx)
        if ctx.method == "tools/list" and isinstance(result, dict):
            try:
                scopes = caller().scopes
            except PermissionDenied:
                scopes = frozenset()
            result["tools"] = [t for t in result.get("tools", []) if TOOL_SCOPES.get(t.get("name")) in scopes]
        return result

    token_verifier = auth = None
    if http_auth_url:
        token_verifier = StaticTokenVerifier(service, resource=http_auth_url)
        auth = AuthSettings(issuer_url=http_auth_url.rsplit("/", 1)[0], resource_server_url=http_auth_url,
                            validate_token_resource=False)

    server = MCPServer(
        "rehabus",
        title="Rehabus paratransit booking",
        instructions=INSTRUCTIONS,
        version=__version__,
        token_verifier=token_verifier,
        auth=auth,
        middleware=[observe, hide_unpermitted_tools],
    )

    @server.tool(annotations=READ_ONLY)
    def list_passengers() -> PassengerList:
        """List the passengers you act for, with their registered places and whether you can book for them."""
        return service.list_passengers(caller())

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                                             open_world_hint=True))
    def draft_booking(
        passenger_id: str,
        date: Annotated[str, Field(description="Ride date, YYYY-MM-DD.")],
        outbound: LegRequest,
        return_leg: Annotated[LegRequest | None, Field(description="The ride back, if any.")] = None,
        time_window_minutes: Annotated[int, Field(description="How far the pick-up may move from the requested "
                                                              "time, 0-60 minutes.")] = 30,
        accept_waitlist: Annotated[bool, Field(description="Set only if the person said a waitlist place is "
                                                           "acceptable.")] = False,
        keep_partial: Annotated[bool, Field(description="Set only if the person said booking one leg is better "
                                                        "than nothing.")] = False,
    ) -> DraftResult:
        """Ask the booking line for a ride and get a draft. Books nothing.

        Places must be the passenger's registered places (see list_passengers). The result's
        `readback` and `assumptions` must be put to the person before confirm_booking.
        """
        return service.draft(caller(), passenger_id, date, outbound, return_leg, time_window_minutes,
                             accept_waitlist, keep_partial)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                                             open_world_hint=True))
    def confirm_booking(
        draft_id: str,
        confirmation_token: str,
        readback: Annotated[list[ReadbackLeg], Field(description="Every leg exactly as you read it back to the "
                                                                 "person.")],
        accepted_assumptions: Annotated[list[str], Field(description="Ids of the draft's assumptions the person "
                                                                     "accepted.")] = [],  # noqa: B006
        idempotency_key: Annotated[str | None, Field(description="Optional; a retry with the same key never books "
                                                                 "twice.")] = None,
    ) -> ConfirmResult:
        """Book a draft the person approved.

        The server checks each leg of your readback against the draft (date, time, pick-up,
        drop-off) and that every assumption was accepted. Any mismatch means status "not_booked",
        with the reasons; nothing is booked and you must not tell the person it is.
        """
        return service.confirm(caller(), draft_id, confirmation_token, readback, accepted_assumptions,
                               idempotency_key)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False,
                                             open_world_hint=True))
    def cancel_booking(
        booking_id: str,
        confirmation_token: Annotated[str | None, Field(description="Omit to preview; pass the preview's token, "
                                                                    "after the person agrees, to cancel.")] = None,
    ) -> CancelResult:
        """Cancel a booking in two steps: preview first, then cancel with the preview's token."""
        return service.cancel(caller(), booking_id, confirmation_token)

    @server.tool(annotations=READ_ONLY)
    def list_bookings(passenger_id: str | None = None) -> BookingList:
        """List bookings of the passengers you act for, optionally for one passenger."""
        return service.list_bookings(caller(), passenger_id)

    @server.tool(annotations=READ_ONLY)
    def get_booking(booking_id: str) -> Booking:
        """Show one booking."""
        return service.get_booking(caller(), booking_id)

    @server.resource("rehabus://metrics", name="metrics", mime_type="application/json")
    def metrics_resource() -> str:
        """Tool-call counts by outcome, refusal reasons and latency percentiles."""
        return json.dumps(metrics.snapshot(), indent=2)

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "version": __version__})

    @server.custom_route("/metrics", methods=["GET"])
    async def prometheus(request: Request) -> PlainTextResponse:
        return PlainTextResponse(metrics.prometheus(), media_type="text/plain; version=0.0.4")

    return server
