"""One host so the booking link works on a fresh database."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import EventType, User, WeeklyWindow

SEED_SLUG = "alex"
WEEKDAYS = range(0, 5)  # Monday through Friday
START_MINUTE = 9 * 60
END_MINUTE = 17 * 60


def seed(session: Session) -> None:
    existing = session.scalar(select(User).where(User.slug == SEED_SLUG))
    if existing is not None:
        return

    host = User(name="Alex Rivera", slug=SEED_SLUG, timezone="America/New_York")
    event = EventType(owner=host, title="30-minute meeting", duration_minutes=30)
    event.windows = [
        WeeklyWindow(weekday=weekday, start_minute=START_MINUTE, end_minute=END_MINUTE)
        for weekday in WEEKDAYS
    ]
    session.add(host)
    session.commit()
