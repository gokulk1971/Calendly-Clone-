from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.slots import AvailabilityRule, BusyInterval, available_slots

UTC = timezone.utc
LA = "America/Los_Angeles"
NY = "America/New_York"
KOLKATA = "Asia/Kolkata"

# Far enough in the past that the "already started" filter stays out of the way.
PAST = datetime(2020, 1, 1, tzinfo=UTC)


def _clocks(slots: list[datetime], zone: str) -> list[str]:
    return [slot.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M") for slot in slots]


def test_window_that_crosses_midnight_splits_across_guest_dates() -> None:
    rules = [AvailabilityRule(weekday=0, start=time(22, 0), end=time(2, 0))]
    common = dict(
        rules=rules,
        duration_minutes=30,
        host_zone=LA,
        guest_zone=LA,
        now=PAST,
    )

    monday = _clocks(available_slots(guest_date=date(2026, 1, 5), **common), LA)
    tuesday = _clocks(available_slots(guest_date=date(2026, 1, 6), **common), LA)

    assert monday == [
        "2026-01-05 22:00",
        "2026-01-05 22:30",
        "2026-01-05 23:00",
        "2026-01-05 23:30",
    ]
    assert tuesday == [
        "2026-01-06 00:00",
        "2026-01-06 00:30",
        "2026-01-06 01:00",
        "2026-01-06 01:30",
    ]
    # 22:00 PST is 06:00 UTC the next day.
    assert available_slots(guest_date=date(2026, 1, 5), **common)[0] == datetime(2026, 1, 6, 6, 0, tzinfo=UTC)


def test_guest_ahead_of_host_sees_slots_on_the_guest_calendar() -> None:
    rules = [AvailabilityRule(weekday=3, start=time(9, 0), end=time(17, 0))]
    common = dict(
        rules=rules,
        duration_minutes=60,
        host_zone=NY,
        guest_zone=KOLKATA,
        now=PAST,
    )

    # 09:00 EST is 19:30 IST. Hours after 13:00 EST land on the next IST date.
    assert _clocks(available_slots(guest_date=date(2026, 1, 15), **common), KOLKATA) == [
        "2026-01-15 19:30",
        "2026-01-15 20:30",
        "2026-01-15 21:30",
        "2026-01-15 22:30",
        "2026-01-15 23:30",
    ]
    assert _clocks(available_slots(guest_date=date(2026, 1, 16), **common), KOLKATA) == [
        "2026-01-16 00:30",
        "2026-01-16 01:30",
        "2026-01-16 02:30",
    ]


def test_booked_slot_is_removed_and_a_touching_booking_is_not() -> None:
    rules = [AvailabilityRule(weekday=3, start=time(9, 0), end=time(12, 0))]
    common = dict(
        rules=rules,
        duration_minutes=60,
        guest_date=date(2026, 1, 15),
        host_zone=NY,
        guest_zone=NY,
        now=PAST,
    )
    open_slots = available_slots(**common)
    taken = open_slots[1]
    remaining = available_slots(
        **common,
        busy=[BusyInterval(start=taken, end=taken + timedelta(hours=1))],
    )

    assert _clocks(open_slots, NY) == [
        "2026-01-15 09:00",
        "2026-01-15 10:00",
        "2026-01-15 11:00",
    ]
    assert taken not in remaining
    assert len(remaining) == len(open_slots) - 1

    # 10:00–11:00 touches the 09:00 slot only at its end, so 09:00 stays bookable.
    nine = open_slots[0]
    after_touch = available_slots(
        **common,
        busy=[BusyInterval(start=nine + timedelta(hours=1), end=nine + timedelta(hours=2))],
    )
    assert nine in after_touch
    assert taken not in after_touch


def test_partial_overlap_blocks_the_slot() -> None:
    rules = [AvailabilityRule(weekday=3, start=time(9, 0), end=time(11, 0))]
    guest_date = date(2026, 1, 15)
    open_slots = available_slots(
        rules=rules,
        duration_minutes=60,
        guest_date=guest_date,
        host_zone=NY,
        guest_zone=NY,
        now=PAST,
    )
    nine = open_slots[0]
    remaining = available_slots(
        rules=rules,
        duration_minutes=60,
        guest_date=guest_date,
        host_zone=NY,
        guest_zone=NY,
        now=PAST,
        busy=[BusyInterval(start=nine + timedelta(minutes=30), end=nine + timedelta(minutes=45))],
    )
    assert nine not in remaining


def test_slots_inside_the_notice_window_are_removed() -> None:
    rules = [AvailabilityRule(weekday=3, start=time(9, 0), end=time(12, 0))]
    guest_date = date(2026, 1, 15)
    open_slots = available_slots(
        rules=rules,
        duration_minutes=60,
        guest_date=guest_date,
        host_zone=NY,
        guest_zone=NY,
        now=PAST,
    )
    remaining = available_slots(
        rules=rules,
        duration_minutes=60,
        guest_date=guest_date,
        host_zone=NY,
        guest_zone=NY,
        now=open_slots[0] - timedelta(minutes=10),
        min_notice_minutes=15,
    )
    assert remaining == open_slots[1:]


def test_slots_that_already_started_are_removed() -> None:
    rules = [AvailabilityRule(weekday=3, start=time(9, 0), end=time(12, 0))]
    guest_date = date(2026, 1, 15)
    open_slots = available_slots(
        rules=rules,
        duration_minutes=60,
        guest_date=guest_date,
        host_zone=NY,
        guest_zone=NY,
        now=PAST,
    )
    remaining = available_slots(
        rules=rules,
        duration_minutes=60,
        guest_date=guest_date,
        host_zone=NY,
        guest_zone=NY,
        now=open_slots[0] + timedelta(minutes=1),
    )
    assert remaining == open_slots[1:]


def test_spring_forward_skips_the_missing_hour() -> None:
    # 2026-03-08, America/New_York jumps from 02:00 EST to 03:00 EDT.
    rules = [AvailabilityRule(weekday=6, start=time(1, 0), end=time(4, 0))]
    slots = available_slots(
        rules=rules,
        duration_minutes=30,
        guest_date=date(2026, 3, 8),
        host_zone=NY,
        guest_zone=NY,
        now=PAST,
    )
    assert _clocks(slots, NY) == [
        "2026-03-08 01:00",
        "2026-03-08 01:30",
        "2026-03-08 03:00",
        "2026-03-08 03:30",
    ]


def test_fall_back_offers_both_occurrences_of_the_repeated_hour() -> None:
    # 2026-11-01, America/New_York repeats 01:00–02:00.
    rules = [AvailabilityRule(weekday=6, start=time(0, 30), end=time(2, 0))]
    slots = available_slots(
        rules=rules,
        duration_minutes=30,
        guest_date=date(2026, 11, 1),
        host_zone=NY,
        guest_zone=NY,
        now=PAST,
    )
    assert len(slots) == len(set(slots))
    assert _clocks(slots, NY) == [
        "2026-11-01 00:30",
        "2026-11-01 01:00",
        "2026-11-01 01:30",
        "2026-11-01 01:00",
        "2026-11-01 01:30",
    ]
    offsets = [slot.astimezone(ZoneInfo(NY)).utcoffset() for slot in slots]
    assert offsets[1] == timedelta(hours=-4)
    assert offsets[3] == timedelta(hours=-5)


def test_overlapping_rules_do_not_duplicate_a_slot() -> None:
    rules = [
        AvailabilityRule(weekday=3, start=time(9, 0), end=time(11, 0)),
        AvailabilityRule(weekday=3, start=time(10, 0), end=time(12, 0)),
    ]
    slots = available_slots(
        rules=rules,
        duration_minutes=60,
        guest_date=date(2026, 1, 15),
        host_zone=NY,
        guest_zone=NY,
        now=PAST,
    )
    assert _clocks(slots, NY) == [
        "2026-01-15 09:00",
        "2026-01-15 10:00",
        "2026-01-15 11:00",
    ]


def test_invalid_rules_and_times_are_rejected() -> None:
    with pytest.raises(ValueError):
        AvailabilityRule(weekday=7, start=time(9, 0), end=time(10, 0))
    with pytest.raises(ValueError):
        available_slots(
            rules=[],
            duration_minutes=0,
            guest_date=date(2026, 1, 15),
            host_zone=NY,
            guest_zone=NY,
        )
    with pytest.raises(ValueError):
        BusyInterval(start=datetime(2026, 1, 15, 15, tzinfo=UTC), end=datetime(2026, 1, 15, 15, tzinfo=UTC))
    with pytest.raises(ValueError):
        BusyInterval(start=datetime(2026, 1, 15, 15), end=datetime(2026, 1, 15, 16))
