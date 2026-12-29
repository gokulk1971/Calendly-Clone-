"""One host and one client so a fresh database can be signed into."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import hash_password
from app.models import EventType, Guest, User, WeeklyWindow

SEED_SLUG = "alex"
HOST_EMAIL = "alex@example.com"
HOST_PASSWORD = "host-pass-123"
GUEST_EMAIL = "sam@example.com"
GUEST_PASSWORD = "guest-pass-123"
WEEKDAYS = range(0, 5)  # Monday through Friday
START_MINUTE = 9 * 60
END_MINUTE = 17 * 60


def seed(session: Session) -> None:
    host = session.scalar(select(User).where(User.slug == SEED_SLUG))
    if host is None:
        host = User(
            name="Alex Rivera",
            slug=SEED_SLUG,
            timezone="America/New_York",
            email=HOST_EMAIL,
            password_hash=hash_password(HOST_PASSWORD),
        )
        event = EventType(owner=host, title="30-minute meeting", duration_minutes=30)
        event.windows = [
            WeeklyWindow(weekday=weekday, start_minute=START_MINUTE, end_minute=END_MINUTE)
            for weekday in WEEKDAYS
        ]
        session.add(host)
    elif not host.email or not host.password_hash:
        host.email = HOST_EMAIL
        host.password_hash = hash_password(HOST_PASSWORD)

    guest = session.scalar(select(Guest).where(Guest.email == GUEST_EMAIL))
    if guest is None:
        session.add(
            Guest(
                name="Sam Patel",
                email=GUEST_EMAIL,
                password_hash=hash_password(GUEST_PASSWORD),
            )
        )
    session.commit()
