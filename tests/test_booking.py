import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db import init_db, open_session, session_factory
from app.main import app
from app.models import Booking, Guest
from app.schedule import SlotUnavailable, book_slot, create_event, format_when
from app.seed import GUEST_EMAIL, GUEST_PASSWORD


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'book.db'}")
    init_db()
    with TestClient(app) as test_client:
        signed_in = test_client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/client/bookings"},
            follow_redirects=False,
        )
        assert signed_in.status_code == 303
        yield test_client


def _thursday() -> str:
    day = datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=21)
    while day.weekday() != 3:
        day += timedelta(days=1)
    return day.isoformat()


def _slot_starts(html: str) -> list[str]:
    return [unquote(value) for value in re.findall(r"start=([^\"&]+)", html)]


def test_guest_books_a_slot_and_cannot_book_it_again(client: TestClient) -> None:
    day = _thursday()
    listing = client.get("/book/alex")
    assert listing.status_code == 200
    assert "30-minute meeting" in listing.text
    assert "Choose an event" in listing.text
    assert "Bookings must be at least 15 minutes ahead" in listing.text
    assert "10 minutes between meetings" not in listing.text
    page = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
    assert page.status_code == 200
    assert "30-minute meeting" in page.text
    assert "30 min" in page.text
    assert "Book at least 15 minutes ahead" in page.text
    assert "10 minutes stay free between meetings" not in page.text
    assert "Blocked" not in page.text
    assert "Lunch" in page.text
    assert "1:00 PM – 1:30 PM" in page.text
    assert 'name="duration"' not in page.text
    assert "Google Meet" in page.text
    assert "9:00 AM" in page.text
    assert 'href="/client/bookings">Your bookings</a>' in page.text
    assert 'href="/client/contacts">Contacts</a>' in page.text
    assert "Book a meeting" not in page.text

    start = _slot_starts(page.text)[0]
    details = client.get("/book/alex/30-minute-meeting/details", params={"start": start, "tz": "America/New_York"})
    assert details.status_code == 200
    assert "Confirm booking" in details.text

    booked = client.post(
        "/book/alex/30-minute-meeting",
        data={
            "guest_timezone": "America/New_York",
            "start": start,
            "location": "zoom",
        },
        follow_redirects=False,
    )
    assert booked.status_code == 303
    confirmation = client.get(booked.headers["location"])
    assert confirmation.status_code == 200
    assert "You're booked" in confirmation.text
    assert "Sam Patel" in confirmation.text
    assert "30 min" in confirmation.text
    assert "Zoom" in confirmation.text
    assert "Waiting for the host to add the Zoom link." in confirmation.text
    assert "Add to Google Calendar" in confirmation.text
    calendar = client.get(confirmation.url.path + "/calendar")
    assert "Client Google Calendar" in calendar.text
    assert "accounts.google.com/AddSession" in calendar.text
    assert "calendar.google.com%2Fcalendar%2Frender" in calendar.text

    again = client.post(
        "/book/alex/30-minute-meeting",
        data={
            "guest_timezone": "America/New_York",
            "start": start,
        },
    )
    assert again.status_code == 409
    assert "no longer available" in again.text

    refreshed = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
    assert start not in _slot_starts(refreshed.text)


def test_kolkata_guest_sees_the_same_instant_in_local_time(client: TestClient) -> None:
    day = _thursday()
    new_york = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
    kolkata = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "Asia/Kolkata"})
    first = _slot_starts(new_york.text)[0]
    start = datetime.fromisoformat(first)
    guest_clock = format_when(start, "Asia/Kolkata").split(" at ")[1]
    host_clock = format_when(start, "America/New_York").split(" at ")[1]

    assert host_clock == "9:00 AM"
    assert first in _slot_starts(kolkata.text)
    assert guest_clock in kolkata.text
    assert guest_clock != host_clock

    booked = client.post(
        "/book/alex/30-minute-meeting",
        data={
            "guest_timezone": "Asia/Kolkata",
            "start": first,
        },
        follow_redirects=True,
    )
    assert booked.status_code == 200
    assert guest_clock in booked.text
    assert host_clock in booked.text


def test_home_page_does_not_open_the_booking_page(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'home.db'}")
    init_db()
    with TestClient(app) as client:
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200
        assert "TimeKnot" in home.text
        assert "Pick a time without the back and forth." in home.text
        assert "Sign up for free" in home.text
        assert 'href="/client/register"' in home.text
        assert "9:00 AM" not in home.text


def test_booking_requires_a_guest_session(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'anon.db'}")
    init_db()
    with TestClient(app) as client:
        day = _thursday()
        page = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": day, "tz": "UTC"},
            follow_redirects=False,
        )
        assert page.status_code == 303
        assert page.headers["location"].startswith("/client/login")
        assert "9:00 AM" not in page.text
        login = client.get(page.headers["location"])
        assert "Client login" in login.text
        assert "Host login" in login.text
        assert "TimeKnot" in login.text


def test_unknown_host_is_not_found(client: TestClient) -> None:
    assert client.get("/book/missing").status_code == 404


def test_database_rejects_a_duplicate_slot(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'unique.db'}")
    init_db()
    with TestClient(app) as browser:
        signed_in = browser.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/client/bookings"},
            follow_redirects=False,
        )
        assert signed_in.status_code == 303
        day = _thursday()
        html = browser.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "UTC"})
        start = datetime.fromisoformat(_slot_starts(html.text)[0])
    with open_session() as session:
        guest = session.scalar(select(Guest).where(Guest.email == GUEST_EMAIL))
        assert guest is not None
        booking = book_slot(
            session,
            "alex",
            guest=guest,
            guest_timezone="UTC",
            start=start,
            event_slug="30-minute-meeting",
        )
        session.add(
            Booking(
                event_type_id=booking.event_type_id,
                guest_name="Other Guest",
                guest_email="other@example.com",
                guest_timezone="UTC",
                start_utc=booking.start_utc,
                end_utc=booking.end_utc,
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
        stored = session.scalars(select(Booking)).all()
        assert len(stored) == 1


def test_two_events_cannot_be_booked_at_the_same_instant(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'race.db'}")
    init_db()
    with TestClient(app) as browser:
        signed_in = browser.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/client/bookings"},
            follow_redirects=False,
        )
        assert signed_in.status_code == 303
        day = _thursday()
        html = browser.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "UTC"})
        start = datetime.fromisoformat(_slot_starts(html.text)[0])
    with open_session() as session:
        other = create_event(session, "alex", title="Intro call", duration_minutes=15)
        other_slug = other.slug

    barrier = threading.Barrier(2)

    def _attempt(event_slug: str) -> str:
        barrier.wait()
        with session_factory()() as session:
            guest = session.scalar(select(Guest).where(Guest.email == GUEST_EMAIL))
            assert guest is not None
            try:
                book_slot(
                    session,
                    "alex",
                    guest=guest,
                    guest_timezone="UTC",
                    start=start,
                    event_slug=event_slug,
                )
            except SlotUnavailable:
                return "taken"
            return "booked"

    for _ in range(8):
        with session_factory()() as session:
            for booking in session.scalars(select(Booking)).all():
                session.delete(booking)
            session.commit()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_attempt, ["30-minute-meeting", other_slug]))
        assert sorted(results) == ["booked", "taken"]
        with session_factory()() as session:
            stored = session.scalars(select(Booking).where(Booking.cancelled.is_(False))).all()
            assert len(stored) == 1
