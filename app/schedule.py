"""Load a host's hours and book a slot the engine says is open."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Booking, EventType, User, WeeklyWindow
from app.slots import AvailabilityRule, BusyInterval, available_slots

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+\Z")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class UnknownHost(Exception):
    pass


class FormError(Exception):
    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class SlotUnavailable(Exception):
    pass


@dataclass(frozen=True)
class EventPage:
    slug: str
    host_name: str
    host_zone: str
    title: str
    duration_minutes: int
    hours: tuple[str, ...]


@dataclass(frozen=True)
class SlotChoice:
    start: str
    label: str


@dataclass(frozen=True)
class SavedBooking:
    id: int
    slug: str
    host_name: str
    host_zone: str
    title: str
    duration_minutes: int
    guest_name: str
    guest_email: str
    guest_timezone: str
    guest_when: str
    host_when: str


def event_page(session: Session, slug: str) -> EventPage | None:
    loaded = _load(session, slug)
    if loaded is None:
        return None
    user, event, windows = loaded
    hours = tuple(
        f"{_WEEKDAYS[window.weekday]} · {_format_minute(window.start_minute)} – {_format_minute(window.end_minute)}"
        for window in sorted(windows, key=lambda item: (item.weekday, item.start_minute))
    )
    return EventPage(
        slug=user.slug,
        host_name=user.name,
        host_zone=user.timezone,
        title=event.title,
        duration_minutes=event.duration_minutes,
        hours=hours,
    )


def open_choices(
    session: Session,
    slug: str,
    guest_date: date,
    guest_zone: str,
    now: datetime | None = None,
) -> list[SlotChoice] | None:
    loaded = _load(session, slug)
    if loaded is None:
        return None
    user, event, windows = loaded
    slots = available_slots(
        rules=_rules(windows),
        duration_minutes=event.duration_minutes,
        guest_date=guest_date,
        host_zone=user.timezone,
        guest_zone=guest_zone,
        busy=_busy(session, event.id),
        now=now,
    )
    zone = ZoneInfo(guest_zone)
    labels = [_format_clock(slot.astimezone(zone)) for slot in slots]
    duplicated = len(labels) != len(set(labels))
    choices: list[SlotChoice] = []
    for slot, label in zip(slots, labels, strict=True):
        if duplicated:
            offset = slot.astimezone(zone).strftime("%z")
            label = f"{label} (UTC{offset[:3]}:{offset[3:]})"
        choices.append(SlotChoice(start=slot.isoformat(), label=label))
    return choices


def book_slot(
    session: Session,
    slug: str,
    *,
    guest_name: str,
    guest_email: str,
    guest_timezone: str,
    start: datetime,
    now: datetime | None = None,
) -> Booking:
    loaded = _load(session, slug)
    if loaded is None:
        raise UnknownHost(slug)

    name = _clean_name(guest_name)
    email = _clean_email(guest_email)
    try:
        guest_zone = ZoneInfo(guest_timezone)
    except ZoneInfoNotFoundError as exc:
        raise FormError("Choose a valid time zone.") from exc

    user, event, windows = loaded
    start_utc = start.astimezone(timezone.utc).replace(microsecond=0)
    guest_date = start_utc.astimezone(guest_zone).date()
    open_slots = available_slots(
        rules=_rules(windows),
        duration_minutes=event.duration_minutes,
        guest_date=guest_date,
        host_zone=user.timezone,
        guest_zone=guest_zone,
        busy=_busy(session, event.id),
        now=now,
    )
    allowed = {slot.replace(microsecond=0) for slot in open_slots}
    if start_utc not in allowed:
        raise SlotUnavailable()

    booking = Booking(
        event_type_id=event.id,
        guest_name=name,
        guest_email=email,
        guest_timezone=str(guest_zone),
        start_utc=start_utc,
        end_utc=start_utc + timedelta(minutes=event.duration_minutes),
    )
    session.add(booking)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise SlotUnavailable() from exc
    return booking


def saved_booking(session: Session, slug: str, booking_id: int) -> SavedBooking | None:
    booking = session.get(Booking, booking_id)
    if booking is None:
        return None
    event = booking.event_type
    user = event.owner
    if user.slug != slug:
        return None
    return SavedBooking(
        id=booking.id,
        slug=user.slug,
        host_name=user.name,
        host_zone=user.timezone,
        title=event.title,
        duration_minutes=event.duration_minutes,
        guest_name=booking.guest_name,
        guest_email=booking.guest_email,
        guest_timezone=booking.guest_timezone,
        guest_when=format_when(booking.start_utc, booking.guest_timezone),
        host_when=format_when(booking.start_utc, user.timezone),
    )


def format_when(instant: datetime, zone_name: str) -> str:
    local = instant.astimezone(ZoneInfo(zone_name))
    clock = _format_clock(local)
    return f"{local.strftime('%A, %B')} {local.day}, {local.year} at {clock}"


def _load(session: Session, slug: str) -> tuple[User, EventType, list[WeeklyWindow]] | None:
    user = session.scalar(select(User).where(User.slug == slug))
    if user is None:
        return None
    event = session.scalar(select(EventType).where(EventType.user_id == user.id))
    if event is None:
        return None
    windows = list(
        session.scalars(select(WeeklyWindow).where(WeeklyWindow.event_type_id == event.id)).all()
    )
    return user, event, windows


def _rules(windows: list[WeeklyWindow]) -> list[AvailabilityRule]:
    return [
        AvailabilityRule(
            weekday=window.weekday,
            start=_clock(window.start_minute),
            end=_clock(window.end_minute),
        )
        for window in windows
    ]


def _busy(session: Session, event_id: int) -> list[BusyInterval]:
    bookings = session.scalars(select(Booking).where(Booking.event_type_id == event_id)).all()
    return [BusyInterval(start=booking.start_utc, end=booking.end_utc) for booking in bookings]


def _clock(minute: int) -> time:
    if minute == 24 * 60:
        return time(0, 0)
    if not 0 <= minute < 24 * 60:
        raise ValueError("minute must be inside a day")
    return time(minute // 60, minute % 60)


def _format_minute(minute: int) -> str:
    if minute in (0, 24 * 60):
        return _format_clock(time(0, 0))
    return _format_clock(_clock(minute))


def _format_clock(value: datetime | time) -> str:
    if isinstance(value, datetime):
        hour_24 = value.hour
        minute = value.minute
    else:
        hour_24 = value.hour
        minute = value.minute
    hour = hour_24 % 12 or 12
    suffix = "AM" if hour_24 < 12 else "PM"
    return f"{hour}:{minute:02d} {suffix}"


def _clean_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not cleaned or len(cleaned) > 120:
        raise FormError("Enter your name.")
    return cleaned


def _clean_email(email: str) -> str:
    cleaned = email.strip()
    if not _EMAIL.fullmatch(cleaned) or len(cleaned) > 200:
        raise FormError("Enter a valid email address.")
    return cleaned
