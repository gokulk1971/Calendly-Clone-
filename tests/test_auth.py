from datetime import datetime, timedelta, timezone
from urllib.parse import unquote
import re

from fastapi.testclient import TestClient
from sqlalchemy import select
from zoneinfo import ZoneInfo

from app.db import init_db, session_factory
from app.main import app
from app.models import Booking
from app.schedule import format_when
from app.seed import GUEST_EMAIL, GUEST_PASSWORD, HOST_EMAIL, HOST_PASSWORD


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'auth.db'}")
    init_db()
    return TestClient(app)


def _thursday() -> str:
    day = datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=21)
    while day.weekday() != 3:
        day += timedelta(days=1)
    return day.isoformat()


def _slot_starts(html: str) -> list[str]:
    return [unquote(value) for value in re.findall(r"start=([^\"&]+)", html)]


def _login_guest(client: TestClient) -> None:
    response = client.post(
        "/client/login",
        data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/client/bookings"},
        follow_redirects=False,
    )
    assert response.status_code == 303


def _login_host(client: TestClient) -> None:
    response = client.post(
        "/host/login",
        data={"email": HOST_EMAIL, "password": HOST_PASSWORD, "next": "/host/alex"},
        follow_redirects=False,
    )
    assert response.status_code == 303


def _book(client: TestClient) -> tuple[str, str]:
    day = _thursday()
    page = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
    start = _slot_starts(page.text)[0]
    booked = client.post(
        "/book/alex/30-minute-meeting",
        data={"guest_timezone": "America/New_York", "start": start},
        follow_redirects=False,
    )
    assert booked.status_code == 303
    return day, start


def test_wrong_host_password_is_rejected(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        response = client.post(
            "/host/login",
            data={"email": HOST_EMAIL, "password": "wrong-password", "next": "/host/alex"},
        )
        assert response.status_code == 401
        assert "Email or password is wrong." in response.text
        locked = client.get("/host/alex", follow_redirects=False)
        assert locked.status_code == 303


def test_host_cancel_makes_the_slot_available_again(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        day, start = _book(client)
        taken = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
        assert start not in _slot_starts(taken.text)

        _login_host(client)
        dashboard = client.get("/host/alex")
        booking_id = re.search(r"/host/alex/bookings/(\d+)/cancel", dashboard.text)
        assert booking_id is not None
        missing_reason = client.post(
            f"/host/alex/bookings/{booking_id.group(1)}/cancel",
            follow_redirects=False,
        )
        assert missing_reason.status_code == 400
        assert "Choose a reason for cancelling." in missing_reason.text

        cancelled = client.post(
            f"/host/alex/bookings/{booking_id.group(1)}/cancel",
            data={"reason": "conflict"},
            follow_redirects=False,
        )
        assert cancelled.status_code == 303
        dashboard = client.get("/host/alex")
        assert "Cancelled by host. Reason: Schedule conflict" in dashboard.text

        _login_guest(client)
        guest_list = client.get("/client/bookings")
        assert "Cancelled by host. Reason: Schedule conflict" in guest_list.text
        open_again = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
        assert start in _slot_starts(open_again.text)

        again = client.post(
            "/book/alex/30-minute-meeting",
            data={"guest_timezone": "America/New_York", "start": start},
            follow_redirects=False,
        )
        assert again.status_code == 303


def test_guest_can_cancel_their_own_meeting(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        day, start = _book(client)
        listing = client.get("/client/bookings")
        assert "Sam Patel" in listing.text
        assert 'href="/client/contacts">Contacts</a>' in listing.text
        assert 'href="/client/bookings">Your bookings</a>' in listing.text
        assert "Book a meeting" not in listing.text
        assert "Add to Google Calendar" in listing.text
        assert "Reschedule" in listing.text
        booking_id = re.search(r"/client/bookings/(\d+)/cancel", listing.text)
        assert booking_id is not None
        calendar = client.get(f"/client/bookings/{booking_id.group(1)}/calendar")
        assert "Client Google Calendar" in calendar.text
        assert "Host Google Calendar" not in calendar.text
        assert "accounts.google.com/AddSession" in calendar.text
        assert "calendar.google.com%2Fcalendar%2Frender" in calendar.text

        cancelled = client.post(
            f"/client/bookings/{booking_id.group(1)}/cancel",
            data={"reason": "custom", "custom_reason": "Feeling unwell"},
            follow_redirects=True,
        )
        assert cancelled.status_code == 200
        assert "You have no upcoming bookings." in cancelled.text
        assert "Cancelled by client. Reason: Feeling unwell" in cancelled.text

        _login_host(client)
        dashboard = client.get("/host/alex")
        assert "Cancelled by client. Reason: Feeling unwell" in dashboard.text
        _login_guest(client)

        open_again = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
        assert start in _slot_starts(open_again.text)


def test_client_can_reschedule_to_another_open_time(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        day, start = _book(client)
        listing = client.get("/client/bookings")
        booking_id = re.search(r"/client/bookings/(\d+)/reschedule", listing.text)
        assert booking_id is not None
        page = client.get(
            f"/client/bookings/{booking_id.group(1)}/reschedule",
            params={"date": day, "tz": "America/New_York"},
        )
        assert page.status_code == 200
        assert start in _slot_starts(page.text)
        later = [slot for slot in _slot_starts(page.text) if slot != start]
        new_start = later[2]
        confirm = client.get(
            f"/client/bookings/{booking_id.group(1)}/reschedule/details",
            params={"start": new_start, "tz": "America/New_York"},
        )
        assert confirm.status_code == 200
        assert "Confirm new time" in confirm.text
        moved = client.post(
            f"/client/bookings/{booking_id.group(1)}/reschedule",
            data={"start": new_start, "tz": "America/New_York"},
            follow_redirects=False,
        )
        assert moved.status_code == 303
        open_page = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
        assert start in _slot_starts(open_page.text)
        assert new_start not in _slot_starts(open_page.text)
        updated = client.get("/client/bookings")
        assert format_when(datetime.fromisoformat(new_start), "America/New_York") in updated.text


def test_host_can_reschedule_a_meeting(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        day, start = _book(client)
        _login_host(client)
        dashboard = client.get("/host/alex")
        booking_id = re.search(r"/host/alex/bookings/(\d+)/reschedule", dashboard.text)
        assert booking_id is not None
        page = client.get(
            f"/host/alex/bookings/{booking_id.group(1)}/reschedule",
            params={"date": day, "tz": "America/New_York"},
        )
        new_start = next(slot for slot in _slot_starts(page.text) if slot != start)
        moved = client.post(
            f"/host/alex/bookings/{booking_id.group(1)}/reschedule",
            data={"start": new_start, "tz": "America/New_York"},
            follow_redirects=False,
        )
        assert moved.status_code == 303
        dashboard = client.get("/host/alex")
        assert format_when(datetime.fromisoformat(new_start), "America/New_York") in dashboard.text
        _login_guest(client)
        listing = client.get("/client/bookings")
        assert format_when(datetime.fromisoformat(new_start), "America/New_York") in listing.text


def test_host_sends_the_meeting_link_the_client_asked_for(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        day = _thursday()
        page = client.get(
            "/book/alex/30-minute-meeting",
            params={"date": day, "tz": "America/New_York", "location": "meet"},
        )
        start = _slot_starts(page.text)[0]
        booked = client.post(
            "/book/alex/30-minute-meeting",
            data={
                "guest_timezone": "America/New_York",
                "start": start,
                "location": "meet",
            },
            follow_redirects=True,
        )
        assert "Google Meet" in booked.text
        assert "Waiting for the host to add the Google Meet link." in booked.text

        _login_host(client)
        dashboard = client.get("/host/alex")
        booking_id = re.search(r"/host/alex/bookings/(\d+)/link", dashboard.text)
        assert booking_id is not None
        assert "30 min" in dashboard.text
        assert "Google Meet" in dashboard.text
        sent = client.post(
            f"/host/alex/bookings/{booking_id.group(1)}/link",
            data={"meeting_link": "https://meet.google.com/abc-defg-hij"},
            follow_redirects=True,
        )
        assert "https://meet.google.com/abc-defg-hij" in sent.text

        _login_guest(client)
        listing = client.get("/client/bookings")
        assert "https://meet.google.com/abc-defg-hij" in listing.text
        assert "Waiting for the host" not in listing.text


def test_host_and_client_calendar_pages_are_separate(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        _book(client)
        listing = client.get("/client/bookings")
        booking_id = re.search(r"/client/bookings/(\d+)/calendar", listing.text)
        assert booking_id is not None
        client_calendar = client.get(f"/client/bookings/{booking_id.group(1)}/calendar")
        assert "Client Google Calendar" in client_calendar.text
        assert "separate from the host calendar" in client_calendar.text

        _login_host(client)
        host_calendar = client.get(f"/host/alex/bookings/{booking_id.group(1)}/calendar")
        assert "Host Google Calendar" in host_calendar.text
        assert "separate from the client calendar" in host_calendar.text
        blocked = client.get(f"/client/bookings/{booking_id.group(1)}/calendar", follow_redirects=False)
        assert blocked.status_code == 303
        assert blocked.headers["location"].startswith("/client/login")


def test_signing_in_as_host_ends_the_guest_session(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        guest_page = client.get("/client/bookings")
        assert guest_page.status_code == 200

        _login_host(client)
        host_page = client.get("/host/alex")
        assert host_page.status_code == 200
        assert "Save hours" in host_page.text
        assert "Client login" in host_page.text
        assert "Sign out" in host_page.text

        bookings = client.get("/client/bookings", follow_redirects=False)
        assert bookings.status_code == 303
        assert bookings.headers["location"].startswith("/client/login")

        book = client.get("/book/alex", follow_redirects=False)
        assert book.status_code == 303
        assert book.headers["location"].startswith("/client/login")


def test_signing_in_as_guest_ends_the_host_session(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_host(client)
        _login_guest(client)

        host_page = client.get("/host/alex", follow_redirects=False)
        assert host_page.status_code == 303
        assert host_page.headers["location"].startswith("/host/login")

        guest_page = client.get("/client/bookings")
        assert guest_page.status_code == 200
        assert "Host login" in guest_page.text
        assert "Sign out" in guest_page.text
        assert "Save hours" not in guest_page.text


def test_guest_can_register_and_book(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        created = client.post(
            "/client/register",
            data={
                "name": "Riya Shah",
                "email": "riya@example.com",
                "password": "guest-pass-123",
                "next": "/client/bookings",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303
        day, start = _book(client)
        confirmation = client.get("/client/bookings")
        assert "Riya Shah" in confirmation.text
        assert "30-minute meeting" in confirmation.text
        taken = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
        assert start not in _slot_starts(taken.text)


def test_host_can_register_and_open_the_dashboard(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        created = client.post(
            "/host/register",
            data={
                "name": "Priya Shah",
                "email": "priya@example.com",
                "password": "host-pass-123",
                "host_timezone": "Asia/Kolkata",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303
        assert created.headers["location"] == "/host/priya-shah"
        dashboard = client.get("/host/priya-shah")
        assert dashboard.status_code == 200
        assert "Priya Shah" in dashboard.text
        assert "Add event" in dashboard.text
        events = client.get("/book/priya-shah", follow_redirects=False)
        assert events.status_code == 303


def test_login_cookie_ends_with_the_browser_session(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        host = client.post(
            "/host/login",
            data={"email": HOST_EMAIL, "password": HOST_PASSWORD, "next": "/host/alex"},
            follow_redirects=False,
        )
        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/client/bookings"},
            follow_redirects=False,
        )
        for response, name in ((host, "scheduler_host"), (guest, "scheduler_guest")):
            cookies = response.headers.get_list("set-cookie")
            session_cookie = next(cookie for cookie in cookies if cookie.startswith(f"{name}=") and "Max-Age=0" not in cookie)
            assert "Max-Age" not in session_cookie
            assert "Expires" not in session_cookie


def test_client_home_uses_contacts_instead_of_a_default_host(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        home = client.get("/")
        assert home.status_code == 200
        assert 'href="/client/contacts">Contacts</a>' in home.text
        assert "Book a meeting" not in home.text
        assert "/book/alex" not in home.text


def test_contacts_keep_hosts_from_held_meetings_and_saved_details(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        day, start = _book(client)
        start_at = datetime.fromisoformat(start).astimezone(timezone.utc)
        with session_factory()() as session:
            booking = session.scalar(select(Booking).where(Booking.start_utc == start_at))
            assert booking is not None
            booking.start_utc = datetime(2026, 1, 8, 15, 0, tzinfo=timezone.utc)
            booking.end_utc = datetime(2026, 1, 8, 15, 30, tzinfo=timezone.utc)
            session.commit()

        listing = client.get("/client/bookings")
        assert "Past meetings" in listing.text
        assert "Upcoming" in listing.text
        assert "Cancelled" in listing.text
        assert "30-minute meeting with Alex Rivera" in listing.text
        assert "You have no upcoming bookings." in listing.text

        contacts = client.get("/client/contacts")
        assert contacts.status_code == 200
        assert "Alex Rivera" in contacts.text
        assert HOST_EMAIL in contacts.text
        assert "America/New_York" in contacts.text
        assert "Booking link" not in contacts.text
        assert "From a meeting you already held." in contacts.text
        assert "Phone number" in contacts.text
        assert "Job" in contacts.text
        assert "Company" in contacts.text
        assert "LinkedIn" in contacts.text

        saved = client.post(
            "/client/contacts",
            data={
                "name": "Priya Shah",
                "email": "priya@example.com",
                "phone": "+91 98765 43210",
                "job": "Designer",
                "company": "North Studio",
                "linkedin": "https://www.linkedin.com/in/priya-shah",
                "timezone": "Asia/Kolkata",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        page = client.get("/client/contacts")
        assert "Priya Shah" in page.text
        assert "priya@example.com" in page.text
        assert "+91 98765 43210" in page.text
        assert "Designer" in page.text
        assert "North Studio" in page.text
        assert "https://www.linkedin.com/in/priya-shah" in page.text
        assert "Asia/Kolkata" in page.text


def test_a_restart_ends_the_signed_in_session(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_host(client)
        assert client.get("/host/alex").status_code == 200
        monkeypatch.setattr("app.auth.BOOT_ID", "restarted")
        locked = client.get("/host/alex", follow_redirects=False)
        assert locked.status_code == 303
        assert locked.headers["location"].startswith("/host/login")
