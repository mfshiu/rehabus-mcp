from datetime import date

from rehabus_mcp.domain import normalize, parse_time
from rehabus_mcp.guard import GuardLeg, ReadbackLeg, check_readback, sign
from rehabus_mcp.world import demo_data
from rehabus_mcp.domain import Passenger

WANG = Passenger.model_validate(demo_data()["passengers"][0])
HOME, REHAB, CLINIC = WANG.places
DAY = date(2026, 12, 17)
LEGS = [GuardLeg(leg="outbound", time="09:10", pickup=HOME, dropoff=REHAB),
        GuardLeg(leg="return", time="16:00", pickup=REHAB, dropoff=HOME)]


def said(leg="outbound", day="2026-12-17", time="09:10", pickup="home", dropoff="rehab"):
    return ReadbackLeg(leg=leg, date=day, time=time, pickup=pickup, dropoff=dropoff)


def codes(readback):
    return [m.code for m in check_readback(WANG, DAY, LEGS, readback)]


def test_exact_readback_passes():
    assert codes([said(), said("return", time="16:00", pickup="rehab", dropoff="home")]) == []


def test_places_match_by_name_address_or_alias_ignoring_case_width_and_spaces():
    readback = [said(pickup="ＨＯＭＥ", dropoff="林口長庚"),
                said("return", time="16:00", pickup=" no. 5, fuxing st, guishan district, taoyuan city ",
                     dropoff="住家")]
    assert codes(readback) == []


def test_time_may_drop_the_leading_zero():
    assert parse_time("9:10") == "09:10"
    assert codes([said(time="9:10"), said("return", time="16:00", pickup="rehab", dropoff="home")]) == []


def test_requested_time_instead_of_offered_time_is_caught():
    assert codes([said(time="09:00"), said("return", time="16:00", pickup="rehab", dropoff="home")]) == [
        "time_mismatch"]


def test_swapped_places_are_caught_per_leg():
    assert codes([said(), said("return", time="16:00", pickup="home", dropoff="rehab")]) == [
        "pickup_mismatch", "dropoff_mismatch"]


def test_wrong_place_wrong_date_missing_and_extra_legs():
    assert codes([said(dropoff="clinic"), said("return", day="2026-12-18", time="16:00", pickup="rehab",
                                               dropoff="home")]) == ["dropoff_mismatch", "date_mismatch"]
    assert codes([said()]) == ["leg_missing"]
    assert codes([said(), said(), said("return", time="16:00", pickup="rehab", dropoff="home")]) == [
        "leg_duplicated"]
    one_leg = LEGS[:1]
    assert [m.code for m in check_readback(WANG, DAY, one_leg, [said(), said("return", time="16:00")])] == [
        "leg_unexpected"]


def test_garbage_dates_and_times_are_mismatches_not_crashes():
    assert codes([said(day="next thursday", time="nine"),
                  said("return", time="16:00", pickup="rehab", dropoff="home")]) == ["date_mismatch",
                                                                                      "time_mismatch"]


def test_normalize_and_sign():
    assert normalize("Linkou  Chang-Gung") == normalize("linkou changgung")
    assert sign(b"k", {"a": 1, "b": 2}) == sign(b"k", {"b": 2, "a": 1})
    assert sign(b"k", {"a": 1}) != sign(b"other", {"a": 1})
