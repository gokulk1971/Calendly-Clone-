from __future__ import annotations

from datetime import datetime

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UtcDateTime


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    timezone: Mapped[str] = mapped_column(String(64))

    event_types: Mapped[list[EventType]] = relationship(back_populates="owner")


class EventType(Base):
    __tablename__ = "event_types"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(String(160))
    duration_minutes: Mapped[int]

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


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (UniqueConstraint("event_type_id", "start_utc", name="uq_booking_slot"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_type_id: Mapped[int] = mapped_column(ForeignKey("event_types.id"))
    guest_name: Mapped[str] = mapped_column(String(120))
    guest_email: Mapped[str] = mapped_column(String(200))
    guest_timezone: Mapped[str] = mapped_column(String(64))
    start_utc: Mapped[datetime] = mapped_column(UtcDateTime)
    end_utc: Mapped[datetime] = mapped_column(UtcDateTime)

    event_type: Mapped[EventType] = relationship(back_populates="bookings")
