from datetime import date

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from rehabus_mcp.guard import ReadbackLeg
from rehabus_mcp.policy import PermissionDenied, RateLimited, WriteBudget
from rehabus_mcp.service import LegRequest

from .conftest import RIDE_DAY, readback_of, round_trip

DAY = date.fromisoformat(RIDE_DAY)


def family(service):
    return service.principal("wang-family")


def draft(service, who=None, **kwargs):
    out, back = round_trip()
    options = {"outbound": out, "return_leg": back, **kwargs}
    return service.draft(who or family(service), "p01", RIDE_DAY, **options)


def confirm(service, d, who=None, readback=None, accepted=None, **kwargs):
    accepted = [a.id for a in d.assumptions] if accepted is None else accepted
    return service.confirm(who or family(service), d.draft_id, d.confirmation_token,
                           readback if readback is not None else readback_of(d), accepted, **kwargs)


def test_happy_path_books_exactly_the_draft(service):
    d = draft(service)
    assert d.status == "ready" and d.assumptions == []
    assert "09:00 at Home" in d.readback and "16:00 at Linkou Chang Gung" in d.readback
    result = confirm(service, d)
    assert result.status == "booked"
    booking = result.booking
    assert [(leg.leg, leg.time, leg.pickup.key, leg.dropoff.key, leg.status) for leg in booking.legs] == [
        ("outbound", "09:00", "home", "rehab", "booked"), ("return", "16:00", "rehab", "home", "booked")]
    assert service.line.seats(DAY, "09:00") == 0


def test_a_moved_time_must_be_accepted_and_read_back_as_offered(service):
    service.line.set_seats(DAY, "09:00", 0)
    d = draft(service)
    assert [(a.id, a.kind) for a in d.assumptions] == [("outbound-time", "time_shifted")]
    assert d.legs[0].time == "08:50"  # earlier slot wins a tie

    not_accepted = confirm(service, d, accepted=[])
    assert not_accepted.status == "not_booked"
    assert [m.code for m in not_accepted.mismatches] == ["assumption_not_accepted"]

    requested_time = readback_of(d)
    requested_time[0].time = "09:00"
    wrong = confirm(service, d, readback=requested_time)
    assert [m.code for m in wrong.mismatches] == ["time_mismatch"]
    assert wrong.attempts_left == 1

    assert confirm(service, d).status == "booked"


def test_three_failed_confirms_void_the_draft(service):
    d = draft(service)
    bad = readback_of(d)
    bad[1].pickup, bad[1].dropoff = bad[1].dropoff, bad[1].pickup
    assert [confirm(service, d, readback=bad).attempts_left for _ in range(3)] == [2, 1, 0]
    final = confirm(service, d)
    assert final.status == "not_booked" and final.mismatches[0].code == "draft_voided"
    assert service.bookings() == []


def test_forged_and_foreign_tokens_never_book(service):
    d = draft(service)
    forged = service.confirm(family(service), d.draft_id, "x" * 24, readback_of(d), [])
    assert forged.mismatches[0].code == "token_invalid"
    admin = service.principal("office-admin")
    stolen = service.confirm(admin, d.draft_id, d.confirmation_token, readback_of(d), [])
    assert stolen.mismatches[0].code == "not_your_draft"
    missing = service.confirm(family(service), "d-nope", d.confirmation_token, readback_of(d), [])
    assert missing.mismatches[0].code == "draft_not_found"
    assert service.bookings() == []


def test_a_new_draft_supersedes_the_old_one(service):
    old = draft(service)
    new = draft(service, outbound=LegRequest(pickup="home", dropoff="rehab", time="10:00"))
    assert confirm(service, old).mismatches[0].code == "draft_superseded"
    assert confirm(service, new).status == "booked"


def test_drafts_expire(service, clock):
    d = draft(service)
    clock.advance(minutes=11)
    assert confirm(service, d).mismatches[0].code == "draft_expired"


def test_double_confirm_and_idempotency_key_book_once(service):
    d = draft(service)
    first = confirm(service, d, idempotency_key="k1")
    again = confirm(service, d, idempotency_key="k1")
    plain_again = confirm(service, d)
    assert first.status == again.status == plain_again.status == "booked"
    assert first.booking.booking_id == again.booking.booking_id == plain_again.booking.booking_id
    assert len(service.bookings()) == 1
    other = draft(service, outbound=LegRequest(pickup="home", dropoff="clinic", time="11:00"), return_leg=None)
    assert other.status == "not_bookable"  # one booking per passenger per day
    assert "already has booking" in other.problems[0]


def test_slot_taken_between_draft_and_confirm(service):
    d = draft(service)
    service.line.set_seats(DAY, "16:00", 0)  # another caller got the return slot
    result = confirm(service, d)
    assert result.status == "not_booked" and result.mismatches[0].code == "slot_taken"
    assert service.line.seats(DAY, "09:00") == 1  # the outbound hold was released
    redo = draft(service)
    assert redo.legs[1].time == "15:50"
    assert confirm(service, redo).status == "booked"


def test_waitlist_and_partial_bookings_need_consent(service):
    for time in ("15:30", "15:40", "15:50", "16:00", "16:10", "16:20", "16:30"):
        service.line.set_seats(DAY, time, 0)
    full = draft(service)
    assert full.status == "not_bookable"
    assert "waitlist" in full.problems[-1] and "keep_partial" in full.problems[-1]

    waitlisted = draft(service, accept_waitlist=True)
    assert [a.kind for a in waitlisted.assumptions] == ["waitlist"]
    booking = confirm(service, waitlisted).booking
    assert [leg.status for leg in booking.legs] == ["booked", "waitlisted"]


def test_keep_partial_books_one_leg(service):
    for time in ("15:30", "15:40", "15:50", "16:00", "16:10", "16:20", "16:30"):
        service.line.set_seats(DAY, time, 0)
    d = draft(service, keep_partial=True)
    assert [a.kind for a in d.assumptions] == ["leg_dropped"]
    assert [leg.leg for leg in readback_of(d)] == ["outbound"]
    assert "will not be booked" in d.readback
    booking = confirm(service, d).booking
    assert [leg.leg for leg in booking.legs] == ["outbound"]


def test_business_rules_come_back_as_problems_not_drafts(service):
    expired = service.draft(family(service), "p02", RIDE_DAY,
                            LegRequest(pickup="home", dropoff="hospital", time="09:00"))
    assert expired.status == "not_bookable" and "consent" in expired.problems[0]
    too_far = service.draft(family(service), "p01", "2027-01-30", *round_trip())
    assert "days ahead" in too_far.problems[0]
    unknown = service.draft(family(service), "p01", RIDE_DAY, LegRequest(pickup="home", dropoff="mall", time="9:00"))
    assert "not a registered place" in unknown.problems[0]
    backwards = service.draft(family(service), "p01", RIDE_DAY, *round_trip("16:00", "09:00"))
    assert "later than" in backwards.problems[0]
    assert all(d.confirmation_token is None for d in (expired, too_far, unknown, backwards))


def test_permissions(service):
    viewer = service.principal("wang-viewer")
    with pytest.raises(PermissionDenied):
        service.draft(viewer, "p01", RIDE_DAY, *round_trip())
    lin = service.principal("lin-family")
    with pytest.raises(PermissionDenied):
        service.draft(lin, "p01", RIDE_DAY, *round_trip())
    assert [p.id for p in service.list_passengers(viewer).passengers] == ["p01"]
    assert service.list_passengers(viewer).passengers[0].can_book is False
    booking = confirm(service, draft(service)).booking
    with pytest.raises(ToolError, match="that you can see"):
        service.get_booking(lin, booking.booking_id)
    assert service.get_booking(viewer, booking.booking_id).booking_id == booking.booking_id
    with pytest.raises(PermissionDenied):
        service.principal("nobody")


def test_cancel_previews_then_cancels_with_token(service):
    booking = confirm(service, draft(service)).booking
    preview = service.cancel(family(service), booking.booking_id)
    assert preview.status == "preview" and service.get_booking(family(service), booking.booking_id).status == "active"
    wrong = service.cancel(family(service), booking.booking_id, "nope")
    assert wrong.status == "not_cancelled"
    done = service.cancel(family(service), booking.booking_id, preview.confirmation_token)
    assert done.status == "cancelled" and done.booking.cancelled_by == "wang-family"
    assert service.line.seats(DAY, "09:00") == 1
    assert service.cancel(family(service), booking.booking_id).status == "not_cancelled"


def test_write_budget_limits_runaway_loops(service):
    service.budget = WriteBudget(limit=3, per_seconds=60, clock=lambda: 0.0)
    for _ in range(3):
        draft(service)
    with pytest.raises(RateLimited):
        draft(service)
    # Reads are not limited.
    service.list_bookings(family(service))


def test_bad_input_is_a_tool_error(service):
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        service.draft(family(service), "p01", "17/12/2026", *round_trip())
    with pytest.raises(ToolError, match="between 0 and 60"):
        draft(service, time_window_minutes=240)


def test_restore_takes_seats_again(service):
    booking = confirm(service, draft(service)).booking
    fresh = type(service)(passengers=service.passengers, users=service.users, line=type(service.line)(),
                          clock=service.clock)
    fresh.restore([booking])
    assert fresh.line.seats(DAY, "09:00") == 0
    assert fresh.list_bookings(fresh.principal("wang-family")).bookings[0].booking_id == booking.booking_id


def test_readback_leg_model_accepts_what_agents_send():
    leg = ReadbackLeg.model_validate({"leg": "outbound", "date": RIDE_DAY, "time": "9:00", "pickup": "家",
                                      "dropoff": "林口長庚"})
    assert leg.pickup == "家"
