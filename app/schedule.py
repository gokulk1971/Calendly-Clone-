"""Load a host's hours and book a slot the engine says is open."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Booking, EventType, Guest, User, WeeklyWindow
from app.slots import AvailabilityRule, BusyInterval, available_slots

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+\Z")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
CANCEL_CHOICES = (
    ("conflict", "Schedule conflict"),
    ("unneeded", "No longer needed"),
    ("reschedule", "Need to reschedule"),
)
_CANCEL_LABELS = dict(CANCEL_CHOICES)
DURATION_CHOICES = (15, 30, 60)
LOCATION_CHOICES = (("zoom", "Zoom"), ("meet", "Google Meet"))
_LOCATION_LABELS = dict(LOCATION_CHOICES)
DEFAULT_DURATION = 30
DEFAULT_LOCATION = "zoom"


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
class DayHours:
    weekday: int
    label: str
    open: bool
    start: str
    end: str


@dataclass(frozen=True)
class HostBooking:
    id: int
    guest_name: str
    guest_email: str
    when: str
    guest_timezone: str
    calendar_url: str
    cancel_reason: str = ""
    cancelled_by: str = ""
    duration_minutes: int = 30
    location: str = ""
    location_label: str = ""
    meeting_link: str = ""
    chat_status: str = "early"
    chat_open: bool = False


@dataclass(frozen=True)
class HostPage:
    slug: str
    name: str
    timezone: str
    title: str
    duration_minutes: int
    days: tuple[DayHours, ...]
    upcoming: tuple[HostBooking, ...]
    cancelled: tuple[HostBooking, ...]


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
    cancelled: bool
    guest_id: int | None
    calendar_url: str
    cancel_reason: str
    cancelled_by: str
    location: str
    location_label: str
    meeting_link: str
    chat_status: str
    chat_open: bool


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
    ignore_booking_id: int | None = None,
    duration_minutes: int | None = None,
) -> list[SlotChoice] | None:
    loaded = _load(session, slug)
    if loaded is None:
        return None
    user, event, windows = loaded
    minutes = duration_minutes if duration_minutes is not None else DEFAULT_DURATION
    slots = available_slots(
        rules=_rules(windows),
        duration_minutes=minutes,
        guest_date=guest_date,
        host_zone=user.timezone,
        guest_zone=guest_zone,
        busy=_busy(session, event.id, ignore_booking_id),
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
    guest: Guest,
    guest_timezone: str,
    start: datetime,
    duration_minutes: int = DEFAULT_DURATION,
    location: str = DEFAULT_LOCATION,
    now: datetime | None = None,
) -> Booking:
    loaded = _load(session, slug)
    if loaded is None:
        raise UnknownHost(slug)

    name = guest.name
    email = guest.email
    try:
        guest_zone = ZoneInfo(guest_timezone)
    except ZoneInfoNotFoundError as exc:
        raise FormError("Choose a valid time zone.") from exc

    minutes = parse_duration(duration_minutes)
    place = parse_location(location)
    user, event, windows = loaded
    start_utc = start.astimezone(timezone.utc).replace(microsecond=0)
    guest_date = start_utc.astimezone(guest_zone).date()
    open_slots = available_slots(
        rules=_rules(windows),
        duration_minutes=minutes,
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
        guest_id=guest.id,
        guest_name=name,
        guest_email=email,
        guest_timezone=str(guest_zone),
        start_utc=start_utc,
        end_utc=start_utc + timedelta(minutes=minutes),
        cancelled=False,
        duration_minutes=minutes,
        location=place,
    )
    session.add(booking)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise SlotUnavailable() from exc
    return booking


def saved_booking(session: Session, slug: str, booking_id: int, now: datetime | None = None) -> SavedBooking | None:
    booking = session.get(Booking, booking_id)
    if booking is None:
        return None
    event = booking.event_type
    user = event.owner
    if user.slug != slug:
        return None
    from app.chat import chat_status

    status = chat_status(booking, now)
    return SavedBooking(
        id=booking.id,
        slug=user.slug,
        host_name=user.name,
        host_zone=user.timezone,
        title=event.title,
        duration_minutes=_booking_duration(booking),
        guest_name=booking.guest_name,
        guest_email=booking.guest_email,
        guest_timezone=booking.guest_timezone,
        guest_when=format_when(booking.start_utc, booking.guest_timezone),
        host_when=format_when(booking.start_utc, user.timezone),
        cancelled=booking.cancelled,
        guest_id=booking.guest_id,
        cancel_reason=booking.cancel_reason or "",
        cancelled_by=_cancelled_by_label(booking.cancelled_by),
        location=booking.location or "",
        location_label=_location_label(booking.location),
        meeting_link=booking.meeting_link or "",
        chat_status=status,
        chat_open=status == "open",
        calendar_url=google_calendar_url(
            title=f"{event.title} with {user.name}",
            start=booking.start_utc,
            end=booking.end_utc,
            details=_calendar_details(f"Meeting with {user.name}.", booking),
        ),
    )


def cancel_booking(
    session: Session,
    booking_id: int,
    *,
    host_slug: str | None = None,
    guest: Guest | None = None,
    reason: str = "",
) -> Booking:
    """Cancel a meeting. The time is free again because cancelled rows are ignored."""

    booking = session.get(Booking, booking_id)
    if booking is None or booking.cancelled:
        raise FormError("That meeting is already cancelled.")
    user = booking.event_type.owner
    if host_slug is not None and user.slug != host_slug:
        raise FormError("That meeting is not on this host's calendar.")
    if guest is not None and not _guest_owns(booking, guest):
        raise FormError("That meeting belongs to another client.")
    if host_slug is None and guest is None:
        raise FormError("Sign in to cancel this meeting.")
    cleaned = " ".join(reason.split())
    if not cleaned:
        raise FormError("Choose a reason for cancelling.")
    if len(cleaned) > 300:
        raise FormError("Keep the reason under 300 characters.")
    booking.cancelled = True
    booking.cancel_reason = cleaned
    booking.cancelled_by = "host" if host_slug is not None else "client"
    session.commit()
    return booking


def parse_duration(raw) -> int:
    try:
        minutes = int(raw)
    except (TypeError, ValueError) as exc:
        raise FormError("Choose a 15, 30, or 60 minute meeting.") from exc
    if minutes not in DURATION_CHOICES:
        raise FormError("Choose a 15, 30, or 60 minute meeting.")
    return minutes


def parse_location(raw) -> str:
    value = str(raw or "").strip().lower()
    if value not in _LOCATION_LABELS:
        raise FormError("Choose Zoom or Google Meet.")
    return value


def save_meeting_link(session: Session, booking_id: int, *, host_slug: str, link: str) -> Booking:
    booking = session.get(Booking, booking_id)
    if booking is None or booking.cancelled:
        raise FormError("That meeting cannot take a link.")
    if booking.event_type.owner.slug != host_slug:
        raise FormError("That meeting is not on this host's calendar.")
    cleaned = link.strip()
    if not cleaned.startswith("https://") and not cleaned.startswith("http://"):
        raise FormError("Enter a full meeting link starting with https://")
    if len(cleaned) > 500:
        raise FormError("Keep the link under 500 characters.")
    booking.meeting_link = cleaned
    session.commit()
    return booking


def resolve_cancel_reason(choice: str, custom_reason: str) -> str:
    if choice in _CANCEL_LABELS:
        return _CANCEL_LABELS[choice]
    if choice == "custom":
        cleaned = " ".join(custom_reason.split())
        if not cleaned:
            raise FormError("Enter a custom reason.")
        if len(cleaned) > 300:
            raise FormError("Keep the reason under 300 characters.")
        return cleaned
    raise FormError("Choose a reason for cancelling.")


def guest_bookings(session: Session, guest: Guest, now: datetime | None = None) -> list[SavedBooking]:
    return _guest_saved(session, guest, cancelled=False, now=now)


def guest_cancelled_bookings(session: Session, guest: Guest, now: datetime | None = None) -> list[SavedBooking]:
    return _guest_saved(session, guest, cancelled=True, now=now)


def _guest_saved(
    session: Session,
    guest: Guest,
    *,
    cancelled: bool,
    now: datetime | None = None,
) -> list[SavedBooking]:
    filters = [
        Booking.cancelled.is_(cancelled),
        (Booking.guest_id == guest.id) | (Booking.guest_email == guest.email),
    ]
    if cancelled:
        moment = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
        filters.append(Booking.start_utc >= moment)
        filters.append(Booking.cancel_reason.is_not(None))
        filters.append(Booking.cancel_reason != "")
    bookings = session.scalars(select(Booking).where(*filters).order_by(Booking.start_utc)).all()
    saved: list[SavedBooking] = []
    for booking in bookings:
        item = saved_booking(session, booking.event_type.owner.slug, booking.id, now=now)
        if item is not None:
            saved.append(item)
    return saved


def _guest_owns(booking: Booking, guest: Guest) -> bool:
    if booking.guest_id == guest.id:
        return True
    return booking.guest_email.lower() == guest.email.lower()


def host_page(session: Session, slug: str, now: datetime | None = None) -> HostPage | None:
    loaded = _load(session, slug)
    if loaded is None:
        return None
    user, event, windows = loaded
    return _host_page(
        user,
        event,
        windows,
        _upcoming(session, event, user.timezone, now),
        _cancelled(session, event, user.timezone, now),
    )


def save_host(
    session: Session,
    slug: str,
    *,
    name: str,
    timezone_name: str,
    title: str,
    days: list[DayHours] | tuple[DayHours, ...],
) -> HostPage:
    """Replace the host profile and weekly hours. One window per open day."""

    loaded = _load(session, slug)
    if loaded is None:
        raise UnknownHost(slug)

    cleaned_name = _clean_label(name, "Enter the host name.", 120)
    cleaned_title = _clean_label(title, "Enter a meeting title.", 160)
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise FormError("Choose a valid time zone.") from exc

    parsed: list[tuple[int, int, int]] = []
    for day in days:
        if not day.open:
            continue
        start_minute = _parse_hhmm(day.start, day.label)
        end_minute = _parse_hhmm(day.end, day.label)
        if end_minute <= start_minute:
            raise FormError(f"{day.label} must end after it starts.")
        parsed.append((day.weekday, start_minute, end_minute))

    user, event, windows = loaded
    user.name = cleaned_name
    user.timezone = timezone_name
    event.title = cleaned_title
    for window in windows:
        session.delete(window)
    session.flush()
    event.windows = [
        WeeklyWindow(weekday=weekday, start_minute=start_minute, end_minute=end_minute)
        for weekday, start_minute, end_minute in parsed
    ]
    session.commit()
    saved = host_page(session, slug)
    if saved is None:
        raise UnknownHost(slug)
    return saved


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


def _host_page(
    user: User,
    event: EventType,
    windows: list[WeeklyWindow],
    upcoming: tuple[HostBooking, ...],
    cancelled: tuple[HostBooking, ...],
) -> HostPage:
    by_day: dict[int, list[WeeklyWindow]] = {weekday: [] for weekday in range(7)}
    for window in windows:
        by_day.setdefault(window.weekday, []).append(window)
    days: list[DayHours] = []
    for weekday, label in enumerate(_WEEKDAYS):
        group = by_day.get(weekday, [])
        if not group:
            days.append(DayHours(weekday, label, False, "09:00", "17:00"))
            continue
        start = min(item.start_minute for item in group)
        end = max(item.end_minute for item in group)
        days.append(DayHours(weekday, label, True, _hhmm(start), _hhmm(end)))
    return HostPage(
        slug=user.slug,
        name=user.name,
        timezone=user.timezone,
        title=event.title,
        duration_minutes=event.duration_minutes,
        days=tuple(days),
        upcoming=upcoming,
        cancelled=cancelled,
    )


def _upcoming(
    session: Session,
    event: EventType,
    host_zone: str,
    now: datetime | None,
) -> tuple[HostBooking, ...]:
    moment = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    bookings = session.scalars(
        select(Booking)
        .where(
            Booking.event_type_id == event.id,
            Booking.end_utc > moment,
            Booking.cancelled.is_(False),
        )
        .order_by(Booking.start_utc)
    ).all()
    from app.chat import chat_status

    return tuple(
        HostBooking(
            id=booking.id,
            guest_name=booking.guest_name,
            guest_email=booking.guest_email,
            when=format_when(booking.start_utc, host_zone),
            guest_timezone=booking.guest_timezone,
            calendar_url=google_calendar_url(
                title=f"{event.title} with {booking.guest_name}",
                start=booking.start_utc,
                end=booking.end_utc,
                details=_calendar_details(
                    f"Meeting with {booking.guest_name} ({booking.guest_email}).",
                    booking,
                ),
            ),
            duration_minutes=_booking_duration(booking),
            location=booking.location or "",
            location_label=_location_label(booking.location),
            meeting_link=booking.meeting_link or "",
            chat_status=chat_status(booking, moment),
            chat_open=chat_status(booking, moment) == "open",
        )
        for booking in bookings
    )


def _cancelled(
    session: Session,
    event: EventType,
    host_zone: str,
    now: datetime | None,
) -> tuple[HostBooking, ...]:
    moment = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    bookings = session.scalars(
        select(Booking)
        .where(
            Booking.event_type_id == event.id,
            Booking.start_utc >= moment,
            Booking.cancelled.is_(True),
            Booking.cancel_reason.is_not(None),
            Booking.cancel_reason != "",
        )
        .order_by(Booking.start_utc)
    ).all()
    return tuple(
        HostBooking(
            id=booking.id,
            guest_name=booking.guest_name,
            guest_email=booking.guest_email,
            when=format_when(booking.start_utc, host_zone),
            guest_timezone=booking.guest_timezone,
            calendar_url="",
            cancel_reason=booking.cancel_reason or "",
            cancelled_by=_cancelled_by_label(booking.cancelled_by),
        )
        for booking in bookings
    )


def reschedule_booking(
    session: Session,
    booking_id: int,
    *,
    start: datetime,
    host_slug: str | None = None,
    guest: Guest | None = None,
    guest_timezone: str | None = None,
    now: datetime | None = None,
) -> Booking:
    """Move a meeting to another open slot. The old time becomes free."""

    booking = session.get(Booking, booking_id)
    if booking is None or booking.cancelled:
        raise FormError("That meeting cannot be rescheduled.")
    user = booking.event_type.owner
    if host_slug is not None and user.slug != host_slug:
        raise FormError("That meeting is not on this host's calendar.")
    if guest is not None and not _guest_owns(booking, guest):
        raise FormError("That meeting belongs to another client.")
    if host_slug is None and guest is None:
        raise FormError("Sign in to reschedule this meeting.")

    zone_name = guest_timezone or booking.guest_timezone
    try:
        guest_zone = ZoneInfo(zone_name)
    except ZoneInfoNotFoundError as exc:
        raise FormError("Choose a valid time zone.") from exc

    event = booking.event_type
    windows = list(
        session.scalars(select(WeeklyWindow).where(WeeklyWindow.event_type_id == event.id)).all()
    )
    start_utc = start.astimezone(timezone.utc).replace(microsecond=0)
    guest_date = start_utc.astimezone(guest_zone).date()
    minutes = _booking_duration(booking)
    open_slots = available_slots(
        rules=_rules(windows),
        duration_minutes=minutes,
        guest_date=guest_date,
        host_zone=user.timezone,
        guest_zone=guest_zone,
        busy=_busy(session, event.id, booking.id),
        now=now,
    )
    allowed = {slot.replace(microsecond=0) for slot in open_slots}
    if start_utc not in allowed:
        raise SlotUnavailable()

    booking.start_utc = start_utc
    booking.end_utc = start_utc + timedelta(minutes=minutes)
    if guest_timezone:
        booking.guest_timezone = str(guest_zone)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise SlotUnavailable() from exc
    return booking


def google_calendar_url(*, title: str, start: datetime, end: datetime, details: str) -> str:
    """Open Google Calendar through AddSession so this role can pick its own account.

    ServiceLogin reuses whichever Google account is already signed in, so a
    host login and a client login would land on the same calendar. AddSession
    asks which Google account to use. Encoding the whole event URL as the
    continue target keeps the title and time after that choice.
    """

    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    dates = f"{start_utc.strftime('%Y%m%dT%H%M%SZ')}/{end_utc.strftime('%Y%m%dT%H%M%SZ')}"
    calendar_query = urlencode(
        {"action": "TEMPLATE", "text": title, "dates": dates, "details": details},
        quote_via=quote,
    )
    calendar_url = f"https://calendar.google.com/calendar/render?{calendar_query}"
    login_query = urlencode({"service": "cl", "continue": calendar_url}, quote_via=quote)
    return f"https://accounts.google.com/AddSession?{login_query}"


def host_calendar_url(session: Session, slug: str, booking_id: int) -> str | None:
    booking = session.get(Booking, booking_id)
    if booking is None or booking.cancelled:
        return None
    event = booking.event_type
    user = event.owner
    if user.slug != slug:
        return None
    return google_calendar_url(
        title=f"{event.title} with {booking.guest_name}",
        start=booking.start_utc,
        end=booking.end_utc,
        details=f"Meeting with {booking.guest_name} ({booking.guest_email}).",
    )


def _cancelled_by_label(value: str | None) -> str:
    if value == "guest":
        return "client"
    return value or ""


def _booking_duration(booking: Booking) -> int:
    if booking.duration_minutes in DURATION_CHOICES:
        return booking.duration_minutes
    return booking.event_type.duration_minutes or DEFAULT_DURATION


def _location_label(value: str | None) -> str:
    if not value:
        return ""
    return _LOCATION_LABELS.get(value, value)


def _calendar_details(base: str, booking: Booking) -> str:
    parts = [base]
    label = _location_label(booking.location)
    if label:
        parts.append(label)
    if booking.meeting_link:
        parts.append(booking.meeting_link)
    return " ".join(parts)


def _hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _parse_hhmm(value: str, label: str) -> int:
    parts = value.split(":")
    if len(parts) != 2:
        raise FormError(f"Enter a start and end for {label}.")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise FormError(f"Enter a start and end for {label}.") from exc
    if hour not in range(24) or minute not in range(60):
        raise FormError(f"Enter a start and end for {label}.")
    return hour * 60 + minute


def _clean_label(value: str, message: str, limit: int) -> str:
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > limit:
        raise FormError(message)
    return cleaned


def _rules(windows: list[WeeklyWindow]) -> list[AvailabilityRule]:
    return [
        AvailabilityRule(
            weekday=window.weekday,
            start=_clock(window.start_minute),
            end=_clock(window.end_minute),
        )
        for window in windows
    ]


def _busy(session: Session, event_id: int, ignore_booking_id: int | None = None) -> list[BusyInterval]:
    filters = [Booking.event_type_id == event_id, Booking.cancelled.is_(False)]
    if ignore_booking_id is not None:
        filters.append(Booking.id != ignore_booking_id)
    bookings = session.scalars(select(Booking).where(*filters)).all()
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
