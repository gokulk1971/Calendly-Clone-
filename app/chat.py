"""Meeting chat that opens 15 minutes before the start and closes at the end."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.models import Booking, ChatMessage, Guest
from app.schedule import FormError, format_when

CHAT_LEAD = timedelta(minutes=15)
MAX_MESSAGE = 1000


@dataclass(frozen=True)
class ChatLine:
    id: int
    sender_role: str
    sender_name: str
    body: str
    when: str
    mine: bool


@dataclass(frozen=True)
class ChatRoom:
    booking_id: int
    title: str
    when: str
    other_name: str
    status: str
    status_message: str
    can_send: bool
    messages: tuple[ChatLine, ...]
    back_url: str
    send_url: str
    poll_url: str
    zone: str


def chat_status(booking: Booking, now: datetime | None = None) -> str:
    if booking.cancelled:
        return "cancelled"
    moment = _moment(now)
    opens = booking.start_utc - CHAT_LEAD
    if moment < opens:
        return "early"
    if moment > booking.end_utc:
        return "closed"
    return "open"


def chat_status_message(booking: Booking, zone_name: str, now: datetime | None = None) -> str:
    status = chat_status(booking, now)
    if status == "cancelled":
        return "Chat is closed because this meeting was cancelled."
    if status == "early":
        opens = booking.start_utc - CHAT_LEAD
        return f"Chat opens 15 minutes before the meeting, at {format_when(opens, zone_name)}."
    if status == "closed":
        return "Chat closed when the meeting ended."
    return "Chat is open until the meeting ends. Use it for a late change of time, platform, or anything else you need to say."


def load_booking_for_chat(
    session: Session,
    booking_id: int,
    *,
    host_slug: str | None = None,
    guest: Guest | None = None,
) -> Booking | None:
    booking = session.get(Booking, booking_id)
    if booking is None:
        return None
    owner = booking.event_type.owner
    if host_slug is not None and owner.slug != host_slug:
        return None
    if guest is not None and not _guest_owns(booking, guest):
        return None
    if host_slug is None and guest is None:
        return None
    return booking


def chat_room(
    session: Session,
    booking: Booking,
    *,
    role: str,
    back_url: str,
    send_url: str,
    poll_url: str,
    now: datetime | None = None,
) -> ChatRoom:
    owner = booking.event_type.owner
    zone = owner.timezone if role == "host" else booking.guest_timezone
    other_name = booking.guest_name if role == "host" else owner.name
    title = (
        f"{booking.event_type.title} with {booking.guest_name}"
        if role == "host"
        else f"{booking.event_type.title} with {owner.name}"
    )
    when = format_when(booking.start_utc, zone)
    status = chat_status(booking, now)
    return ChatRoom(
        booking_id=booking.id,
        title=title,
        when=when,
        other_name=other_name,
        status=status,
        status_message=chat_status_message(booking, zone, now),
        can_send=status == "open",
        messages=tuple(list_messages(session, booking, role=role, zone_name=zone)),
        back_url=back_url,
        send_url=send_url,
        poll_url=poll_url,
        zone=zone,
    )


def list_messages(
    session: Session,
    booking: Booking,
    *,
    role: str,
    zone_name: str,
    after_id: int = 0,
) -> list[ChatLine]:
    rows = session.scalars(
        select(ChatMessage)
        .where(ChatMessage.booking_id == booking.id, ChatMessage.id > after_id)
        .order_by(ChatMessage.id)
    ).all()
    owner = booking.event_type.owner
    lines: list[ChatLine] = []
    for row in rows:
        sender_name = owner.name if row.sender_role == "host" else booking.guest_name
        lines.append(
            ChatLine(
                id=row.id,
                sender_role=row.sender_role,
                sender_name=sender_name,
                body=row.body,
                when=_clock(row.created_at, zone_name),
                mine=row.sender_role == role,
            )
        )
    return lines


def send_message(
    session: Session,
    booking: Booking,
    *,
    role: str,
    body: str,
    now: datetime | None = None,
) -> ChatMessage:
    if role not in {"host", "client"}:
        raise FormError("Sign in to send a message.")
    if chat_status(booking, now) != "open":
        raise FormError(chat_status_message(booking, booking.guest_timezone, now))
    cleaned = " ".join(body.split())
    if not cleaned:
        raise FormError("Enter a message.")
    if len(cleaned) > MAX_MESSAGE:
        raise FormError("Keep the message under 1000 characters.")
    message = ChatMessage(
        booking_id=booking.id,
        sender_role=role,
        body=cleaned,
        created_at=_moment(now),
    )
    session.add(message)
    session.commit()
    return message


def message_payload(line: ChatLine) -> dict:
    return {
        "id": line.id,
        "sender_role": line.sender_role,
        "sender_name": line.sender_name,
        "body": line.body,
        "when": line.when,
        "mine": line.mine,
    }


def _guest_owns(booking: Booking, guest: Guest) -> bool:
    if booking.guest_id == guest.id:
        return True
    return booking.guest_email.lower() == guest.email.lower()


def _moment(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("expected a timezone-aware datetime")
    return now.astimezone(timezone.utc)


def _clock(instant: datetime, zone_name: str) -> str:
    local = instant.astimezone(ZoneInfo(zone_name))
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{hour}:{local.minute:02d} {suffix}"
