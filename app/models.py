from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UtcDateTime


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    timezone: Mapped[str] = mapped_column(String(64))
    email: Mapped[str] = mapped_column(String(200), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))

    event_types: Mapped[list[EventType]] = relationship(back_populates="owner")
    blocks: Mapped[list["BlockedWindow"]] = relationship(back_populates="owner")
    date_blocks: Mapped[list["DateBlock"]] = relationship(back_populates="owner")


class EventType(Base):
    __tablename__ = "event_types"
    __table_args__ = (Index("uq_event_type_host_slug", "user_id", "slug", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(String(160))
    slug: Mapped[str] = mapped_column(String(80), default="")
    duration_minutes: Mapped[int]
    removed: Mapped[bool] = mapped_column(default=False)

    owner: Mapped[User] = relationship(back_populates="event_types")
    windows: Mapped[list[WeeklyWindow]] = relationship(back_populates="event_type")
    bookings: Mapped[list[Booking]] = relationship(back_populates="event_type")


class WeeklyWindow(Base):
    """Host-local weekly hours. Minutes are counted from local midnight."""

    __tablename__ = "availability_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_type_id: Mapped[int] = mapped_column(ForeignKey("event_types.id"))
    weekday: Mapped[int]
    start_minute: Mapped[int]
    end_minute: Mapped[int]

    event_type: Mapped[EventType] = relationship(back_populates="windows")


class BlockedWindow(Base):
    """A weekly host-local block, such as lunch, that no event can use."""

    __tablename__ = "blocked_windows"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    weekday: Mapped[int]
    start_minute: Mapped[int]
    end_minute: Mapped[int]
    label: Mapped[str] = mapped_column(String(80), default="Lunch")

    owner: Mapped[User] = relationship(back_populates="blocks")


class DateBlock(Base):
    """A host-local block on one calendar day."""

    __tablename__ = "date_blocks"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    day: Mapped[date] = mapped_column(Date)
    start_minute: Mapped[int]
    end_minute: Mapped[int]

    owner: Mapped[User] = relationship(back_populates="date_blocks")


class Guest(Base):
    __tablename__ = "guests"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(200))

    contacts: Mapped[list["Contact"]] = relationship(back_populates="guest")


class Contact(Base):
    """A host the client can reach, saved by hand or from a held meeting."""

    __tablename__ = "contacts"
    __table_args__ = (Index("uq_contact_guest_email", "guest_id", "email", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    guest_id: Mapped[int] = mapped_column(ForeignKey("guests.id"))
    host_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str] = mapped_column(String(40), default="")
    job: Mapped[str] = mapped_column(String(120), default="")
    company: Mapped[str] = mapped_column(String(120), default="")
    linkedin: Mapped[str] = mapped_column(String(300), default="")
    timezone: Mapped[str] = mapped_column(String(64), default="")
    booking_link: Mapped[str] = mapped_column(String(500), default="")

    guest: Mapped[Guest] = relationship(back_populates="contacts")


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        Index(
            "uq_booking_active_slot",
            "event_type_id",
            "start_utc",
            unique=True,
            sqlite_where=text("cancelled = 0"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_type_id: Mapped[int] = mapped_column(ForeignKey("event_types.id"))
    guest_id: Mapped[int | None] = mapped_column(ForeignKey("guests.id"), nullable=True)
    guest_name: Mapped[str] = mapped_column(String(120))
    guest_email: Mapped[str] = mapped_column(String(200))
    guest_timezone: Mapped[str] = mapped_column(String(64))
    start_utc: Mapped[datetime] = mapped_column(UtcDateTime)
    end_utc: Mapped[datetime] = mapped_column(UtcDateTime)
    cancelled: Mapped[bool] = mapped_column(default=False)
    cancel_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    cancelled_by: Mapped[str | None] = mapped_column(String(20), nullable=True)
    duration_minutes: Mapped[int | None] = mapped_column(nullable=True)
    location: Mapped[str | None] = mapped_column(String(20), nullable=True)
    meeting_link: Mapped[str | None] = mapped_column(String(500), nullable=True)

    event_type: Mapped[EventType] = relationship(back_populates="bookings")
    messages: Mapped[list["ChatMessage"]] = relationship(back_populates="booking")


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), index=True)
    sender_role: Mapped[str] = mapped_column(String(20))
    body: Mapped[str] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)

    booking: Mapped[Booking] = relationship(back_populates="messages")
