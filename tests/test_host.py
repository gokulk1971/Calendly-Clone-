from datetime import datetime, timedelta
from urllib.parse import unquote
import re

from fastapi.testclient import TestClient
from zoneinfo import ZoneInfo

from app.db import init_db
from app.main import app


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'host.db'}")
    init_db()
    return TestClient(app)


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
        "duration_minutes": "30",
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

        day = _future_weekday(3)
        page = client.get("/book/alex", params={"date": day, "tz": "America/New_York"})
        start = _slot_starts(page.text)[0]
        booked = client.post(
            "/book/alex",
            data={
                "guest_name": "Sam Patel",
                "guest_email": "sam@example.com",
                "guest_timezone": "America/New_York",
                "start": start,
            },
            follow_redirects=True,
        )
        assert booked.status_code == 200

        dashboard = client.get("/host/alex")
        assert "Sam Patel" in dashboard.text
        assert "sam@example.com" in dashboard.text
        assert "No upcoming bookings." not in dashboard.text


def test_saving_hours_changes_the_guest_slots(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        form = _hours()
        for weekday in range(7):
            form.pop(f"open_{weekday}", None)
        form["open_2"] = "on"
        form["start_2"] = "10:00"
        form["end_2"] = "11:00"
        form["duration_minutes"] = "60"
        form["title"] = "Intro call"

        saved = client.post("/host/alex", data=form, follow_redirects=False)
        assert saved.status_code == 303
        assert saved.headers["location"] == "/host/alex?saved=1"
        page = client.get(saved.headers["location"])
        assert "Saved." in page.text
        assert "Intro call" in page.text

        wednesday = _future_weekday(2)
        thursday = _future_weekday(3)
        open_day = client.get("/book/alex", params={"date": wednesday, "tz": "America/New_York"})
        closed_day = client.get("/book/alex", params={"date": thursday, "tz": "America/New_York"})
        assert len(_slot_starts(open_day.text)) == 1
        assert "10:00 AM" in open_day.text
        assert _slot_starts(closed_day.text) == []


def test_hours_that_end_before_they_start_are_rejected(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        form = _hours(end_0="08:00")
        rejected = client.post("/host/alex", data=form)
        assert rejected.status_code == 400
        assert "Monday must end after it starts." in rejected.text

        thursday = _future_weekday(3)
        still_open = client.get("/book/alex", params={"date": thursday, "tz": "America/New_York"})
        assert "9:00 AM" in still_open.text


def test_unknown_host_dashboard_is_not_found(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        assert client.get("/host/missing").status_code == 404
