"""Load a host's hours and book a slot the engine says is open."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Booking, Contact, DateBlock, EventType, Guest, User, WeeklyWindow
from app.slots import AvailabilityRule, BusyInterval, available_slots

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+\Z")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
CANCEL_CHOICES = (
    ("conflict", "Schedule conflict"),
    ("unneeded", "No longer needed"),
    ("reschedule", "Need to reschedule"),
)
_CANCEL_LABELS = dict(CANCEL_CHOICES)
DURATION_CHOICES = (15, 30, 45, 60)
LOCATION_CHOICES = (("zoom", "Zoom"), ("meet", "Google Meet"))
_LOCATION_LABELS = dict(LOCATION_CHOICES)
DEFAULT_DURATION = 30
DEFAULT_LOCATION = "zoom"
MIN_NOTICE = timedelta(minutes=15)
LUNCH_START = 13 * 60
LUNCH_END = 13 * 60 + 30
_RESERVED_EVENT_SLUGS = {"details", "booked"}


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
    event_slug: str
    host_name: str
    host_zone: str
    title: str
    duration_minutes: int
    hours: tuple[str, ...]
    lunch: str = ""


@dataclass(frozen=True)
class HostEvent:
    slug: str
    title: str
    duration_minutes: int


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
    event_title: str = ""
    event_slug: str = ""


@dataclass(frozen=True)
class DateBlockView:
    id: int
    label: str


@dataclass(frozen=True)
class ContactView:
    id: int
    name: str
    email: str
    phone: str
    job: str
    company: str
    linkedin: str
    timezone: str
    from_meeting: bool


@dataclass(frozen=True)
class HostPage:
    slug: str
    name: str
    timezone: str
    title: str
    event_slug: str
    duration_minutes: int
    days: tuple[DayHours, ...]
    date_blocks: tuple[DateBlockView, ...]
    events: tuple[HostEvent, ...]
    upcoming: tuple[HostBooking, ...]
    past: tuple[HostBooking, ...]
    cancelled: tuple[HostBooking, ...]
    lunch: str = "1:00 PM – 1:30 PM"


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
    event_slug: str = ""


def host_events(session: Session, slug: str) -> tuple[User, tuple[HostEvent, ...]] | None:
    user = session.scalar(select(User).where(User.slug == slug))
    if user is None:
        return None
    events = _active_events(session, user.id)
    return user, tuple(
        HostEvent(slug=event.slug, title=event.title, duration_minutes=event.duration_minutes)
        for event in events
    )


def event_page(session: Session, slug: str, event_slug: str | None = None) -> EventPage | None:
    loaded = _load(session, slug, event_slug)
    if loaded is None:
        return None
    user, event, windows = loaded
    hours = tuple(
        f"{_WEEKDAYS[window.weekday]} · {_format_minute(window.start_minute)} – {_format_minute(window.end_minute)}"
        for window in sorted(windows, key=lambda item: (item.weekday, item.start_minute))
    )
    return EventPage(
        slug=user.slug,
        event_slug=event.slug,
        host_name=user.name,
        host_zone=user.timezone,
        title=event.title,
        duration_minutes=event.duration_minutes,
        hours=hours,
        lunch=f"{_format_minute(LUNCH_START)} – {_format_minute(LUNCH_END)}",
    )


def open_choices(
    session: Session,
    slug: str,
    guest_date: date,
    guest_zone: str,
    now: datetime | None = None,
    ignore_booking_id: int | None = None,
    duration_minutes: int | None = None,
    event_slug: str | None = None,
    include_removed: bool = False,
) -> list[SlotChoice] | None:
    loaded = _load(session, slug, event_slug, include_removed=include_removed)
    if loaded is None:
        return None
    user, event, windows = loaded
    minutes = duration_minutes if duration_minutes is not None else event.duration_minutes
    slots = available_slots(
        rules=_rules(windows),
        duration_minutes=minutes,
        guest_date=guest_date,
        host_zone=user.timezone,
        guest_zone=guest_zone,
        busy=_busy(session, user, guest_date, ignore_booking_id),
        now=now,
        min_notice_minutes=int(MIN_NOTICE.total_seconds() // 60),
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
    location: str = DEFAULT_LOCATION,
    now: datetime | None = None,
    event_slug: str | None = None,
) -> Booking:
    loaded = _load(session, slug, event_slug)
    if loaded is None:
        raise UnknownHost(slug)

    name = guest.name
    email = guest.email
    try:
        guest_zone = ZoneInfo(guest_timezone)
    except ZoneInfoNotFoundError as exc:
        raise FormError("Choose a valid time zone.") from exc

    place = parse_location(location)
    user, event, windows = loaded
    _lock_host_calendar(session, user.id)
    loaded = _load(session, slug, event_slug)
    if loaded is None:
        raise UnknownHost(slug)
    user, event, windows = loaded
    minutes = parse_duration(event.duration_minutes)
    start_utc = start.astimezone(timezone.utc).replace(microsecond=0)
    guest_date = start_utc.astimezone(guest_zone).date()
    open_slots = available_slots(
        rules=_rules(windows),
        duration_minutes=minutes,
        guest_date=guest_date,
        host_zone=user.timezone,
        guest_zone=guest_zone,
        busy=_busy(session, user, guest_date, None),
        now=now,
        min_notice_minutes=int(MIN_NOTICE.total_seconds() // 60),
    )
    allowed = {slot.replace(microsecond=0) for slot in open_slots}
    if start_utc not in allowed:
        raise SlotUnavailable()
    if _booking_overlaps(session, user, start_utc, start_utc + timedelta(minutes=minutes)):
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
        event_slug=event.slug,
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
        raise FormError("Choose a 15, 30, 45, or 60 minute meeting.") from exc
    if minutes not in DURATION_CHOICES:
        raise FormError("Choose a 15, 30, 45, or 60 minute meeting.")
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
    return _guest_saved(session, guest, cancelled=False, past=False, now=now)


def guest_past_bookings(session: Session, guest: Guest, now: datetime | None = None) -> list[SavedBooking]:
    return _guest_saved(session, guest, cancelled=False, past=True, now=now)


def guest_cancelled_bookings(session: Session, guest: Guest, now: datetime | None = None) -> list[SavedBooking]:
    return _guest_saved(session, guest, cancelled=True, past=False, now=now)


def guest_contacts(session: Session, guest: Guest, now: datetime | None = None) -> list[ContactView]:
    _remember_held_hosts(session, guest, now=now)
    held_host_ids = _held_host_ids(session, guest, now=now)
    rows = session.scalars(
        select(Contact).where(Contact.guest_id == guest.id).order_by(Contact.name, Contact.email)
    ).all()
    return [
        ContactView(
            id=row.id,
            name=row.name,
            email=row.email,
            phone=row.phone,
            job=row.job,
            company=row.company,
            linkedin=row.linkedin,
            timezone=row.timezone,
            from_meeting=row.host_id in held_host_ids,
        )
        for row in rows
    ]


def add_contact(
    session: Session,
    guest: Guest,
    *,
    name: str,
    email: str,
    phone: str,
    job: str,
    company: str,
    linkedin: str,
    timezone_name: str,
) -> Contact:
    cleaned_name = _clean_label(name, "Enter the host name.", 120)
    cleaned_email = _clean_email(email).lower()
    cleaned_phone = _clean_phone(phone)
    cleaned_job = _clean_label(job, "Enter the job title.", 120)
    cleaned_company = _clean_label(company, "Enter the company.", 120)
    cleaned_linkedin = _clean_linkedin(linkedin)
    cleaned_zone = _clean_timezone(timezone_name)
    host = session.scalar(select(User).where(User.email == cleaned_email))
    existing = session.scalar(
        select(Contact).where(Contact.guest_id == guest.id, Contact.email == cleaned_email)
    )
    if existing is None:
        existing = Contact(guest_id=guest.id, email=cleaned_email, booking_link="")
        session.add(existing)
    existing.name = cleaned_name
    existing.phone = cleaned_phone
    existing.job = cleaned_job
    existing.company = cleaned_company
    existing.linkedin = cleaned_linkedin
    existing.timezone = cleaned_zone
    existing.host_id = host.id if host is not None else existing.host_id
    if host is not None and not existing.booking_link:
        existing.booking_link = f"/book/{host.slug}"
    session.commit()
    return existing


def _guest_saved(
    session: Session,
    guest: Guest,
    *,
    cancelled: bool,
    past: bool,
    now: datetime | None = None,
) -> list[SavedBooking]:
    moment = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    filters = [
        Booking.cancelled.is_(cancelled),
        (Booking.guest_id == guest.id) | (Booking.guest_email == guest.email),
    ]
    if cancelled:
        filters.append(Booking.start_utc >= moment)
        filters.append(Booking.cancel_reason.is_not(None))
        filters.append(Booking.cancel_reason != "")
    elif past:
        filters.append(Booking.end_utc <= moment)
    else:
        filters.append(Booking.end_utc > moment)
    order = Booking.start_utc.desc() if past else Booking.start_utc
    bookings = session.scalars(select(Booking).where(*filters).order_by(order)).all()
    saved: list[SavedBooking] = []
    for booking in bookings:
        item = saved_booking(session, booking.event_type.owner.slug, booking.id, now=now)
        if item is not None:
            saved.append(item)
    return saved


def _held_host_ids(session: Session, guest: Guest, now: datetime | None = None) -> set[int]:
    moment = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    bookings = session.scalars(
        select(Booking).where(
            Booking.cancelled.is_(False),
            Booking.end_utc <= moment,
            (Booking.guest_id == guest.id) | (Booking.guest_email == guest.email),
        )
    ).all()
    return {booking.event_type.user_id for booking in bookings}


def _remember_held_hosts(session: Session, guest: Guest, now: datetime | None = None) -> None:
    moment = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    bookings = session.scalars(
        select(Booking).where(
            Booking.cancelled.is_(False),
            Booking.end_utc <= moment,
            (Booking.guest_id == guest.id) | (Booking.guest_email == guest.email),
        )
    ).all()
    changed = False
    for booking in bookings:
        host = booking.event_type.owner
        email = host.email.lower()
        existing = session.scalar(
            select(Contact).where(Contact.guest_id == guest.id, Contact.email == email)
        )
        link = f"/book/{host.slug}"
        if existing is None:
            session.add(
                Contact(
                    guest_id=guest.id,
                    host_id=host.id,
                    name=host.name,
                    email=email,
                    timezone=host.timezone,
                    booking_link=link,
                )
            )
            changed = True
            continue
        if (
            existing.host_id != host.id
            or existing.name != host.name
            or existing.booking_link != link
            or (not existing.timezone and host.timezone)
        ):
            existing.host_id = host.id
            existing.name = host.name
            existing.booking_link = link
            if not existing.timezone:
                existing.timezone = host.timezone
            changed = True
    if changed:
        session.commit()


def _clean_phone(value: str) -> str:
    cleaned = " ".join(value.split())
    digits = "".join(char for char in cleaned if char.isdigit())
    if len(digits) < 7 or len(cleaned) > 40:
        raise FormError("Enter a phone number.")
    if any(char not in "0123456789+-() " for char in cleaned):
        raise FormError("Enter a phone number.")
    return cleaned


def _clean_linkedin(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) > 300:
        raise FormError("Keep the LinkedIn link under 300 characters.")
    if "linkedin.com/" not in cleaned.lower() and not cleaned.startswith("https://") and not cleaned.startswith("http://"):
        raise FormError("Enter a LinkedIn link.")
    if not cleaned.startswith("https://") and not cleaned.startswith("http://"):
        cleaned = "https://" + cleaned.lstrip("/")
    return cleaned


def _clean_timezone(value: str) -> str:
    cleaned = value.strip()
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise FormError("Choose a valid time zone.") from exc
    return cleaned


def _guest_owns(booking: Booking, guest: Guest) -> bool:
    if booking.guest_id == guest.id:
        return True
    return booking.guest_email.lower() == guest.email.lower()


def host_page(
    session: Session,
    slug: str,
    now: datetime | None = None,
    event_slug: str | None = None,
) -> HostPage | None:
    user = session.scalar(select(User).where(User.slug == slug))
    if user is None:
        return None
    events = _active_events(session, user.id)
    loaded = _load(session, slug, event_slug) if events else None
    if loaded is None and events:
        loaded = _load(session, slug)
    event = loaded[1] if loaded is not None else None
    shared = _load(session, slug) if events else None
    windows = shared[2] if shared is not None else []
    return _host_page(
        user,
        event,
        windows,
        _date_blocks(session, user.id),
        tuple(HostEvent(item.slug, item.title, item.duration_minutes) for item in events),
        _upcoming(session, user, user.timezone, now),
        _past(session, user, user.timezone, now),
        _cancelled(session, user, user.timezone, now),
    )


def save_host(
    session: Session,
    slug: str,
    *,
    name: str,
    timezone_name: str,
    title: str,
    duration_minutes: str | int,
    days: list[DayHours] | tuple[DayHours, ...],
    event_slug: str | None = None,
) -> HostPage:
    """Replace the host profile and weekly hours for every event. One window per open day."""

    loaded = _load(session, slug, event_slug)
    if loaded is None:
        raise UnknownHost(slug)

    cleaned_name = _clean_label(name, "Enter the host name.", 120)
    cleaned_title = _clean_label(title, "Enter a meeting title.", 160)
    minutes = parse_duration(duration_minutes)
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

    user, event, _windows = loaded
    user.name = cleaned_name
    user.timezone = timezone_name
    event.title = cleaned_title
    event.duration_minutes = minutes
    if not event.slug:
        event.slug = _unique_event_slug(session, user.id, cleaned_title, event.id)
    for item in _active_events(session, user.id):
        for window in list(item.windows):
            session.delete(window)
        session.flush()
        item.windows = [
            WeeklyWindow(weekday=weekday, start_minute=start_minute, end_minute=end_minute)
            for weekday, start_minute, end_minute in parsed
        ]
    session.commit()
    saved = host_page(session, slug, event_slug=event.slug)
    if saved is None:
        raise UnknownHost(slug)
    return saved


def create_host(
    session: Session,
    *,
    name: str,
    email: str,
    password: str,
    timezone_name: str,
) -> User:
    cleaned_name = _clean_label(name, "Enter the host name.", 120)
    cleaned_email = _clean_email(email)
    if len(password) < 8:
        raise FormError("Use a password of at least 8 characters.")
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise FormError("Choose a valid time zone.") from exc
    if session.scalar(select(User).where(User.email == cleaned_email)) is not None:
        raise FormError("That email already has a host account.")
    host = User(
        name=cleaned_name,
        slug=_unique_host_slug(session, cleaned_name),
        timezone=timezone_name,
        email=cleaned_email,
        password_hash=_password_hash(password),
    )
    event = EventType(
        owner=host,
        title="30-minute meeting",
        slug="30-minute-meeting",
        duration_minutes=30,
    )
    event.windows = [
        WeeklyWindow(weekday=weekday, start_minute=9 * 60, end_minute=17 * 60)
        for weekday in range(5)
    ]
    session.add(host)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise FormError("That email already has a host account.") from exc
    return host


def create_event(
    session: Session,
    slug: str,
    *,
    title: str,
    duration_minutes: str | int,
) -> EventType:
    user = session.scalar(select(User).where(User.slug == slug))
    if user is None:
        raise UnknownHost(slug)
    loaded = _load(session, slug)
    windows = loaded[2] if loaded is not None else []
    cleaned_title = _clean_label(title, "Enter an event type.", 160)
    minutes = parse_duration(duration_minutes)
    event = EventType(
        user_id=user.id,
        title=cleaned_title,
        slug=_unique_event_slug(session, user.id, cleaned_title),
        duration_minutes=minutes,
    )
    if windows:
        event.windows = [
            WeeklyWindow(
                weekday=window.weekday,
                start_minute=window.start_minute,
                end_minute=window.end_minute,
            )
            for window in windows
        ]
    else:
        event.windows = [
            WeeklyWindow(weekday=weekday, start_minute=9 * 60, end_minute=17 * 60)
            for weekday in range(5)
        ]
    session.add(event)
    session.commit()
    return event


def remove_event(session: Session, slug: str, event_slug: str) -> HostPage:
    """Hide an event from new bookings. Existing meetings stay booked."""

    user = session.scalar(select(User).where(User.slug == slug))
    if user is None:
        raise UnknownHost(slug)
    event = session.scalar(
        select(EventType).where(
            EventType.user_id == user.id,
            EventType.slug == event_slug,
            EventType.removed.is_(False),
        )
    )
    if event is None:
        raise FormError("That event is already gone.")
    event.removed = True
    session.commit()
    page = host_page(session, slug)
    if page is None:
        raise UnknownHost(slug)
    return page


def add_date_block(
    session: Session,
    slug: str,
    *,
    day_value: str,
    start: str,
    end: str,
) -> HostPage:
    user = session.scalar(select(User).where(User.slug == slug))
    if user is None:
        raise UnknownHost(slug)
    try:
        day = date.fromisoformat(day_value)
    except ValueError as exc:
        raise FormError("Choose a date to block.") from exc
    start_minute = _parse_hhmm(start, "Blocked time")
    end_minute = _parse_hhmm(end, "Blocked time")
    if end_minute <= start_minute:
        raise FormError("Blocked time must end after it starts.")
    zone = ZoneInfo(user.timezone)
    block_start = datetime.combine(day, _clock(start_minute), tzinfo=zone)
    block_end = datetime.combine(day, _clock(end_minute), tzinfo=zone)
    if _booking_overlaps(session, user, block_start, block_end):
        raise FormError("That time already has a meeting booked.")
    session.add(
        DateBlock(
            user_id=user.id,
            day=day,
            start_minute=start_minute,
            end_minute=end_minute,
        )
    )
    session.commit()
    page = host_page(session, slug)
    if page is None:
        raise UnknownHost(slug)
    return page


def remove_date_block(session: Session, slug: str, block_id: int) -> HostPage:
    user = session.scalar(select(User).where(User.slug == slug))
    if user is None:
        raise UnknownHost(slug)
    block = session.get(DateBlock, block_id)
    if block is None or block.user_id != user.id:
        raise FormError("That blocked time is already gone.")
    session.delete(block)
    session.commit()
    page = host_page(session, slug)
    if page is None:
        raise UnknownHost(slug)
    return page


def format_when(instant: datetime, zone_name: str) -> str:
    local = instant.astimezone(ZoneInfo(zone_name))
    clock = _format_clock(local)
    return f"{local.strftime('%A, %B')} {local.day}, {local.year} at {clock}"


def _load(
    session: Session,
    slug: str,
    event_slug: str | None = None,
    include_removed: bool = False,
) -> tuple[User, EventType, list[WeeklyWindow]] | None:
    user = session.scalar(select(User).where(User.slug == slug))
    if user is None:
        return None
    query = select(EventType).where(EventType.user_id == user.id)
    if not include_removed:
        query = query.where(EventType.removed.is_(False))
    if event_slug:
        query = query.where(EventType.slug == event_slug)
    else:
        query = query.order_by(EventType.id)
    event = session.scalar(query)
    if event is None:
        return None
    windows = list(
        session.scalars(select(WeeklyWindow).where(WeeklyWindow.event_type_id == event.id)).all()
    )
    return user, event, windows


def _host_page(
    user: User,
    event: EventType | None,
    windows: list[WeeklyWindow],
    date_blocks: list[DateBlock],
    events: tuple[HostEvent, ...],
    upcoming: tuple[HostBooking, ...],
    past: tuple[HostBooking, ...],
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
        title=event.title if event is not None else "",
        event_slug=event.slug if event is not None else "",
        duration_minutes=event.duration_minutes if event is not None else DEFAULT_DURATION,
        days=tuple(days),
        date_blocks=tuple(DateBlockView(block.id, _date_block_label(block)) for block in date_blocks),
        events=events,
        upcoming=upcoming,
        past=past,
        cancelled=cancelled,
    )


def _upcoming(
    session: Session,
    user: User,
    host_zone: str,
    now: datetime | None,
) -> tuple[HostBooking, ...]:
    moment = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    event_ids = [event.id for event in user.event_types]
    bookings = session.scalars(
        select(Booking)
        .where(
            Booking.event_type_id.in_(event_ids),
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
            event_title=booking.event_type.title,
            calendar_url=google_calendar_url(
                title=f"{booking.event_type.title} with {booking.guest_name}",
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
            event_slug=booking.event_type.slug,
        )
        for booking in bookings
    )


def _past(
    session: Session,
    user: User,
    host_zone: str,
    now: datetime | None,
) -> tuple[HostBooking, ...]:
    moment = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    event_ids = [event.id for event in user.event_types]
    bookings = session.scalars(
        select(Booking)
        .where(
            Booking.event_type_id.in_(event_ids),
            Booking.end_utc <= moment,
            Booking.cancelled.is_(False),
        )
        .order_by(Booking.start_utc.desc())
    ).all()
    return tuple(
        HostBooking(
            id=booking.id,
            guest_name=booking.guest_name,
            guest_email=booking.guest_email,
            when=format_when(booking.start_utc, host_zone),
            guest_timezone=booking.guest_timezone,
            calendar_url="",
            duration_minutes=_booking_duration(booking),
            location=booking.location or "",
            location_label=_location_label(booking.location),
            meeting_link=booking.meeting_link or "",
            event_title=booking.event_type.title,
            event_slug=booking.event_type.slug,
        )
        for booking in bookings
    )


def _cancelled(
    session: Session,
    user: User,
    host_zone: str,
    now: datetime | None,
) -> tuple[HostBooking, ...]:
    moment = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    event_ids = [event.id for event in user.event_types]
    bookings = session.scalars(
        select(Booking)
        .where(
            Booking.event_type_id.in_(event_ids),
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
            event_title=booking.event_type.title,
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

    _lock_host_calendar(session, user.id)
    booking = session.get(Booking, booking_id)
    if booking is None or booking.cancelled:
        raise FormError("That meeting cannot be rescheduled.")
    user = booking.event_type.owner
    if host_slug is not None and user.slug != host_slug:
        raise FormError("That meeting is not on this host's calendar.")
    if guest is not None and not _guest_owns(booking, guest):
        raise FormError("That meeting belongs to another client.")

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
        busy=_busy(session, user, guest_date, booking.id),
        now=now,
        min_notice_minutes=int(MIN_NOTICE.total_seconds() // 60),
    )
    allowed = {slot.replace(microsecond=0) for slot in open_slots}
    if start_utc not in allowed:
        raise SlotUnavailable()
    if _booking_overlaps(
        session,
        user,
        start_utc,
        start_utc + timedelta(minutes=minutes),
        ignore_booking_id=booking.id,
    ):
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


def _busy(
    session: Session,
    user: User,
    guest_date: date,
    ignore_booking_id: int | None = None,
) -> list[BusyInterval]:
    event_ids = [event.id for event in user.event_types] or [
        event.id
        for event in session.scalars(select(EventType).where(EventType.user_id == user.id)).all()
    ]
    filters = [Booking.event_type_id.in_(event_ids), Booking.cancelled.is_(False)]
    if ignore_booking_id is not None:
        filters.append(Booking.id != ignore_booking_id)
    bookings = session.scalars(select(Booking).where(*filters)).all()
    busy = [
        BusyInterval(start=booking.start_utc, end=booking.end_utc)
        for booking in bookings
    ]
    busy.extend(_block_busy(session, user, guest_date))
    return busy


def _block_busy(session: Session, user: User, guest_date: date) -> list[BusyInterval]:
    zone = ZoneInfo(user.timezone)
    busy: list[BusyInterval] = []
    day = guest_date - timedelta(days=3)
    last = guest_date + timedelta(days=3)
    blocks = {block.day: [] for block in _date_blocks(session, user.id)}
    for block in _date_blocks(session, user.id):
        blocks.setdefault(block.day, []).append(block)
    while day <= last:
        busy.append(
            BusyInterval(
                start=datetime.combine(day, _clock(LUNCH_START), tzinfo=zone),
                end=datetime.combine(day, _clock(LUNCH_END), tzinfo=zone),
            )
        )
        for block in blocks.get(day, []):
            start = datetime.combine(day, _clock(block.start_minute), tzinfo=zone)
            end = datetime.combine(day, _clock(block.end_minute), tzinfo=zone)
            if end > start:
                busy.append(BusyInterval(start=start, end=end))
        day += timedelta(days=1)
    return busy


def _date_blocks(session: Session, user_id: int) -> list[DateBlock]:
    return list(
        session.scalars(
            select(DateBlock).where(DateBlock.user_id == user_id).order_by(DateBlock.day, DateBlock.start_minute)
        ).all()
    )


def _date_block_label(block: DateBlock) -> str:
    return (
        f"{block.day.strftime('%A, %B')} {block.day.day}, {block.day.year} · "
        f"{_format_minute(block.start_minute)} – {_format_minute(block.end_minute)}"
    )


def _active_events(session: Session, user_id: int) -> list[EventType]:
    return list(
        session.scalars(
            select(EventType)
            .where(EventType.user_id == user_id, EventType.removed.is_(False))
            .order_by(EventType.id)
        ).all()
    )


def _lock_host_calendar(session: Session, user_id: int) -> None:
    """Take SQLite's write lock, then drop cached rows so the next read sees other bookings."""

    if session.in_transaction():
        session.commit()
    session.expire_all()
    session.execute(update(User).where(User.id == user_id).values(slug=User.slug))


def _booking_overlaps(
    session: Session,
    user: User,
    start: datetime,
    end: datetime,
    ignore_booking_id: int | None = None,
) -> bool:
    event_ids = [event.id for event in user.event_types]
    if not event_ids:
        return False
    filters = [Booking.event_type_id.in_(event_ids), Booking.cancelled.is_(False)]
    if ignore_booking_id is not None:
        filters.append(Booking.id != ignore_booking_id)
    bookings = session.scalars(select(Booking).where(*filters)).all()
    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    return any(booking.start_utc < end_utc and booking.end_utc > start_utc for booking in bookings)


def _unique_host_slug(session: Session, name: str) -> str:
    base = _slugify(name)
    candidate = base
    suffix = 2
    while session.scalar(select(User).where(User.slug == candidate)) is not None:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _unique_event_slug(
    session: Session,
    user_id: int,
    title: str,
    ignore_id: int | None = None,
) -> str:
    base = _slugify(title)
    if base in _RESERVED_EVENT_SLUGS:
        base = f"{base}-event"
    candidate = base
    suffix = 2
    while True:
        query = select(EventType).where(EventType.user_id == user_id, EventType.slug == candidate)
        found = session.scalar(query)
        if found is None or found.id == ignore_id:
            return candidate
        candidate = f"{base}-{suffix}"
        suffix += 1


def _slugify(value: str) -> str:
    cleaned = "".join(char.lower() if char.isalnum() else "-" for char in value)
    slug = "-".join(part for part in cleaned.split("-") if part)
    return slug[:80] or "meeting"


def _password_hash(password: str) -> str:
    from app.auth import hash_password

    return hash_password(password)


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
