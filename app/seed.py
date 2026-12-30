"""One host and one client so a fresh database can be signed into."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import hash_password
from app.models import EventType, Guest, User, WeeklyWindow

SEED_SLUG = "alex"
SEED_EVENT_SLUG = "30-minute-meeting"
HOST_EMAIL = "alex@example.com"
HOST_PASSWORD = "host-pass-123"
GUEST_EMAIL = "sam@example.com"
GUEST_PASSWORD = "guest-pass-123"
WEEKDAYS = range(0, 5)  # Monday through Friday
START_MINUTE = 9 * 60
END_MINUTE = 17 * 60


def seeded_host(session: Session) -> User | None:
    host = session.scalar(select(User).where(User.email == HOST_EMAIL))
    if host is None:
        host = session.scalar(select(User).where(User.slug == SEED_SLUG))
    return host


def seeded_slug(session: Session) -> str:
    host = seeded_host(session)
    return host.slug if host is not None else SEED_SLUG


def seed(session: Session) -> None:
    host = seeded_host(session)
    if host is None:
        host = User(
            name="Alex Rivera",
            slug=SEED_SLUG,
            timezone="America/New_York",
            email=HOST_EMAIL,
            password_hash=hash_password(HOST_PASSWORD),
        )
        event = EventType(
            owner=host,
            title="30-minute meeting",
            slug=SEED_EVENT_SLUG,
            duration_minutes=30,
        )
        event.windows = [
            WeeklyWindow(weekday=weekday, start_minute=START_MINUTE, end_minute=END_MINUTE)
            for weekday in WEEKDAYS
        ]
        session.add(host)
    elif not host.email or not host.password_hash:
        host.email = HOST_EMAIL
        host.password_hash = hash_password(HOST_PASSWORD)
    _sync_seed_slug(session, host)
    event = session.scalar(select(EventType).where(EventType.user_id == host.id))
    if event is not None and not event.slug:
        event.slug = SEED_EVENT_SLUG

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


def _sync_seed_slug(session: Session, host: User) -> None:
    """Keep a renamed seed host's public link on the host name."""

    if host.slug != SEED_SLUG or host.name == "Alex Rivera":
        return
    base = _slugify(host.name)
    candidate = base
    suffix = 2
    while True:
        taken = session.scalar(select(User).where(User.slug == candidate, User.id != host.id))
        if taken is None:
            host.slug = candidate
            return
        candidate = f"{base}-{suffix}"
        suffix += 1


def _slugify(value: str) -> str:
    cleaned = "".join(char.lower() if char.isalnum() else "-" for char in value)
    slug = "-".join(part for part in cleaned.split("-") if part)
    return slug[:80] or "host"
