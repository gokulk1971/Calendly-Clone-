"""Booking pages. The host link is /book/alex on a fresh database."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from pathlib import Path
from sqlalchemy.orm import Session

from app.db import get_db, init_db
from app.schedule import (
    FormError,
    SlotUnavailable,
    UnknownHost,
    book_slot,
    event_page,
    format_when,
    open_choices,
    saved_booking,
)
from app.seed import SEED_SLUG

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

GUEST_ZONES = (
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "Europe/London",
    "Europe/Berlin",
    "Asia/Kolkata",
    "Asia/Singapore",
    "Asia/Tokyo",
    "Australia/Sydney",
    "Pacific/Auckland",
    "UTC",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Meeting scheduler", lifespan=lifespan)


@app.get("/")
def home():
    return RedirectResponse(f"/book/{SEED_SLUG}", status_code=302)


@app.get("/book/{slug}")
def book_page(
    request: Request,
    slug: str,
    date_value: str | None = Query(default=None, alias="date"),
    tz: str | None = Query(default=None),
    session: Session = Depends(get_db),
):
    page = event_page(session, slug)
    if page is None:
        raise HTTPException(status_code=404, detail="No scheduling page for that link.")

    zone = _zone_or_400(tz, fallback=page.host_zone)
    guest_date = _date_or_400(date_value, zone)
    today = datetime.now(zone).date()
    choices = open_choices(session, slug, guest_date, str(zone))
    return TEMPLATES.TemplateResponse(
        request,
        "book.html",
        {
            "page": page,
            "guest_date": guest_date.isoformat(),
            "date_heading": _date_heading(guest_date),
            "today": today.isoformat(),
            "tz": str(zone),
            "zones": _zone_options(str(zone)),
            "slots": choices,
            "prev_url": _book_link(slug, guest_date - timedelta(days=1), str(zone)) if guest_date > today else None,
            "next_url": _book_link(slug, guest_date + timedelta(days=1), str(zone)),
        },
    )


@app.get("/book/{slug}/details")
def details_page(
    request: Request,
    slug: str,
    start: str = Query(),
    tz: str = Query(),
    session: Session = Depends(get_db),
):
    page = event_page(session, slug)
    if page is None:
        raise HTTPException(status_code=404, detail="No scheduling page for that link.")
    try:
        start_at = _parse_start(start)
        zone = ZoneInfo(tz)
    except (FormError, ZoneInfoNotFoundError) as exc:
        message = exc.message if isinstance(exc, FormError) else "Choose a valid time zone."
        return _details(request, page, start, tz, None, None, message, 400, show_form=False)

    choices = open_choices(session, slug, start_at.astimezone(zone).date(), str(zone))
    still_open = any(choice.start == start_at.isoformat() for choice in choices or [])
    error = None if still_open else "That time is no longer available."
    return _details(
        request,
        page,
        start_at.isoformat(),
        str(zone),
        format_when(start_at, str(zone)),
        format_when(start_at, page.host_zone),
        error,
        200 if still_open else 409,
        show_form=still_open,
    )


@app.post("/book/{slug}")
def create_booking(
    request: Request,
    slug: str,
    guest_name: str = Form(),
    guest_email: str = Form(),
    guest_timezone: str = Form(),
    start: str = Form(),
    session: Session = Depends(get_db),
):
    page = event_page(session, slug)
    if page is None:
        raise HTTPException(status_code=404, detail="No scheduling page for that link.")

    try:
        start_at = _parse_start(start)
        zone = ZoneInfo(guest_timezone)
    except (FormError, ZoneInfoNotFoundError) as exc:
        message = exc.message if isinstance(exc, FormError) else "Choose a valid time zone."
        return _details(
            request, page, start, guest_timezone, None, None, message, 400, show_form=False
        )

    guest_when = format_when(start_at, str(zone))
    host_when = format_when(start_at, page.host_zone)
    try:
        booking = book_slot(
            session,
            slug,
            guest_name=guest_name,
            guest_email=guest_email,
            guest_timezone=str(zone),
            start=start_at,
        )
    except FormError as exc:
        return _details(
            request,
            page,
            start_at.isoformat(),
            str(zone),
            guest_when,
            host_when,
            exc.message,
            400,
            show_form=True,
            guest_name=guest_name,
            guest_email=guest_email,
        )
    except (SlotUnavailable, UnknownHost):
        return _details(
            request,
            page,
            start_at.isoformat(),
            str(zone),
            guest_when,
            host_when,
            "That time is no longer available.",
            409,
            show_form=False,
        )

    return RedirectResponse(f"/book/{slug}/booked/{booking.id}", status_code=303)


@app.get("/book/{slug}/booked/{booking_id}")
def booked_page(request: Request, slug: str, booking_id: int, session: Session = Depends(get_db)):
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return TEMPLATES.TemplateResponse(request, "booked.html", {"booking": booking})


def _details(
    request,
    page,
    start,
    tz,
    guest_when,
    host_when,
    error,
    status_code,
    *,
    show_form: bool,
    guest_name: str = "",
    guest_email: str = "",
):
    return TEMPLATES.TemplateResponse(
        request,
        "details.html",
        {
            "page": page,
            "start": start,
            "tz": tz,
            "guest_when": guest_when,
            "host_when": host_when,
            "error": error,
            "show_form": show_form,
            "guest_name": guest_name,
            "guest_email": guest_email,
            "back_url": _book_link(page.slug, None, tz),
        },
        status_code=status_code,
    )


def _book_link(slug: str, guest_date: date | None, tz: str) -> str:
    params = {"tz": tz}
    if guest_date is not None:
        params["date"] = guest_date.isoformat()
    return f"/book/{slug}?{urlencode(params)}"


def _zone_or_400(raw: str | None, *, fallback: str) -> ZoneInfo:
    if raw is None or raw == "":
        return ZoneInfo(fallback)
    try:
        return ZoneInfo(raw)
    except ZoneInfoNotFoundError as exc:
        raise HTTPException(status_code=400, detail="Unknown time zone.") from exc


def _date_or_400(raw: str | None, zone: ZoneInfo) -> date:
    if raw is None or raw == "":
        return datetime.now(zone).date()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Use a YYYY-MM-DD date.") from exc


def _parse_start(raw: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise FormError("Choose a time from the list.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise FormError("Choose a time from the list.")
    return parsed.astimezone(ZoneInfo("UTC")).replace(microsecond=0)


def _date_heading(value: date) -> str:
    return f"{value.strftime('%A, %B')} {value.day}, {value.year}"


def _zone_options(selected: str) -> list[str]:
    if selected in GUEST_ZONES:
        return list(GUEST_ZONES)
    return [selected, *GUEST_ZONES]
