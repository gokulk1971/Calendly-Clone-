from datetime import datetime, timedelta
from urllib.parse import unquote
import re

from fastapi.testclient import TestClient
from zoneinfo import ZoneInfo

from app.db import init_db
from app.main import app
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
        "host_name": "Alex Rivera",
        "host_timezone": "America/New_York",
        "title": "30-minute meeting",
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
        assert 'name="duration_minutes"' not in empty.text
        assert 'href="/host/alex">Host</a>' not in empty.text
        assert 'href="/host/alex">Alex Rivera</a>' not in empty.text

        day = _future_weekday(3)
        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        page = client.get("/book/alex", params={"date": day, "tz": "America/New_York"})
        start = _slot_starts(page.text)[0]
        booked = client.post(
            "/book/alex",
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
        assert 'href="/host/alex">Alex Rivera</a>' in home.text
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
        form["title"] = "Intro call"

        saved = client.post("/host/alex", data=form, follow_redirects=False)
        assert saved.status_code == 303
        assert saved.headers["location"] == "/host/alex?saved=1"
        page = client.get(saved.headers["location"])
        assert "Saved." in page.text
        assert "Intro call" in page.text

        guest = client.post(
            "/client/login",
            data={"email": GUEST_EMAIL, "password": GUEST_PASSWORD, "next": "/book/alex"},
            follow_redirects=False,
        )
        assert guest.status_code == 303
        wednesday = _future_weekday(2)
        thursday = _future_weekday(3)
        open_day = client.get(
            "/book/alex",
            params={"date": wednesday, "tz": "America/New_York", "duration": "60", "location": "meet"},
        )
        closed_day = client.get(
            "/book/alex",
            params={"date": thursday, "tz": "America/New_York", "duration": "60", "location": "meet"},
        )
        assert len(_slot_starts(open_day.text)) == 1
        assert "10:00 AM" in open_day.text
        assert _slot_starts(closed_day.text) == []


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
        still_open = client.get("/book/alex", params={"date": thursday, "tz": "America/New_York"})
        assert "9:00 AM" in still_open.text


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
