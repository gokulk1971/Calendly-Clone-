from datetime import datetime, timedelta, timezone
from urllib.parse import unquote
import re

from fastapi.testclient import TestClient
from sqlalchemy import select
from zoneinfo import ZoneInfo

from app.db import init_db, open_session
from app.main import app
from app.models import Booking
from app.seed import GUEST_EMAIL, GUEST_PASSWORD, HOST_EMAIL, HOST_PASSWORD


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'chat.db'}")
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


def _book(client: TestClient) -> int:
    day = _thursday()
    page = client.get("/book/alex/30-minute-meeting", params={"date": day, "tz": "America/New_York"})
    start = _slot_starts(page.text)[0]
    booked = client.post(
        "/book/alex/30-minute-meeting",
        data={"guest_timezone": "America/New_York", "start": start},
        follow_redirects=False,
    )
    assert booked.status_code == 303
    listing = client.get("/client/bookings")
    booking_id = re.search(r"/client/bookings/(\d+)/chat", listing.text)
    assert booking_id is not None
    return int(booking_id.group(1))


def _shift_meeting(booking_id: int, *, starts_in: timedelta, duration: timedelta = timedelta(minutes=30)) -> None:
    start = datetime.now(timezone.utc) + starts_in
    with open_session() as session:
        booking = session.get(Booking, booking_id)
        assert booking is not None
        booking.start_utc = start.replace(microsecond=0)
        booking.end_utc = (start + duration).replace(microsecond=0)
        session.commit()


def test_chat_stays_closed_until_thirty_minutes_before(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        booking_id = _book(client)
        listing = client.get("/client/bookings")
        assert "Chat opens 30 minutes before the meeting." in listing.text
        page = client.get(f"/client/bookings/{booking_id}/chat")
        assert page.status_code == 200
        assert "Chat opens 30 minutes before the meeting" in page.text
        assert 'id="chat-form"' not in page.text
        blocked = client.post(
            f"/client/bookings/{booking_id}/chat",
            data={"body": "Can we switch to Meet?"},
            headers={"Accept": "application/json"},
        )
        assert blocked.status_code == 400
        assert "Chat opens 30 minutes before the meeting" in blocked.json()["error"]
        _shift_meeting(booking_id, starts_in=timedelta(minutes=40))
        still_closed = client.get(f"/client/bookings/{booking_id}/chat")
        assert "Chat opens 30 minutes before the meeting" in still_closed.text
        assert 'id="chat-form"' not in still_closed.text


def test_host_and_client_can_chat_from_thirty_minutes_before_until_the_end(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        booking_id = _book(client)
        _shift_meeting(booking_id, starts_in=timedelta(minutes=20))

        listing = client.get("/client/bookings")
        assert "Open chat" in listing.text
        sent = client.post(
            f"/client/bookings/{booking_id}/chat",
            data={"body": "Can we use Google Meet instead?"},
            headers={"Accept": "application/json"},
        )
        assert sent.status_code == 200
        assert sent.json()["message"]["body"] == "Can we use Google Meet instead?"
        assert sent.json()["message"]["mine"] is True

        _login_host(client)
        dashboard = client.get("/host/alex")
        assert "Open chat" in dashboard.text
        host_page = client.get(f"/host/alex/bookings/{booking_id}/chat")
        assert "Can we use Google Meet instead?" in host_page.text
        reply = client.post(
            f"/host/alex/bookings/{booking_id}/chat",
            data={"body": "Yes, I will send a Meet link."},
            headers={"Accept": "application/json"},
        )
        assert reply.status_code == 200

        poll = client.get(f"/host/alex/bookings/{booking_id}/chat/messages", params={"after": 0})
        assert poll.status_code == 200
        bodies = [item["body"] for item in poll.json()["messages"]]
        assert bodies == ["Can we use Google Meet instead?", "Yes, I will send a Meet link."]
        assert poll.json()["can_send"] is True

        _login_guest(client)
        guest_page = client.get(f"/client/bookings/{booking_id}/chat")
        assert "Yes, I will send a Meet link." in guest_page.text


def test_chat_closes_after_the_meeting_ends(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        booking_id = _book(client)
        _shift_meeting(booking_id, starts_in=timedelta(minutes=-40), duration=timedelta(minutes=30))
        page = client.get(f"/client/bookings/{booking_id}/chat")
        assert "Chat closed when the meeting ended." in page.text
        assert 'id="chat-form"' not in page.text
        blocked = client.post(
            f"/client/bookings/{booking_id}/chat",
            data={"body": "Thanks"},
            headers={"Accept": "application/json"},
        )
        assert blocked.status_code == 400
        listing = client.get("/client/bookings")
        assert "Past meetings" in listing.text
        assert "30-minute meeting with Alex Rivera" in listing.text
        assert "You have no upcoming bookings." in listing.text


def test_in_progress_meeting_stays_on_the_host_page_for_chat(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        booking_id = _book(client)
        _shift_meeting(booking_id, starts_in=timedelta(minutes=-5), duration=timedelta(minutes=30))
        _login_host(client)
        dashboard = client.get("/host/alex")
        assert "Sam Patel" in dashboard.text
        assert "Open chat" in dashboard.text
        page = client.get(f"/host/alex/bookings/{booking_id}/chat")
        assert 'id="chat-form"' in page.text


def test_chat_is_private_to_the_host_and_that_client(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        booking_id = _book(client)
        signed_out = client.get(f"/host/alex/bookings/{booking_id}/chat", follow_redirects=False)
        assert signed_out.status_code == 303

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
        other = client.get(f"/client/bookings/{booking_id}/chat")
        assert other.status_code == 404

        client.post("/client/logout", follow_redirects=False)
        anonymous = client.get(f"/client/bookings/{booking_id}/chat", follow_redirects=False)
        assert anonymous.status_code == 303
        assert anonymous.headers["location"].startswith("/client/login")


def test_cancelled_meeting_cannot_be_used_for_chat(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _login_guest(client)
        booking_id = _book(client)
        _shift_meeting(booking_id, starts_in=timedelta(minutes=5))
        cancelled = client.post(
            f"/client/bookings/{booking_id}/cancel",
            data={"reason": "conflict"},
            follow_redirects=False,
        )
        assert cancelled.status_code == 303
        page = client.get(f"/client/bookings/{booking_id}/chat")
        assert "Chat is closed because this meeting was cancelled." in page.text
        blocked = client.post(
            f"/client/bookings/{booking_id}/chat",
            data={"body": "Hello?"},
            headers={"Accept": "application/json"},
        )
        assert blocked.status_code == 400
