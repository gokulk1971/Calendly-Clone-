"""SQLite engine and sessions.

Times are stored as UTC. SQLite does not keep a timezone on datetime
columns, so UtcDateTime writes aware values as naive UTC and attaches UTC
again on the way out.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import DateTime, Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import TypeDecorator

from app.env import load_env

DEFAULT_URL = "sqlite:///scheduling.db"

_url: str | None = None
_engine: Engine | None = None
_factory: sessionmaker[Session] | None = None


class Base(DeclarativeBase):
    pass


class UtcDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("expected a timezone-aware datetime")
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc)
        return value.replace(tzinfo=timezone.utc)


@event.listens_for(Engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, connection_record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


def database_url() -> str:
    load_env()
    return os.environ.get("DATABASE_URL", DEFAULT_URL)


def get_engine() -> Engine:
    global _url, _engine, _factory
    url = database_url()
    if _engine is not None and _url == url:
        return _engine
    if _engine is not None:
        _engine.dispose()
    _url = url
    _engine = create_engine(url, connect_args={"check_same_thread": False})
    _factory = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    return _engine


def session_factory() -> sessionmaker[Session]:
    get_engine()
    assert _factory is not None
    return _factory


def init_db() -> None:
    from app import models  # noqa: F401
    from app.seed import seed

    engine = get_engine()
    Base.metadata.create_all(engine)
    _upgrade_existing_database(engine)
    with session_factory()() as session:
        seed(session)


def _upgrade_existing_database(engine: Engine) -> None:
    """Add login and cancellation columns to a database created before they existed."""

    with engine.begin() as connection:
        user_columns = _columns(connection, "users")
        if "email" not in user_columns:
            connection.exec_driver_sql("ALTER TABLE users ADD COLUMN email VARCHAR(200)")
        if "password_hash" not in user_columns:
            connection.exec_driver_sql("ALTER TABLE users ADD COLUMN password_hash VARCHAR(200)")

        booking_columns = _columns(connection, "bookings")
        if "cancelled" not in booking_columns or "guest_id" not in booking_columns:
            _rebuild_bookings(connection)
            booking_columns = _columns(connection, "bookings")
        else:
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_booking_active_slot "
                "ON bookings (event_type_id, start_utc) WHERE cancelled = 0"
            )
        if "cancel_reason" not in booking_columns:
            connection.exec_driver_sql("ALTER TABLE bookings ADD COLUMN cancel_reason VARCHAR(300)")
        if "cancelled_by" not in booking_columns:
            connection.exec_driver_sql("ALTER TABLE bookings ADD COLUMN cancelled_by VARCHAR(20)")
        if "duration_minutes" not in booking_columns:
            connection.exec_driver_sql("ALTER TABLE bookings ADD COLUMN duration_minutes INTEGER")
        if "location" not in booking_columns:
            connection.exec_driver_sql("ALTER TABLE bookings ADD COLUMN location VARCHAR(20)")
        if "meeting_link" not in booking_columns:
            connection.exec_driver_sql("ALTER TABLE bookings ADD COLUMN meeting_link VARCHAR(500)")

        event_columns = _columns(connection, "event_types")
        if "slug" not in event_columns:
            connection.exec_driver_sql("ALTER TABLE event_types ADD COLUMN slug VARCHAR(80) DEFAULT ''")
        rows = connection.exec_driver_sql("SELECT id, user_id, title, slug FROM event_types").fetchall()
        used: dict[int, set[str]] = {}
        for event_id, user_id, title, slug in rows:
            taken = used.setdefault(user_id, set())
            cleaned = (slug or "").strip() or _slugify(title or "meeting")
            candidate = cleaned
            suffix = 2
            while candidate in taken:
                candidate = f"{cleaned}-{suffix}"
                suffix += 1
            taken.add(candidate)
            if candidate != slug:
                connection.exec_driver_sql(
                    "UPDATE event_types SET slug = ? WHERE id = ?",
                    (candidate, event_id),
                )
        connection.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_event_type_host_slug ON event_types (user_id, slug)"
        )
        if "removed" not in event_columns:
            connection.exec_driver_sql(
                "ALTER TABLE event_types ADD COLUMN removed BOOLEAN NOT NULL DEFAULT 0"
            )

        contact_columns = _columns(connection, "contacts")
        if contact_columns:
            for column, definition in (
                ("phone", "VARCHAR(40) NOT NULL DEFAULT ''"),
                ("job", "VARCHAR(120) NOT NULL DEFAULT ''"),
                ("company", "VARCHAR(120) NOT NULL DEFAULT ''"),
                ("linkedin", "VARCHAR(300) NOT NULL DEFAULT ''"),
                ("timezone", "VARCHAR(64) NOT NULL DEFAULT ''"),
            ):
                if column not in contact_columns:
                    connection.exec_driver_sql(f"ALTER TABLE contacts ADD COLUMN {column} {definition}")


def _slugify(value: str) -> str:
    cleaned = "".join(char.lower() if char.isalnum() else "-" for char in value)
    slug = "-".join(part for part in cleaned.split("-") if part)
    return slug[:80] or "meeting"


def _columns(connection, table: str) -> set[str]:
    rows = connection.exec_driver_sql(f"PRAGMA table_info({table})")
    return {row[1] for row in rows}


def _rebuild_bookings(connection) -> None:
    """Drop the old unique slot rule so a cancelled time can be booked again."""

    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    connection.exec_driver_sql(
        """
        CREATE TABLE bookings_new (
            id INTEGER NOT NULL PRIMARY KEY,
            event_type_id INTEGER NOT NULL,
            guest_id INTEGER,
            guest_name VARCHAR(120) NOT NULL,
            guest_email VARCHAR(200) NOT NULL,
            guest_timezone VARCHAR(64) NOT NULL,
            start_utc DATETIME NOT NULL,
            end_utc DATETIME NOT NULL,
            cancelled BOOLEAN NOT NULL DEFAULT 0,
            cancel_reason VARCHAR(300),
            cancelled_by VARCHAR(20),
            duration_minutes INTEGER,
            location VARCHAR(20),
            meeting_link VARCHAR(500),
            FOREIGN KEY(event_type_id) REFERENCES event_types (id),
            FOREIGN KEY(guest_id) REFERENCES guests (id)
        )
        """
    )
    connection.exec_driver_sql(
        """
        INSERT INTO bookings_new (
            id, event_type_id, guest_id, guest_name, guest_email,
            guest_timezone, start_utc, end_utc, cancelled, cancel_reason, cancelled_by
        )
        SELECT id, event_type_id, NULL, guest_name, guest_email,
               guest_timezone, start_utc, end_utc, 0, NULL, NULL
        FROM bookings
        """
    )
    connection.exec_driver_sql("DROP TABLE bookings")
    connection.exec_driver_sql("ALTER TABLE bookings_new RENAME TO bookings")
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX uq_booking_active_slot "
        "ON bookings (event_type_id, start_utc) WHERE cancelled = 0"
    )
    connection.exec_driver_sql("PRAGMA foreign_keys=ON")


@contextmanager
def open_session():
    init_db()
    session = session_factory()()
    try:
        yield session
    finally:
        session.close()


def get_db():
    session = session_factory()()
    try:
        yield session
    finally:
        session.close()
