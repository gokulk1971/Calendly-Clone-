from datetime import datetime, timedelta, timezone
from urllib.parse import unquote
import re

from fastapi.testclient import TestClient
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.db import init_db, session_factory
from app.main import app
from app.models import Booking, User
from app.seed import GUEST_EMAIL, GUEST_PASSWORD, HOST_EMAIL, HOST_PASSWORD


class _SignedInClient:
    def __init__(self, client: TestClient) -> None:
        self.client = client

    def __enter__(self) -> TestClient:
        self.client.__enter__()
        host = self.client.post(
            "/host/login",
            data={"email": HOST_EMAIL, "password": HOST_PASSWORD, "next": "/host/alex"},
            follow_redirects=False,
        )
        assert host.status_code == 303
        return self.client

    def __exit__(self, *args) -> None:
        self.client.__exit__(*args)


def _client(tmp_path, monkeypatch) -> _SignedInClient:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'host.db'}")
    init_db()
    return _SignedInClient(TestClient(app))


def _future_weekday(weekday: int) -> str:
    day = datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=21)
    while day.weekday() != weekday:
        day += timedelta(days=1)
    return day.isoformat()


def _slot_starts(html: str) -> list[str]:
    return [unquote(value) for value in re.findall(r"start=([^\"&]+)", html)]


def _hours(**overrides: str) -> dict[str, str]:
    form = {
        "host_timezone": "America/New_York",
        "event_slug": "30-minute-meeting",
    }
    for weekday in range(7):
        form[f"start_{weekday}"] = "09:00"
        form[f"end_{weekday}"] = "17:00"
        if weekday < 5:
            form[f"open_{weekday}"] = "on"
    form.update(overrides)
    return form


def test_host_sees_an_empty_list_then_the_booking(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        empty = client.get("/host/alex")
        assert empty.status_code == 200
        assert "No upcoming bookings." in empty.text
        assert "/book/alex" in empty.text
        assert "Alex Rivera" in empty.text
        assert "45 min" in empty.text
        assert "bookings at least 15 minutes ahead" not in empty.text
        assert 'name="host_name"' not in empty.text
        assert "New event type" in empty.text
        assert "Upcoming" in empty.text
        assert "Past meetings" in empty.text
        assert "No past meetings." in empty.text
        assert "Cancelled" in empty.text
        assert 'href="/host/alex">Host</a>' not in empty.text
        assert 'href="/host/alex">Alex Rivera</a>' not in empty.text

        day = _future_weekday(3)
        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        page = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
        start = _slot_starts(page.text)[0]
        booked = client.post(
            "/book/alex/30-minute-meeting",
            data={
                "guest_timezone": "America/New_York",
                "start": start,
            },
            follow_redirects=True,
        )
        assert booked.status_code == 200

        host = client.post(
            "/host/login",
            data={"email": HOST_EMAIL, "password": HOST_PASSWORD, "next": "/host/alex"},
            follow_redirects=False,
        )
        assert host.status_code == 303
        dashboard = client.get("/host/alex")
        home = client.get("/")
        assert 'href="/host/login">Host login</a>' in home.text
        assert "Sam Patel" in dashboard.text
        assert "sam@example.com" in dashboard.text
        assert "Add to Google Calendar" in dashboard.text
        assert "Reschedule" in dashboard.text
        booking_id = re.search(r"/host/alex/bookings/(\d+)/cancel", dashboard.text)
        assert booking_id is not None
        calendar = client.get(f"/host/alex/bookings/{booking_id.group(1)}/calendar")
        assert "Host Google Calendar" in calendar.text
        assert "accounts.google.com/AddSession" in calendar.text
        assert "calendar.google.com%2Fcalendar%2Frender" in calendar.text
        assert "No upcoming bookings." not in dashboard.text


def test_saving_hours_changes_the_guest_slots(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        form = _hours()
        for weekday in range(7):
            form.pop(f"open_{weekday}", None)
        form["open_2"] = "on"
        form["start_2"] = "10:00"
        form["end_2"] = "11:00"

        saved = client.post("/host/alex", data=form, follow_redirects=False)
        assert saved.status_code == 303
        assert saved.headers["location"] == "/host/alex?saved=1&event=30-minute-meeting"
        page = client.get(saved.headers["location"])
        assert "Saved." in page.text
        assert "30-minute meeting" in page.text
        assert "Alex Rivera" in page.text

        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        wednesday = _future_weekday(2)
        thursday = _future_weekday(3)
        open_day = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": wednesday, "tz": "America/New_York", "location": "meet"},
        )
        closed_day = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": thursday, "tz": "America/New_York", "location": "meet"},
        )
        assert len(_slot_starts(open_day.text)) == 2
        assert "10:00 AM" in open_day.text
        assert "10:30 AM" in open_day.text
        assert _slot_starts(closed_day.text) == []


def test_saving_hours_updates_every_event(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        created = client.post(
            "/host/alex/events",
            data={"title": "Intro call", "duration_minutes": "15"},
            follow_redirects=False,
        )
        assert created.status_code == 303

        form = _hours()
        form["event_slug"] = "intro-call"
        for weekday in range(7):
            form.pop(f"open_{weekday}", None)
        form["open_2"] = "on"
        form["start_2"] = "10:00"
        form["end_2"] = "11:00"
        saved = client.post("/host/alex", data=form, follow_redirects=False)
        assert saved.status_code == 303

        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        wednesday = _future_weekday(2)
        thursday = _future_weekday(3)
        older = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": wednesday, "tz": "America/New_York"},
        )
        newer = client.get(
            "/book/alex/intro-call",
            params={"date": wednesday, "tz": "America/New_York"},
        )
        older_closed = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": thursday, "tz": "America/New_York"},
        )
        newer_closed = client.get(
            "/book/alex/intro-call",
            params={"date": thursday, "tz": "America/New_York"},
        )
        assert "10:00 AM" in older.text
        assert "10:30 AM" in older.text
        assert "10:00 AM" in newer.text
        assert "10:45 AM" in newer.text
        assert _slot_starts(older_closed.text) == []
        assert _slot_starts(newer_closed.text) == []


def test_hours_that_end_before_they_start_are_rejected(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        form = _hours(end_0="08:00")
        rejected = client.post("/host/alex", data=form)
        assert rejected.status_code == 400
        assert "Monday must end after it starts." in rejected.text

        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        thursday = _future_weekday(3)
        still_open = client.get("/book/alex/30-minute-meeting", params={"date": thursday, "tz": "America/New_York"})
        assert "9:00 AM" in still_open.text


def test_host_can_add_an_event_and_block_lunch(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        created = client.post(
            "/host/alex/events",
            data={"title": "Intro call", "duration_minutes": "15"},
            follow_redirects=False,
        )
        assert created.status_code == 303
        assert created.headers["location"] == "/host/alex?event=intro-call"

        thursday = _future_weekday(3)
        blocked = client.post(
            "/host/alex/blocks",
            data={
                "event_slug": "30-minute-meeting",
                "block_date": thursday,
                "block_start": "15:00",
                "block_end": "16:00",
            },
            follow_redirects=False,
        )
        assert blocked.status_code == 303

        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        listing = client.get("/book/alex")
        assert "30-minute meeting" in listing.text
        assert "Intro call" in listing.text
        slots = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": thursday, "tz": "America/New_York"},
        )
        slot_labels = [label.strip() for label in re.findall(r">\s*([^<]+)\s*</a>", slots.text)]
        assert "1:00 PM" not in slot_labels
        assert "3:00 PM" not in slot_labels
        assert "3:30 PM" not in slot_labels
        assert "4:00 PM" in slot_labels
        assert "Lunch" in slots.text
        assert "1:00 PM – 1:30 PM" in slots.text
        assert "Blocked" not in slots.text
        assert "3:00 PM – 4:00 PM" not in slots.text
        intro = client.get(
            "/book/alex/intro-call",
            params={"date": thursday, "tz": "America/New_York"},
        )
        assert "Intro call" in intro.text
        intro_labels = [label.strip() for label in re.findall(r">\s*([^<]+)\s*</a>", intro.text)]
        assert "1:00 PM" not in intro_labels
        assert "3:00 PM" not in intro_labels


def test_booking_keeps_a_ten_minute_gap(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        day = _future_weekday(3)
        page = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": day, "tz": "America/New_York"},
        )
        starts = _slot_starts(page.text)
        booked = client.post(
            "/book/alex/30-minute-meeting",
            data={"guest_timezone": "America/New_York", "start": starts[0]},
            follow_redirects=False,
        )
        assert booked.status_code == 303
        refreshed = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": day, "tz": "America/New_York"},
        )
        remaining = _slot_starts(refreshed.text)
        assert starts[0] not in remaining
        assert starts[1] not in remaining
        assert starts[2] in remaining


def test_removing_an_event_keeps_existing_bookings(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        created = client.post(
            "/host/alex/events",
            data={"title": "Intro call", "duration_minutes": "15"},
            follow_redirects=False,
        )
        assert created.status_code == 303

        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        day = _future_weekday(3)
        page = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": day, "tz": "America/New_York"},
        )
        start = _slot_starts(page.text)[0]
        booked = client.post(
            "/book/alex/30-minute-meeting",
            data={"guest_timezone": "America/New_York", "start": start},
            follow_redirects=False,
        )
        assert booked.status_code == 303

        host = client.post(
            "/host/login",
            data={"email": HOST_EMAIL, "password": HOST_PASSWORD, "next": "/host/alex"},
            follow_redirects=False,
        )
        assert host.status_code == 303
        removed = client.post("/host/alex/events/30-minute-meeting/remove", follow_redirects=False)
        assert removed.status_code == 303
        dashboard = client.get("/host/alex")
        assert "Sam Patel" in dashboard.text
        assert "30-minute meeting" in dashboard.text
        assert 'href="/host/alex?event=30-minute-meeting#upcoming"' not in dashboard.text

        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        listing = client.get("/book/alex")
        assert "Intro call" in listing.text
        assert "30-minute meeting" not in listing.text
        gone = client.get("/book/alex/30-minute-meeting", follow_redirects=False)
        assert gone.status_code == 404
        bookings = client.get("/client/bookings")
        assert "30-minute meeting" in bookings.text


def test_clicking_an_event_highlights_its_upcoming_meetings(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        created = client.post(
            "/host/alex/events",
            data={"title": "Intro call", "duration_minutes": "15"},
            follow_redirects=False,
        )
        assert created.status_code == 303

        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        day = _future_weekday(3)
        page = client.get(
            "/book/alex/intro-call",
            params={"date": day, "tz": "America/New_York"},
        )
        start = _slot_starts(page.text)[0]
        booked = client.post(
            "/book/alex/intro-call",
            data={"guest_timezone": "America/New_York", "start": start},
            follow_redirects=False,
        )
        assert booked.status_code == 303

        host = client.post(
            "/host/login",
            data={"email": HOST_EMAIL, "password": HOST_PASSWORD, "next": "/host/alex"},
            follow_redirects=False,
        )
        assert host.status_code == 303
        selected = client.get("/host/alex", params={"event": "intro-call"})
        assert "bg-amber-50" in selected.text
        assert "Sam Patel · Intro call" in selected.text
        other = client.get("/host/alex", params={"event": "30-minute-meeting"})
        highlighted = other.text.split("Sam Patel · Intro call", 1)[0]
        assert "bg-amber-50" not in highlighted[-80:]


def test_a_booked_time_cannot_be_blocked(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        day = _future_weekday(3)
        page = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": day, "tz": "America/New_York"},
        )
        start = _slot_starts(page.text)[0]
        booked = client.post(
            "/book/alex/30-minute-meeting",
            data={"guest_timezone": "America/New_York", "start": start},
            follow_redirects=False,
        )
        assert booked.status_code == 303

        host = client.post(
            "/host/login",
            data={"email": HOST_EMAIL, "password": HOST_PASSWORD, "next": "/host/alex"},
            follow_redirects=False,
        )
        assert host.status_code == 303
        local = datetime.fromisoformat(start).astimezone(ZoneInfo("America/New_York"))
        blocked = client.post(
            "/host/alex/blocks",
            data={
                "block_date": local.date().isoformat(),
                "block_start": local.strftime("%H:%M"),
                "block_end": (local + timedelta(minutes=30)).strftime("%H:%M"),
            },
        )
        assert blocked.status_code == 400
        hours, _, block = blocked.text.partition("Block a time")
        assert "That time already has a meeting booked." not in hours
        assert "That time already has a meeting booked." in block


def test_renamed_host_booking_link_uses_the_host_name(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'renamed.db'}")
    init_db()
    with session_factory()() as session:
        host = session.scalar(select(User).where(User.email == HOST_EMAIL))
        assert host is not None
        host.name = "Gokul"
        session.commit()
    init_db()
    with TestClient(app) as client:
        signed_in = client.post(
            "/host/login",
            data={"email": HOST_EMAIL, "password": HOST_PASSWORD, "next": "/host/gokul"},
            follow_redirects=False,
        )
        assert signed_in.status_code == 303
        page = client.get("/host/gokul")
        assert page.status_code == 200
        assert 'value="http://testserver/book/gokul"' in page.text
        assert "/book/alex" not in page.text
        old_host = client.get("/host/alex", params={"event": "30-minute-meeting"}, follow_redirects=False)
        assert old_host.status_code == 307
        assert old_host.headers["location"] == "/host/gokul?event=30-minute-meeting"
        old_book = client.get("/book/alex", follow_redirects=False)
        assert old_book.status_code == 307
        assert old_book.headers["location"] == "/book/gokul"


def test_host_sees_past_meetings_after_they_end(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        day = _future_weekday(3)
        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        page = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
        start = _slot_starts(page.text)[0]
        booked = client.post(
            "/book/alex/30-minute-meeting",
            data={"guest_timezone": "America/New_York", "start": start},
            follow_redirects=False,
        )
        assert booked.status_code == 303

        start_at = datetime.fromisoformat(start).astimezone(timezone.utc)
        with session_factory()() as session:
            booking = session.scalar(select(Booking).where(Booking.start_utc == start_at))
            assert booking is not None
            booking.start_utc = datetime(2026, 1, 8, 15, 0, tzinfo=timezone.utc)
            booking.end_utc = datetime(2026, 1, 8, 15, 30, tzinfo=timezone.utc)
            session.commit()

        host = client.post(
            "/host/login",
            data={"email": HOST_EMAIL, "password": HOST_PASSWORD, "next": "/host/alex"},
            follow_redirects=False,
        )
        assert host.status_code == 303
        dashboard = client.get("/host/alex")
        assert "Past meetings" in dashboard.text
        assert "Sam Patel · 30-minute meeting" in dashboard.text
        assert "No past meetings." not in dashboard.text
        assert "No upcoming bookings." in dashboard.text
        past_section = dashboard.text.split("Past meetings", 1)[1].split("Cancelled", 1)[0]
        assert "Sam Patel · 30-minute meeting" in past_section
        assert "Cancel meeting" not in past_section
        assert "Reschedule" not in past_section


def test_unknown_host_dashboard_is_not_found(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        assert client.get("/host/missing").status_code == 404


def test_host_page_redirects_when_signed_out(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'locked.db'}")
    init_db()
    with TestClient(app) as client:
        response = client.get("/host/alex", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("/host/login")
        assert "Save hours" not in client.get("/host/login").text
