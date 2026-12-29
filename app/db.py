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
    cursor.close()


def database_url() -> str:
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
    with session_factory()() as session:
        seed(session)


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
