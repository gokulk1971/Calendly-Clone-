"""Turn a host's weekly hours into bookable instants.

Every instant this module returns is timezone-aware UTC. Weekly hours are
clock times in the host's zone. A guest date is a calendar day in the
guest's zone. Conversion happens here so pages only format the result.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class AvailabilityRule:
    """One weekly window in the host's local clock.

    weekday uses Monday = 0 through Sunday = 6. start and end are naive
    clock times. The window is half-open: [start, end). When end is earlier
    than or equal to start, the window continues into the next day, so
    22:00–02:00 crosses midnight and 00:00–00:00 is the whole day.
    """

    weekday: int
    start: time
    end: time

    def __post_init__(self) -> None:
        if self.weekday not in range(7):
            raise ValueError("weekday must be 0 (Monday) through 6 (Sunday)")
        if self.start.tzinfo is not None or self.end.tzinfo is not None:
            raise ValueError("availability times must be naive clock times")


@dataclass(frozen=True)
class BusyInterval:
    """A half-open interval that blocks slots, usually an existing booking."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        start = _as_utc(self.start, "busy start")
        end = _as_utc(self.end, "busy end")
        if end <= start:
            raise ValueError("busy end must be after busy start")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)


def available_slots(
    *,
    rules: list[AvailabilityRule] | tuple[AvailabilityRule, ...],
    duration_minutes: int,
    guest_date: date,
    host_zone: str | ZoneInfo,
    guest_zone: str | ZoneInfo,
    busy: list[BusyInterval] | tuple[BusyInterval, ...] = (),
    now: datetime | None = None,
    slot_step_minutes: int | None = None,
    min_notice_minutes: int = 0,
) -> list[datetime]:
    """Slot starts, in UTC, that a guest can book on guest_date.

    A slot is kept when it fits entirely inside a host window, its start
    falls on guest_date in the guest's zone, it does not overlap a busy
    interval, and it does not start before now. Touching a busy interval
    at an edge does not count as overlap. now defaults to the current UTC
    time. slot_step_minutes defaults to the meeting duration, so slots
    do not overlap each other.
    """

    if duration_minutes <= 0:
        raise ValueError("duration_minutes must be positive")
    step_minutes = duration_minutes if slot_step_minutes is None else slot_step_minutes
    if step_minutes <= 0:
        raise ValueError("slot_step_minutes must be positive")
    if min_notice_minutes < 0:
        raise ValueError("min_notice_minutes must be zero or more")

    host = _zone(host_zone)
    guest = _zone(guest_zone)
    moment = datetime.now(timezone.utc) if now is None else _as_utc(now, "now")
    earliest = moment + timedelta(minutes=min_notice_minutes)
    duration = timedelta(minutes=duration_minutes)
    step = timedelta(minutes=step_minutes)

    guest_start = _as_utc(
        datetime(guest_date.year, guest_date.month, guest_date.day, tzinfo=guest),
        "guest date",
    )
    guest_end = _as_utc(guest_start.astimezone(guest) + timedelta(days=1), "guest date")

    blocked = tuple(busy)
    found: set[datetime] = set()
    for window_start, window_end in _windows(rules, host, guest_start, guest_end):
        cursor = window_start
        while cursor + duration <= window_end:
            slot_end = cursor + duration
            starts_on_guest_day = guest_start <= cursor < guest_end
            if starts_on_guest_day and cursor >= earliest and not _blocked(cursor, slot_end, blocked):
                found.add(cursor)
            cursor += step

    return sorted(found)


def _windows(
    rules: list[AvailabilityRule] | tuple[AvailabilityRule, ...],
    host: ZoneInfo,
    guest_start: datetime,
    guest_end: datetime,
) -> list[tuple[datetime, datetime]]:
    """Host windows, as UTC instants, that could start a slot on the guest day.

    The scan is wider than the guest day because a window can open the
    evening before and because a guest day is not the same calendar day
    as the host's.
    """

    first = (guest_start - timedelta(days=2)).astimezone(host).date()
    last = (guest_end + timedelta(days=1)).astimezone(host).date()
    windows: list[tuple[datetime, datetime]] = []
    day = first
    while day <= last:
        for rule in rules:
            if rule.weekday != day.weekday():
                continue
            start = _resolve_local(day, rule.start, host, fold=0)
            end_day = day if rule.end > rule.start else day + timedelta(days=1)
            # An end inside a repeated hour should include that hour, so prefer
            # the later occurrence. A start prefers the earlier one.
            end = _resolve_local(end_day, rule.end, host, fold=1)
            if start is None or end is None or end <= start:
                continue
            windows.append((start, end))
        day += timedelta(days=1)
    return windows


def _resolve_local(day: date, clock: time, zone: ZoneInfo, *, fold: int) -> datetime | None:
    """UTC instant for a clock time, or None if that clock time never happens.

    Spring-forward gaps (a 02:30 that is skipped) return None. Fall-back
    hours happen twice; fold 0 is the first occurrence and fold 1 is the second.
    """

    local = datetime(
        day.year,
        day.month,
        day.day,
        clock.hour,
        clock.minute,
        clock.second,
        clock.microsecond,
        tzinfo=zone,
        fold=fold,
    )
    back = local.astimezone(timezone.utc).astimezone(zone)
    clock_matches = (
        back.date() == day
        and back.hour == clock.hour
        and back.minute == clock.minute
        and back.second == clock.second
        and back.microsecond == clock.microsecond
    )
    if not clock_matches:
        return None
    return local.astimezone(timezone.utc)


def _blocked(start: datetime, end: datetime, busy: tuple[BusyInterval, ...]) -> bool:
    return any(start < block.end and end > block.start for block in busy)


def _as_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _zone(value: str | ZoneInfo) -> ZoneInfo:
    if isinstance(value, ZoneInfo):
        return value
    return ZoneInfo(value)
