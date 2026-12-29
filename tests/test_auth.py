from datetime import datetime, timedelta
from urllib.parse import unquote
import re

from fastapi.testclient import TestClient
from zoneinfo import ZoneInfo

from app.db import init_db
from app.main import app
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
        "/guest/login",
        data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/guest/bookings"},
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
    page = client.get("/book/alex", params={"date": day, "tz": "America/New_York"})
    start = _slot_starts(page.text)[0]
    booked = client.post(
        "/book/alex",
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
        taken = client.get("/book/alex", params={"date": day, "tz": "America/New_York"})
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
        guest_list = client.get("/guest/bookings")
        assert "Cancelled by host. Reason: Schedule conflict" in guest_list.text
        open_again = client.get("/book/alex", params={"date": day, "tz": "America/New_York"})
        assert start in _slot_starts(open_again.text)

        again = client.post(
            "/book/alex",
            data={"guest_timezone": "America/New_York", "start": start},
            follow_redirects=False,
        )
        assert again.status_code == 303


def test_guest_can_cancel_their_own_meeting(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        day, start = _book(client)
        listing = client.get("/guest/bookings")
        assert "Sam Patel" in listing.text
        assert 'href="/book/alex">Book a meeting</a>' in listing.text
        assert 'href="/guest/bookings">Your bookings</a>' not in listing.text
        assert "Add to Google Calendar" in listing.text
        assert "accounts.google.com/ServiceLogin" in listing.text
        assert "calendar.google.com%2Fcalendar%2Frender" in listing.text
        booking_id = re.search(r"/guest/bookings/(\d+)/cancel", listing.text)
        assert booking_id is not None

        cancelled = client.post(
            f"/guest/bookings/{booking_id.group(1)}/cancel",
            data={"reason": "custom", "custom_reason": "Feeling unwell"},
            follow_redirects=True,
        )
        assert cancelled.status_code == 200
        assert "You have no upcoming bookings." in cancelled.text
        assert "Cancelled by guest. Reason: Feeling unwell" in cancelled.text

        _login_host(client)
        dashboard = client.get("/host/alex")
        assert "Cancelled by guest. Reason: Feeling unwell" in dashboard.text
        _login_guest(client)

        open_again = client.get("/book/alex", params={"date": day, "tz": "America/New_York"})
        assert start in _slot_starts(open_again.text)


def test_signing_in_as_host_ends_the_guest_session(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        guest_page = client.get("/guest/bookings")
        assert guest_page.status_code == 200

        _login_host(client)
        host_page = client.get("/host/alex")
        assert host_page.status_code == 200
        assert "Save hours" in host_page.text
        assert "Guest sign out" not in host_page.text

        bookings = client.get("/guest/bookings", follow_redirects=False)
        assert bookings.status_code == 303
        assert bookings.headers["location"].startswith("/guest/login")

        book = client.get("/book/alex", follow_redirects=False)
        assert book.status_code == 303
        assert book.headers["location"].startswith("/guest/login")


def test_signing_in_as_guest_ends_the_host_session(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_host(client)
        _login_guest(client)

        host_page = client.get("/host/alex", follow_redirects=False)
        assert host_page.status_code == 303
        assert host_page.headers["location"].startswith("/host/login")

        guest_page = client.get("/guest/bookings")
        assert guest_page.status_code == 200
        assert "Host sign out" not in guest_page.text
        assert "Save hours" not in guest_page.text


def test_guest_can_register_and_book(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        created = client.post(
            "/guest/register",
            data={
                "name": "Riya Shah",
                "email": "riya@example.com",
                "password": "guest-pass-123",
                "next": "/guest/bookings",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303
        day, start = _book(client)
        confirmation = client.get("/guest/bookings")
        assert "Riya Shah" in confirmation.text
        assert "30-minute meeting" in confirmation.text
        taken = client.get("/book/alex", params={"date": day, "tz": "America/New_York"})
        assert start not in _slot_starts(taken.text)
