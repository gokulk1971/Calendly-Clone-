"""Booking pages. Host and client pages require a signed-in session."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import clear_session, read_session, safe_next, set_session, verify_password, hash_password
from app.chat import (
    chat_room,
    list_messages,
    load_booking_for_chat,
    message_payload,
    send_message,
)
from app.db import get_db, init_db, session_factory
from app.models import Booking, Guest, User
from app.schedule import (
    DayHours,
    FormError,
    HostPage,
    SlotUnavailable,
    UnknownHost,
    add_date_block,
    book_slot,
    cancel_booking,
    create_event,
    create_host,
    remove_date_block,
    remove_event,
    event_page,
    host_events,
    format_when,
    CANCEL_CHOICES,
    DEFAULT_DURATION,
    DEFAULT_LOCATION,
    DURATION_CHOICES,
    LOCATION_CHOICES,
    add_contact,
    guest_bookings,
    guest_cancelled_bookings,
    guest_contacts,
    guest_past_bookings,
    host_calendar_url,
    host_page,
    open_choices,
    parse_location,
    reschedule_booking,
    resolve_cancel_reason,
    save_host,
    save_meeting_link,
    saved_booking,
)
from app.seed import GUEST_EMAIL, GUEST_PASSWORD, HOST_EMAIL, HOST_PASSWORD, SEED_SLUG, seeded_slug

def _nav_context(request: Request) -> dict:
    """Pick the header from the URL, so a host tab and a client tab never mix."""

    parts = request.url.path.rstrip("/").split("/")
    area = parts[1] if len(parts) > 1 else ""
    nav = {
        "nav_host": None,
        "nav_guest": None,
        "nav_on_host_page": len(parts) == 3 and area == "host" and parts[2] not in {"login", "register"},
    }
    session = session_factory()()
    try:
        if area == "host":
            nav["nav_host"] = _host(request, session)
        elif area in {"client", "book"}:
            nav["nav_guest"] = _guest(request, session)
        return nav
    finally:
        session.close()


TEMPLATES = Jinja2Templates(
    directory=str(Path(__file__).parent / "templates"),
    context_processors=[_nav_context],
)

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


app = FastAPI(title="TimeKnot", lifespan=lifespan)


@app.middleware("http")
async def redirect_renamed_seed_host(request: Request, call_next):
    path = request.url.path
    current = _current_seed_slug()
    if current != SEED_SLUG:
        for prefix in ("/book", "/host"):
            old = f"{prefix}/{SEED_SLUG}"
            if path == old or path.startswith(f"{old}/"):
                target = f"{prefix}/{current}{path[len(old):]}"
                if request.url.query:
                    target = f"{target}?{request.url.query}"
                return RedirectResponse(target, status_code=307)
    return await call_next(request)


@app.get("/")
def home(request: Request):
    return TEMPLATES.TemplateResponse(request, "home.html")


@app.get("/book/{slug}")
def book_events_page(request: Request, slug: str, session: Session = Depends(get_db)):
    loaded = host_events(session, slug)
    if loaded is None:
        raise HTTPException(status_code=404, detail="No scheduling page for that link.")
    if _guest(request, session) is None:
        nxt = request.url.path
        if request.url.query:
            nxt = f"{nxt}?{request.url.query}"
        return RedirectResponse(f"/client/login?{urlencode({'next': nxt})}", status_code=303)
    user, events = loaded
    return TEMPLATES.TemplateResponse(
        request,
        "events.html",
        {"host_name": user.name, "slug": user.slug, "events": events},
    )


@app.get("/book/{slug}/{event_slug}")
def book_page(
    request: Request,
    slug: str,
    event_slug: str,
    date_value: str | None = Query(default=None, alias="date"),
    tz: str | None = Query(default=None),
    location: str | None = Query(default=None),
    session: Session = Depends(get_db),
):
    page = event_page(session, slug, event_slug)
    if page is None:
        raise HTTPException(status_code=404, detail="No scheduling page for that link.")
    if _guest(request, session) is None:
        nxt = request.url.path
        if request.url.query:
            nxt = f"{nxt}?{request.url.query}"
        return RedirectResponse(f"/client/login?{urlencode({'next': nxt})}", status_code=303)

    zone = _zone_or_400(tz, fallback=page.host_zone)
    guest_date = _date_or_400(date_value, zone)
    today = datetime.now(zone).date()
    try:
        place = parse_location(location or DEFAULT_LOCATION)
    except FormError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    choices = open_choices(session, slug, guest_date, str(zone), event_slug=event_slug)
    return TEMPLATES.TemplateResponse(
        request,
        "book.html",
        {
            "page": page,
            "guest": _guest(request, session),
            "guest_date": guest_date.isoformat(),
            "date_heading": _date_heading(guest_date),
            "today": today.isoformat(),
            "tz": str(zone),
            "zones": _zone_options(str(zone)),
            "location": place,
            "locations": LOCATION_CHOICES,
            "slots": choices,
            "prev_url": _book_link(slug, event_slug, guest_date - timedelta(days=1), str(zone), place) if guest_date > today else None,
            "next_url": _book_link(slug, event_slug, guest_date + timedelta(days=1), str(zone), place),
        },
    )


@app.get("/book/{slug}/{event_slug}/details")
def details_page(
    request: Request,
    slug: str,
    event_slug: str,
    start: str = Query(),
    tz: str = Query(),
    location: str | None = Query(default=None),
    session: Session = Depends(get_db),
):
    page = event_page(session, slug, event_slug)
    if page is None:
        raise HTTPException(status_code=404, detail="No scheduling page for that link.")
    guest = _guest(request, session)
    if guest is None:
        nxt = f"/book/{slug}/{event_slug}/details?{urlencode({'start': start, 'tz': tz, 'location': location or DEFAULT_LOCATION})}"
        return RedirectResponse(f"/client/login?{urlencode({'next': nxt})}", status_code=303)
    try:
        start_at = _parse_start(start)
        zone = ZoneInfo(tz)
        place = parse_location(location or DEFAULT_LOCATION)
    except (FormError, ZoneInfoNotFoundError) as exc:
        message = exc.message if isinstance(exc, FormError) else "Choose a valid time zone."
        return _details(
            request, page, guest, start, tz, None, None, message, 400, show_form=False,
            duration=page.duration_minutes, location=DEFAULT_LOCATION,
        )

    choices = open_choices(
        session, slug, start_at.astimezone(zone).date(), str(zone), event_slug=event_slug
    )
    still_open = any(choice.start == start_at.isoformat() for choice in choices or [])
    error = None if still_open else "That time is no longer available."
    return _details(
        request,
        page,
        guest,
        start_at.isoformat(),
        str(zone),
        format_when(start_at, str(zone)),
        format_when(start_at, page.host_zone),
        error,
        200 if still_open else 409,
        show_form=still_open,
        duration=page.duration_minutes,
        location=place,
    )


@app.post("/book/{slug}/{event_slug}")
def create_booking(
    request: Request,
    slug: str,
    event_slug: str,
    guest_timezone: str = Form(),
    start: str = Form(),
    location: str = Form(default=DEFAULT_LOCATION),
    session: Session = Depends(get_db),
):
    page = event_page(session, slug, event_slug)
    if page is None:
        raise HTTPException(status_code=404, detail="No scheduling page for that link.")
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login", status_code=303)

    try:
        start_at = _parse_start(start)
        zone = ZoneInfo(guest_timezone)
        place = parse_location(location)
    except (FormError, ZoneInfoNotFoundError) as exc:
        message = exc.message if isinstance(exc, FormError) else "Choose a valid time zone."
        return _details(
            request, page, guest, start, guest_timezone, None, None, message, 400, show_form=False,
            duration=page.duration_minutes, location=DEFAULT_LOCATION,
        )

    guest_when = format_when(start_at, str(zone))
    host_when = format_when(start_at, page.host_zone)
    try:
        booking = book_slot(
            session,
            slug,
            guest=guest,
            guest_timezone=str(zone),
            start=start_at,
            location=place,
            event_slug=event_slug,
        )
    except FormError as exc:
        return _details(
            request,
            page,
            guest,
            start_at.isoformat(),
            str(zone),
            guest_when,
            host_when,
            exc.message,
            400,
            show_form=True,
            duration=page.duration_minutes,
            location=place,
        )
    except (SlotUnavailable, UnknownHost):
        return _details(
            request,
            page,
            guest,
            start_at.isoformat(),
            str(zone),
            guest_when,
            host_when,
            "That time is no longer available.",
            409,
            show_form=False,
            duration=page.duration_minutes,
            location=place,
        )

    return RedirectResponse(f"/book/{slug}/booked/{booking.id}", status_code=303)


@app.get("/host/login")
def host_login_page(request: Request, next: str | None = Query(default=None), session: Session = Depends(get_db)):
    host = _host(request, session)
    if host is not None:
        return RedirectResponse(f"/host/{host.slug}", status_code=303)
    return TEMPLATES.TemplateResponse(
        request,
        "login.html",
        {
            "role": "host",
            "title": "Host login",
            "action": "/host/login",
            "next": safe_next(next, f"/host/{_current_seed_slug()}"),
            "error": None,
            "email": HOST_EMAIL,
            "hint": f"Seeded host: {HOST_EMAIL} / {HOST_PASSWORD}",
            "register_url": "/host/register",
        },
    )


@app.post("/host/login")
def host_login(
    request: Request,
    email: str = Form(),
    password: str = Form(),
    next: str = Form(default=""),
    session: Session = Depends(get_db),
):
    host = session.scalar(select(User).where(User.email == email.strip().lower()))
    destination = safe_next(next, f"/host/{_current_seed_slug()}")
    if host is None or not verify_password(password, host.password_hash):
        return TEMPLATES.TemplateResponse(
            request,
            "login.html",
            {
                "role": "host",
                "title": "Host login",
                "action": "/host/login",
                "next": destination,
                "error": "Email or password is wrong.",
                "email": email,
                "hint": f"Seeded host: {HOST_EMAIL} / {HOST_PASSWORD}",
                "register_url": "/host/register",
            },
            status_code=401,
        )
    response = RedirectResponse(destination if destination.startswith("/host/") else f"/host/{host.slug}", status_code=303)
    set_session(response, "host", host.id)
    return response


@app.get("/host/register")
def host_register_page(request: Request, next: str | None = Query(default=None)):
    return TEMPLATES.TemplateResponse(
        request,
        "host_register.html",
        {
            "next": safe_next(next, ""),
            "error": None,
            "name": "",
            "email": "",
            "timezone": "Asia/Kolkata",
            "zones": list(GUEST_ZONES),
        },
    )


@app.post("/host/register")
def host_register(
    request: Request,
    name: str = Form(),
    email: str = Form(),
    password: str = Form(),
    timezone_name: str = Form(alias="host_timezone"),
    next: str = Form(default=""),
    session: Session = Depends(get_db),
):
    destination = safe_next(next, "")
    try:
        host = create_host(
            session,
            name=name,
            email=email,
            password=password,
            timezone_name=timezone_name,
        )
    except FormError as exc:
        return TEMPLATES.TemplateResponse(
            request,
            "host_register.html",
            {
                "next": destination,
                "error": exc.message,
                "name": name,
                "email": email,
                "timezone": timezone_name,
                "zones": _zone_options(timezone_name),
            },
            status_code=400,
        )
    target = destination if destination.startswith("/host/") else f"/host/{host.slug}"
    response = RedirectResponse(target, status_code=303)
    set_session(response, "host", host.id)
    return response


@app.post("/host/logout")
def host_logout():
    response = RedirectResponse("/host/login", status_code=303)
    clear_session(response, "host")
    return response


@app.get("/host/{slug}")
def host_dashboard(
    request: Request,
    slug: str,
    saved: str | None = Query(default=None),
    event: str | None = Query(default=None),
    session: Session = Depends(get_db),
):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    page = host_page(session, slug, event_slug=event)
    if page is None:
        raise HTTPException(status_code=404, detail="No host for that link.")
    return _host_response(request, page, saved == "1", None)


@app.post("/host/{slug}")
async def save_host_page(request: Request, slug: str, session: Session = Depends(get_db)):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    form = await request.form()
    event_slug = str(form.get("event_slug") or "")
    current = host_page(session, slug, event_slug=event_slug or None)
    if current is None:
        raise HTTPException(status_code=404, detail="No host for that link.")

    try:
        page = save_host(
            session,
            slug,
            name=str(form.get("host_name") or current.name),
            timezone_name=str(form.get("host_timezone") or ""),
            title=str(form.get("title") or current.title),
            duration_minutes=str(form.get("duration_minutes") or current.duration_minutes),
            days=_day_hours(form),
            event_slug=event_slug or current.event_slug,
        )
    except FormError as exc:
        draft = _draft_page(current, form)
        return _host_response(request, draft, False, exc.message, status_code=400)
    except UnknownHost as exc:
        raise HTTPException(status_code=404, detail="No host for that link.") from exc

    return RedirectResponse(f"/host/{page.slug}?saved=1&event={page.event_slug}", status_code=303)


@app.post("/host/{slug}/events")
async def add_host_event(request: Request, slug: str, session: Session = Depends(get_db)):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    form = await request.form()
    try:
        event = create_event(
            session,
            slug,
            title=str(form.get("title") or ""),
            duration_minutes=str(form.get("duration_minutes") or DEFAULT_DURATION),
        )
    except FormError as exc:
        page = host_page(session, slug)
        if page is None:
            raise HTTPException(status_code=404, detail="No host for that link.") from exc
        return _host_response(request, page, False, exc.message, status_code=400)
    except UnknownHost as exc:
        raise HTTPException(status_code=404, detail="No host for that link.") from exc
    return RedirectResponse(f"/host/{slug}?event={event.slug}", status_code=303)


@app.post("/host/{slug}/events/{event_slug}/remove")
def remove_host_event(request: Request, slug: str, event_slug: str, session: Session = Depends(get_db)):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    try:
        page = remove_event(session, slug, event_slug)
    except FormError as exc:
        current = host_page(session, slug)
        if current is None:
            raise HTTPException(status_code=404, detail="No host for that link.") from exc
        return _host_response(request, current, False, exc.message, status_code=400)
    except UnknownHost as exc:
        raise HTTPException(status_code=404, detail="No host for that link.") from exc
    target = f"/host/{slug}"
    if page.event_slug:
        target = f"{target}?event={page.event_slug}"
    return RedirectResponse(target, status_code=303)


@app.post("/host/{slug}/blocks")
async def add_host_block(request: Request, slug: str, session: Session = Depends(get_db)):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    form = await request.form()
    current = host_page(session, slug, event_slug=str(form.get("event_slug") or "") or None)
    if current is None:
        raise HTTPException(status_code=404, detail="No host for that link.")
    try:
        page = add_date_block(
            session,
            slug,
            day_value=str(form.get("block_date") or ""),
            start=str(form.get("block_start") or ""),
            end=str(form.get("block_end") or ""),
        )
    except FormError as exc:
        return _host_response(request, current, False, None, status_code=400, block_error=exc.message)
    except UnknownHost as exc:
        raise HTTPException(status_code=404, detail="No host for that link.") from exc
    target = f"/host/{slug}?saved=1"
    if page.event_slug:
        target = f"{target}&event={page.event_slug}"
    return RedirectResponse(target, status_code=303)


@app.post("/host/{slug}/blocks/{block_id}/remove")
def remove_host_block(request: Request, slug: str, block_id: int, session: Session = Depends(get_db)):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    try:
        page = remove_date_block(session, slug, block_id)
    except FormError as exc:
        current = host_page(session, slug)
        if current is None:
            raise HTTPException(status_code=404, detail="No host for that link.") from exc
        return _host_response(request, current, False, None, status_code=400, block_error=exc.message)
    except UnknownHost as exc:
        raise HTTPException(status_code=404, detail="No host for that link.") from exc
    target = f"/host/{slug}"
    if page.event_slug:
        target = f"{target}?event={page.event_slug}"
    return RedirectResponse(target, status_code=303)


@app.get("/host/{slug}/bookings/{booking_id}/cancel")
def host_cancel_page(request: Request, slug: str, booking_id: int, session: Session = Depends(get_db)):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if booking.cancelled:
        return RedirectResponse(f"/host/{slug}", status_code=303)
    return _cancel_form(
        request,
        action=f"/host/{slug}/bookings/{booking_id}/cancel",
        back_url=f"/host/{slug}",
        title=f"{booking.title} with {booking.guest_name}",
        when=booking.host_when,
    )


@app.post("/host/{slug}/bookings/{booking_id}/cancel")
def host_cancel(
    request: Request,
    slug: str,
    booking_id: int,
    reason: str = Form(default=""),
    custom_reason: str = Form(default=""),
    session: Session = Depends(get_db),
):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    try:
        cancel_booking(
            session,
            booking_id,
            host_slug=slug,
            reason=resolve_cancel_reason(reason, custom_reason),
        )
    except FormError as exc:
        return _cancel_form(
            request,
            action=f"/host/{slug}/bookings/{booking_id}/cancel",
            back_url=f"/host/{slug}",
            title=f"{booking.title} with {booking.guest_name}",
            when=booking.host_when,
            error=exc.message,
            choice=reason,
            custom_reason=custom_reason,
            status_code=400,
        )
    return RedirectResponse(f"/host/{slug}", status_code=303)


@app.post("/host/{slug}/bookings/{booking_id}/link")
def host_save_link(
    request: Request,
    slug: str,
    booking_id: int,
    meeting_link: str = Form(default=""),
    session: Session = Depends(get_db),
):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    try:
        save_meeting_link(session, booking_id, host_slug=slug, link=meeting_link)
    except FormError as exc:
        page = host_page(session, slug)
        if page is None:
            raise HTTPException(status_code=404, detail="No host for that link.") from exc
        return _host_response(request, page, False, exc.message, status_code=400)
    return RedirectResponse(f"/host/{slug}", status_code=303)


@app.get("/host/{slug}/bookings/{booking_id}/chat")
def host_chat_page(request: Request, slug: str, booking_id: int, session: Session = Depends(get_db)):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    booking = load_booking_for_chat(session, booking_id, host_slug=slug)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _chat_response(
        request,
        session,
        booking,
        role="host",
        back_url=f"/host/{slug}",
        send_url=f"/host/{slug}/bookings/{booking_id}/chat",
        poll_url=f"/host/{slug}/bookings/{booking_id}/chat/messages",
    )


@app.get("/host/{slug}/bookings/{booking_id}/chat/messages")
def host_chat_messages(
    request: Request,
    slug: str,
    booking_id: int,
    after: int = Query(default=0),
    session: Session = Depends(get_db),
):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return JSONResponse({"error": "Sign in as the host."}, status_code=401)
    booking = load_booking_for_chat(session, booking_id, host_slug=slug)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _chat_poll(session, booking, role="host", after=after)


@app.post("/host/{slug}/bookings/{booking_id}/chat")
def host_chat_send(
    request: Request,
    slug: str,
    booking_id: int,
    body: str = Form(default=""),
    session: Session = Depends(get_db),
):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    booking = load_booking_for_chat(session, booking_id, host_slug=slug)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _chat_send(
        request,
        session,
        booking,
        role="host",
        body=body,
        back_url=f"/host/{slug}",
        send_url=f"/host/{slug}/bookings/{booking_id}/chat",
        poll_url=f"/host/{slug}/bookings/{booking_id}/chat/messages",
        chat_url=f"/host/{slug}/bookings/{booking_id}/chat",
    )


@app.get("/host/{slug}/bookings/{booking_id}/calendar")
def host_calendar_page(request: Request, slug: str, booking_id: int, session: Session = Depends(get_db)):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    booking = saved_booking(session, slug, booking_id)
    calendar_url = host_calendar_url(session, slug, booking_id)
    if booking is None or calendar_url is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _calendar_page(
        request,
        heading="Host Google Calendar",
        title=f"{booking.title} with {booking.guest_name}",
        when=booking.host_when,
        message="Sign in with the Google account for this host. This calendar login is separate from the client calendar.",
        calendar_url=calendar_url,
        back_url=f"/host/{slug}",
    )


@app.get("/host/{slug}/bookings/{booking_id}/reschedule")
def host_reschedule_page(
    request: Request,
    slug: str,
    booking_id: int,
    date_value: str | None = Query(default=None, alias="date"),
    tz: str | None = Query(default=None),
    session: Session = Depends(get_db),
):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if booking.cancelled:
        return RedirectResponse(f"/host/{slug}", status_code=303)
    return _reschedule_page(
        request,
        session,
        booking,
        date_value=date_value,
        tz=tz or booking.host_zone,
        form_action=f"/host/{slug}/bookings/{booking_id}/reschedule",
        confirm_base=f"/host/{slug}/bookings/{booking_id}/reschedule/details",
        back_url=f"/host/{slug}",
        title=f"{booking.title} with {booking.guest_name}",
        current_when=booking.host_when,
    )


@app.get("/host/{slug}/bookings/{booking_id}/reschedule/details")
def host_reschedule_details(
    request: Request,
    slug: str,
    booking_id: int,
    start: str = Query(),
    tz: str = Query(),
    session: Session = Depends(get_db),
):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if booking.cancelled:
        return RedirectResponse(f"/host/{slug}", status_code=303)
    return _reschedule_confirm(
        request,
        session,
        booking,
        start=start,
        tz=tz,
        action=f"/host/{slug}/bookings/{booking_id}/reschedule",
        back_url=f"/host/{slug}/bookings/{booking_id}/reschedule?{urlencode({'tz': tz})}",
        title=f"{booking.title} with {booking.guest_name}",
        current_when=booking.host_when,
    )


@app.post("/host/{slug}/bookings/{booking_id}/reschedule")
def host_reschedule(
    request: Request,
    slug: str,
    booking_id: int,
    start: str = Form(),
    tz: str = Form(),
    session: Session = Depends(get_db),
):
    gate = _host_gate(request, session, slug)
    if gate is not None:
        return gate
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    try:
        start_at = _parse_start(start)
        reschedule_booking(session, booking_id, start=start_at, host_slug=slug)
    except (FormError, SlotUnavailable) as exc:
        message = exc.message if isinstance(exc, FormError) else "That time is no longer available."
        return _reschedule_confirm(
            request,
            session,
            booking,
            start=start,
            tz=tz,
            action=f"/host/{slug}/bookings/{booking_id}/reschedule",
            back_url=f"/host/{slug}/bookings/{booking_id}/reschedule?{urlencode({'tz': tz})}",
            title=f"{booking.title} with {booking.guest_name}",
            current_when=booking.host_when,
            error=message,
            status_code=409 if isinstance(exc, SlotUnavailable) else 400,
        )
    return RedirectResponse(f"/host/{slug}", status_code=303)


@app.get("/client/login")
def guest_login_page(request: Request, next: str | None = Query(default=None), session: Session = Depends(get_db)):
    if _guest(request, session) is not None:
        return RedirectResponse(safe_next(next, "/client/bookings"), status_code=303)
    return TEMPLATES.TemplateResponse(
        request,
        "login.html",
        {
            "role": "guest",
            "title": "Client login",
            "action": "/client/login",
            "next": safe_next(next, "/client/bookings"),
            "error": None,
            "email": "",
            "hint": f"Seeded client: {GUEST_EMAIL} / {GUEST_PASSWORD}",
            "register_url": f"/client/register?{urlencode({'next': safe_next(next, '/client/bookings')})}",
        },
    )


@app.post("/client/login")
def guest_login(
    request: Request,
    email: str = Form(),
    password: str = Form(),
    next: str = Form(default=""),
    session: Session = Depends(get_db),
):
    guest = session.scalar(select(Guest).where(Guest.email == email.strip().lower()))
    destination = safe_next(next, "/client/bookings")
    if guest is None or not verify_password(password, guest.password_hash):
        return TEMPLATES.TemplateResponse(
            request,
            "login.html",
            {
                "role": "guest",
                "title": "Client login",
                "action": "/client/login",
                "next": destination,
                "error": "Email or password is wrong.",
                "email": email,
                "hint": f"Seeded client: {GUEST_EMAIL} / {GUEST_PASSWORD}",
                "register_url": f"/client/register?{urlencode({'next': destination})}",
            },
            status_code=401,
        )
    response = RedirectResponse(destination, status_code=303)
    set_session(response, "guest", guest.id)
    return response


@app.get("/client/register")
def guest_register_page(request: Request, next: str | None = Query(default=None)):
    return TEMPLATES.TemplateResponse(
        request,
        "register.html",
        {"next": safe_next(next, "/client/bookings"), "error": None, "name": "", "email": ""},
    )


@app.post("/client/register")
def guest_register(
    request: Request,
    name: str = Form(),
    email: str = Form(),
    password: str = Form(),
    next: str = Form(default=""),
    session: Session = Depends(get_db),
):
    destination = safe_next(next, "/client/bookings")
    cleaned_name = " ".join(name.split())
    cleaned_email = email.strip().lower()
    error = None
    if not cleaned_name or len(cleaned_name) > 120:
        error = "Enter your name."
    elif "@" not in cleaned_email or "." not in cleaned_email or len(cleaned_email) > 200:
        error = "Enter a valid email address."
    elif len(password) < 8:
        error = "Use a password of at least 8 characters."
    elif session.scalar(select(Guest).where(Guest.email == cleaned_email)) is not None:
        error = "That email already has an account."
    if error:
        return TEMPLATES.TemplateResponse(
            request,
            "register.html",
            {"next": destination, "error": error, "name": name, "email": email},
            status_code=400,
        )
    guest = Guest(name=cleaned_name, email=cleaned_email, password_hash=hash_password(password))
    session.add(guest)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        return TEMPLATES.TemplateResponse(
            request,
            "register.html",
            {"next": destination, "error": "That email already has an account.", "name": name, "email": email},
            status_code=400,
        )
    response = RedirectResponse(destination, status_code=303)
    set_session(response, "guest", guest.id)
    return response


@app.post("/client/logout")
def guest_logout():
    response = RedirectResponse("/", status_code=303)
    clear_session(response, "guest")
    return response


@app.get("/client/bookings")
def guest_booking_list(request: Request, session: Session = Depends(get_db)):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/bookings", status_code=303)
    return TEMPLATES.TemplateResponse(
        request,
        "client_bookings.html",
        {
            "guest": guest,
            "bookings": guest_bookings(session, guest),
            "past": guest_past_bookings(session, guest),
            "cancelled": guest_cancelled_bookings(session, guest),
            "error": None,
        },
    )


@app.get("/client/contacts")
def guest_contacts_page(request: Request, session: Session = Depends(get_db)):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/contacts", status_code=303)
    return _contacts_response(request, session, guest)


@app.post("/client/contacts")
def save_guest_contact(
    request: Request,
    name: str = Form(),
    email: str = Form(),
    phone: str = Form(),
    job: str = Form(),
    company: str = Form(),
    linkedin: str = Form(default=""),
    timezone_name: str = Form(alias="timezone"),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/contacts", status_code=303)
    try:
        add_contact(
            session,
            guest,
            name=name,
            email=email,
            phone=phone,
            job=job,
            company=company,
            linkedin=linkedin,
            timezone_name=timezone_name,
        )
    except FormError as exc:
        return _contacts_response(
            request,
            session,
            guest,
            error=exc.message,
            name=name,
            email=email,
            phone=phone,
            job=job,
            company=company,
            linkedin=linkedin,
            timezone_name=timezone_name,
            status_code=400,
        )
    return RedirectResponse("/client/contacts?saved=1", status_code=303)


@app.get("/client/bookings/{booking_id}/cancel")
def guest_cancel_page(request: Request, booking_id: int, session: Session = Depends(get_db)):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/bookings", status_code=303)
    booking = _guest_booking(session, guest, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if booking.cancelled:
        return RedirectResponse("/client/bookings", status_code=303)
    return _cancel_form(
        request,
        action=f"/client/bookings/{booking_id}/cancel",
        back_url="/client/bookings",
        title=f"{booking.title} with {booking.host_name}",
        when=booking.guest_when,
    )


@app.post("/client/bookings/{booking_id}/cancel")
def guest_cancel(
    request: Request,
    booking_id: int,
    reason: str = Form(default=""),
    custom_reason: str = Form(default=""),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/bookings", status_code=303)
    booking = _guest_booking(session, guest, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    try:
        cancel_booking(
            session,
            booking_id,
            guest=guest,
            reason=resolve_cancel_reason(reason, custom_reason),
        )
    except FormError as exc:
        return _cancel_form(
            request,
            action=f"/client/bookings/{booking_id}/cancel",
            back_url="/client/bookings",
            title=f"{booking.title} with {booking.host_name}",
            when=booking.guest_when,
            error=exc.message,
            choice=reason,
            custom_reason=custom_reason,
            status_code=400,
        )
    return RedirectResponse("/client/bookings", status_code=303)


@app.get("/client/bookings/{booking_id}/chat")
def client_chat_page(request: Request, booking_id: int, session: Session = Depends(get_db)):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse(
            f"/client/login?{urlencode({'next': f'/client/bookings/{booking_id}/chat'})}",
            status_code=303,
        )
    booking = load_booking_for_chat(session, booking_id, guest=guest)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _chat_response(
        request,
        session,
        booking,
        role="client",
        back_url="/client/bookings",
        send_url=f"/client/bookings/{booking_id}/chat",
        poll_url=f"/client/bookings/{booking_id}/chat/messages",
    )


@app.get("/client/bookings/{booking_id}/chat/messages")
def client_chat_messages(
    request: Request,
    booking_id: int,
    after: int = Query(default=0),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return JSONResponse({"error": "Sign in as the client."}, status_code=401)
    booking = load_booking_for_chat(session, booking_id, guest=guest)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _chat_poll(session, booking, role="client", after=after)


@app.post("/client/bookings/{booking_id}/chat")
def client_chat_send(
    request: Request,
    booking_id: int,
    body: str = Form(default=""),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/bookings", status_code=303)
    booking = load_booking_for_chat(session, booking_id, guest=guest)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _chat_send(
        request,
        session,
        booking,
        role="client",
        body=body,
        back_url="/client/bookings",
        send_url=f"/client/bookings/{booking_id}/chat",
        poll_url=f"/client/bookings/{booking_id}/chat/messages",
        chat_url=f"/client/bookings/{booking_id}/chat",
    )


@app.get("/client/bookings/{booking_id}/calendar")
def client_calendar_page(request: Request, booking_id: int, session: Session = Depends(get_db)):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/bookings", status_code=303)
    booking = _guest_booking(session, guest, booking_id)
    if booking is None or booking.cancelled:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _calendar_page(
        request,
        heading="Client Google Calendar",
        title=f"{booking.title} with {booking.host_name}",
        when=booking.guest_when,
        message="Sign in with the Google account for this client. This calendar login is separate from the host calendar.",
        calendar_url=booking.calendar_url,
        back_url="/client/bookings",
    )


@app.get("/client/bookings/{booking_id}/reschedule")
def client_reschedule_page(
    request: Request,
    booking_id: int,
    date_value: str | None = Query(default=None, alias="date"),
    tz: str | None = Query(default=None),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/bookings", status_code=303)
    booking = _guest_booking(session, guest, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if booking.cancelled:
        return RedirectResponse("/client/bookings", status_code=303)
    return _reschedule_page(
        request,
        session,
        booking,
        date_value=date_value,
        tz=tz or booking.guest_timezone,
        form_action=f"/client/bookings/{booking_id}/reschedule",
        confirm_base=f"/client/bookings/{booking_id}/reschedule/details",
        back_url="/client/bookings",
        title=f"{booking.title} with {booking.host_name}",
        current_when=booking.guest_when,
    )


@app.get("/client/bookings/{booking_id}/reschedule/details")
def client_reschedule_details(
    request: Request,
    booking_id: int,
    start: str = Query(),
    tz: str = Query(),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/bookings", status_code=303)
    booking = _guest_booking(session, guest, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if booking.cancelled:
        return RedirectResponse("/client/bookings", status_code=303)
    return _reschedule_confirm(
        request,
        session,
        booking,
        start=start,
        tz=tz,
        action=f"/client/bookings/{booking_id}/reschedule",
        back_url=f"/client/bookings/{booking_id}/reschedule?{urlencode({'tz': tz})}",
        title=f"{booking.title} with {booking.host_name}",
        current_when=booking.guest_when,
    )


@app.post("/client/bookings/{booking_id}/reschedule")
def client_reschedule(
    request: Request,
    booking_id: int,
    start: str = Form(),
    tz: str = Form(),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login?next=/client/bookings", status_code=303)
    booking = _guest_booking(session, guest, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    try:
        start_at = _parse_start(start)
        reschedule_booking(
            session,
            booking_id,
            start=start_at,
            guest=guest,
            guest_timezone=tz,
        )
    except (FormError, SlotUnavailable) as exc:
        message = exc.message if isinstance(exc, FormError) else "That time is no longer available."
        return _reschedule_confirm(
            request,
            session,
            booking,
            start=start,
            tz=tz,
            action=f"/client/bookings/{booking_id}/reschedule",
            back_url=f"/client/bookings/{booking_id}/reschedule?{urlencode({'tz': tz})}",
            title=f"{booking.title} with {booking.host_name}",
            current_when=booking.guest_when,
            error=message,
            status_code=409 if isinstance(exc, SlotUnavailable) else 400,
        )
    return RedirectResponse("/client/bookings", status_code=303)


@app.get("/book/{slug}/booked/{booking_id}")
def booked_page(request: Request, slug: str, booking_id: int, session: Session = Depends(get_db)):
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    guest = _guest(request, session)
    can_cancel = (
        guest is not None
        and not booking.cancelled
        and (booking.guest_id == guest.id or booking.guest_email.lower() == guest.email.lower())
    )
    return TEMPLATES.TemplateResponse(
        request,
        "booked.html",
        {"booking": booking, "can_cancel": can_cancel},
    )


@app.get("/book/{slug}/booked/{booking_id}/cancel")
def guest_cancel_from_confirmation_page(
    request: Request,
    slug: str,
    booking_id: int,
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login", status_code=303)
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if booking.cancelled:
        return RedirectResponse(f"/book/{slug}/booked/{booking_id}", status_code=303)
    if not (booking.guest_id == guest.id or booking.guest_email.lower() == guest.email.lower()):
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _cancel_form(
        request,
        action=f"/book/{slug}/booked/{booking_id}/cancel",
        back_url=f"/book/{slug}/booked/{booking_id}",
        title=f"{booking.title} with {booking.host_name}",
        when=booking.guest_when,
    )


@app.post("/book/{slug}/booked/{booking_id}/cancel")
def guest_cancel_from_confirmation(
    request: Request,
    slug: str,
    booking_id: int,
    reason: str = Form(default=""),
    custom_reason: str = Form(default=""),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login", status_code=303)
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    try:
        cancel_booking(
            session,
            booking_id,
            guest=guest,
            reason=resolve_cancel_reason(reason, custom_reason),
        )
    except FormError as exc:
        return _cancel_form(
            request,
            action=f"/book/{slug}/booked/{booking_id}/cancel",
            back_url=f"/book/{slug}/booked/{booking_id}",
            title=f"{booking.title} with {booking.host_name}",
            when=booking.guest_when,
            error=exc.message,
            choice=reason,
            custom_reason=custom_reason,
            status_code=400,
        )
    return RedirectResponse(f"/book/{slug}/booked/{booking_id}", status_code=303)


@app.get("/book/{slug}/booked/{booking_id}/chat")
def client_chat_from_confirmation(
    request: Request,
    slug: str,
    booking_id: int,
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login", status_code=303)
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if not (booking.guest_id == guest.id or booking.guest_email.lower() == guest.email.lower()):
        raise HTTPException(status_code=404, detail="No booking for that link.")
    loaded = load_booking_for_chat(session, booking_id, guest=guest)
    if loaded is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _chat_response(
        request,
        session,
        loaded,
        role="client",
        back_url=f"/book/{slug}/booked/{booking_id}",
        send_url=f"/book/{slug}/booked/{booking_id}/chat",
        poll_url=f"/book/{slug}/booked/{booking_id}/chat/messages",
    )


@app.get("/book/{slug}/booked/{booking_id}/chat/messages")
def client_chat_messages_from_confirmation(
    request: Request,
    slug: str,
    booking_id: int,
    after: int = Query(default=0),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return JSONResponse({"error": "Sign in as the client."}, status_code=401)
    booking = saved_booking(session, slug, booking_id)
    if booking is None or not (booking.guest_id == guest.id or booking.guest_email.lower() == guest.email.lower()):
        raise HTTPException(status_code=404, detail="No booking for that link.")
    loaded = load_booking_for_chat(session, booking_id, guest=guest)
    if loaded is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _chat_poll(session, loaded, role="client", after=after)


@app.post("/book/{slug}/booked/{booking_id}/chat")
def client_chat_send_from_confirmation(
    request: Request,
    slug: str,
    booking_id: int,
    body: str = Form(default=""),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login", status_code=303)
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    loaded = load_booking_for_chat(session, booking_id, guest=guest)
    if loaded is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _chat_send(
        request,
        session,
        loaded,
        role="client",
        body=body,
        back_url=f"/book/{slug}/booked/{booking_id}",
        send_url=f"/book/{slug}/booked/{booking_id}/chat",
        poll_url=f"/book/{slug}/booked/{booking_id}/chat/messages",
        chat_url=f"/book/{slug}/booked/{booking_id}/chat",
    )


@app.get("/book/{slug}/booked/{booking_id}/calendar")
def client_calendar_from_confirmation(
    request: Request,
    slug: str,
    booking_id: int,
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login", status_code=303)
    booking = saved_booking(session, slug, booking_id)
    if booking is None or booking.cancelled:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if not (booking.guest_id == guest.id or booking.guest_email.lower() == guest.email.lower()):
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _calendar_page(
        request,
        heading="Client Google Calendar",
        title=f"{booking.title} with {booking.host_name}",
        when=booking.guest_when,
        message="Sign in with the Google account for this client. This calendar login is separate from the host calendar.",
        calendar_url=booking.calendar_url,
        back_url=f"/book/{slug}/booked/{booking_id}",
    )


@app.get("/book/{slug}/booked/{booking_id}/reschedule")
def client_reschedule_from_confirmation(
    request: Request,
    slug: str,
    booking_id: int,
    date_value: str | None = Query(default=None, alias="date"),
    tz: str | None = Query(default=None),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login", status_code=303)
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if booking.cancelled:
        return RedirectResponse(f"/book/{slug}/booked/{booking_id}", status_code=303)
    if not (booking.guest_id == guest.id or booking.guest_email.lower() == guest.email.lower()):
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _reschedule_page(
        request,
        session,
        booking,
        date_value=date_value,
        tz=tz or booking.guest_timezone,
        form_action=f"/book/{slug}/booked/{booking_id}/reschedule",
        confirm_base=f"/book/{slug}/booked/{booking_id}/reschedule/details",
        back_url=f"/book/{slug}/booked/{booking_id}",
        title=f"{booking.title} with {booking.host_name}",
        current_when=booking.guest_when,
    )


@app.get("/book/{slug}/booked/{booking_id}/reschedule/details")
def client_reschedule_details_from_confirmation(
    request: Request,
    slug: str,
    booking_id: int,
    start: str = Query(),
    tz: str = Query(),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login", status_code=303)
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    if booking.cancelled:
        return RedirectResponse(f"/book/{slug}/booked/{booking_id}", status_code=303)
    if not (booking.guest_id == guest.id or booking.guest_email.lower() == guest.email.lower()):
        raise HTTPException(status_code=404, detail="No booking for that link.")
    return _reschedule_confirm(
        request,
        session,
        booking,
        start=start,
        tz=tz,
        action=f"/book/{slug}/booked/{booking_id}/reschedule",
        back_url=f"/book/{slug}/booked/{booking_id}/reschedule?{urlencode({'tz': tz})}",
        title=f"{booking.title} with {booking.host_name}",
        current_when=booking.guest_when,
    )


@app.post("/book/{slug}/booked/{booking_id}/reschedule")
def client_reschedule_submit_from_confirmation(
    request: Request,
    slug: str,
    booking_id: int,
    start: str = Form(),
    tz: str = Form(),
    session: Session = Depends(get_db),
):
    guest = _guest(request, session)
    if guest is None:
        return RedirectResponse("/client/login", status_code=303)
    booking = saved_booking(session, slug, booking_id)
    if booking is None:
        raise HTTPException(status_code=404, detail="No booking for that link.")
    try:
        start_at = _parse_start(start)
        reschedule_booking(
            session,
            booking_id,
            start=start_at,
            guest=guest,
            guest_timezone=tz,
        )
    except (FormError, SlotUnavailable) as exc:
        message = exc.message if isinstance(exc, FormError) else "That time is no longer available."
        return _reschedule_confirm(
            request,
            session,
            booking,
            start=start,
            tz=tz,
            action=f"/book/{slug}/booked/{booking_id}/reschedule",
            back_url=f"/book/{slug}/booked/{booking_id}/reschedule?{urlencode({'tz': tz})}",
            title=f"{booking.title} with {booking.host_name}",
            current_when=booking.guest_when,
            error=message,
            status_code=409 if isinstance(exc, SlotUnavailable) else 400,
        )
    return RedirectResponse(f"/book/{slug}/booked/{booking_id}", status_code=303)


@app.api_route("/guest", methods=["GET", "POST"])
@app.api_route("/guest/{path:path}", methods=["GET", "POST"])
def legacy_guest_paths(request: Request, path: str = ""):
    target = "/client" + (f"/{path}" if path else "")
    if request.url.query:
        target = f"{target}?{request.url.query}"
    status = 307 if request.method == "POST" else 303
    return RedirectResponse(target, status_code=status)


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def _chat_response(request, session, booking, *, role: str, back_url: str, send_url: str, poll_url: str, error: str | None = None, status_code: int = 200):
    room = chat_room(
        session,
        booking,
        role=role,
        back_url=back_url,
        send_url=send_url,
        poll_url=poll_url,
    )
    return TEMPLATES.TemplateResponse(
        request,
        "chat.html",
        {"room": room, "error": error},
        status_code=status_code,
    )


def _chat_poll(session, booking, *, role: str, after: int):
    room = chat_room(
        session,
        booking,
        role=role,
        back_url="",
        send_url="",
        poll_url="",
    )
    zone = room.zone
    messages = list_messages(session, booking, role=role, zone_name=zone, after_id=after)
    return JSONResponse(
        {
            "status": room.status,
            "status_message": room.status_message,
            "can_send": room.can_send,
            "messages": [message_payload(line) for line in messages],
        }
    )


def _chat_send(
    request: Request,
    session,
    booking,
    *,
    role: str,
    body: str,
    back_url: str,
    send_url: str,
    poll_url: str,
    chat_url: str,
):
    try:
        message = send_message(session, booking, role=role, body=body)
    except FormError as exc:
        if _wants_json(request):
            return JSONResponse({"error": exc.message}, status_code=400)
        return _chat_response(
            request,
            session,
            booking,
            role=role,
            back_url=back_url,
            send_url=send_url,
            poll_url=poll_url,
            error=exc.message,
            status_code=400,
        )
    zone = booking.event_type.owner.timezone if role == "host" else booking.guest_timezone
    line = list_messages(session, booking, role=role, zone_name=zone, after_id=message.id - 1)[0]
    if _wants_json(request):
        return JSONResponse({"message": message_payload(line)})
    return RedirectResponse(chat_url, status_code=303)


def _guest_booking(session: Session, guest, booking_id: int):
    booking = session.get(Booking, booking_id)
    if booking is None:
        return None
    item = saved_booking(session, booking.event_type.owner.slug, booking_id)
    if item is None:
        return None
    if item.guest_id == guest.id or item.guest_email.lower() == guest.email.lower():
        return item
    return None


def _calendar_page(
    request: Request,
    *,
    heading: str,
    title: str,
    when: str,
    message: str,
    calendar_url: str,
    back_url: str,
):
    return TEMPLATES.TemplateResponse(
        request,
        "calendar.html",
        {
            "heading": heading,
            "title": title,
            "when": when,
            "message": message,
            "calendar_url": calendar_url,
            "back_url": back_url,
        },
    )


def _reschedule_page(
    request: Request,
    session: Session,
    booking,
    *,
    date_value: str | None,
    tz: str,
    form_action: str,
    confirm_base: str,
    back_url: str,
    title: str,
    current_when: str,
    error: str | None = None,
):
    zone = _zone_or_400(tz, fallback=booking.guest_timezone)
    chosen = _date_or_400(date_value, zone)
    today = datetime.now(zone).date()
    choices = open_choices(
        session,
        booking.slug,
        chosen,
        str(zone),
        ignore_booking_id=booking.id,
        duration_minutes=booking.duration_minutes,
        event_slug=booking.event_slug,
        include_removed=True,
    )
    params_base = {"tz": str(zone)}
    prev_url = None
    if chosen > today:
        prev_url = f"{form_action}?{urlencode({**params_base, 'date': (chosen - timedelta(days=1)).isoformat()})}"
    next_url = f"{form_action}?{urlencode({**params_base, 'date': (chosen + timedelta(days=1)).isoformat()})}"
    return TEMPLATES.TemplateResponse(
        request,
        "reschedule.html",
        {
            "title": title,
            "current_when": current_when,
            "date_heading": _date_heading(chosen),
            "chosen_date": chosen.isoformat(),
            "today": today.isoformat(),
            "tz": str(zone),
            "zones": _zone_options(str(zone)),
            "slots": choices or [],
            "form_action": form_action,
            "confirm_base": confirm_base,
            "prev_url": prev_url,
            "next_url": next_url,
            "back_url": back_url,
            "error": error,
        },
    )


def _reschedule_confirm(
    request: Request,
    session: Session,
    booking,
    *,
    start: str,
    tz: str,
    action: str,
    back_url: str,
    title: str,
    current_when: str,
    error: str | None = None,
    status_code: int = 200,
):
    try:
        start_at = _parse_start(start)
        zone = ZoneInfo(tz)
    except (FormError, ZoneInfoNotFoundError) as exc:
        message = exc.message if isinstance(exc, FormError) else "Choose a valid time zone."
        return TEMPLATES.TemplateResponse(
            request,
            "reschedule_confirm.html",
            {
                "title": title,
                "current_when": current_when,
                "new_when": "",
                "tz": tz,
                "start": start,
                "action": action,
                "back_url": back_url,
                "error": error or message,
                "show_form": False,
            },
            status_code=400,
        )
    choices = open_choices(
        session,
        booking.slug,
        start_at.astimezone(zone).date(),
        str(zone),
        ignore_booking_id=booking.id,
        duration_minutes=booking.duration_minutes,
        event_slug=booking.event_slug,
        include_removed=True,
    )
    still_open = any(choice.start == start_at.isoformat() for choice in choices or [])
    page_error = error
    if not still_open and page_error is None:
        page_error = "That time is no longer available."
        status_code = 409
    return TEMPLATES.TemplateResponse(
        request,
        "reschedule_confirm.html",
        {
            "title": title,
            "current_when": current_when,
            "new_when": format_when(start_at, str(zone)),
            "tz": str(zone),
            "start": start_at.isoformat(),
            "action": action,
            "back_url": back_url,
            "error": page_error,
            "show_form": still_open,
        },
        status_code=status_code if page_error else 200,
    )


def _cancel_form(
    request: Request,
    *,
    action: str,
    back_url: str,
    title: str,
    when: str,
    error: str | None = None,
    choice: str = "",
    custom_reason: str = "",
    status_code: int = 200,
):
    return TEMPLATES.TemplateResponse(
        request,
        "cancel.html",
        {
            "action": action,
            "back_url": back_url,
            "title": title,
            "when": when,
            "choices": CANCEL_CHOICES,
            "error": error,
            "choice": choice,
            "custom_reason": custom_reason,
        },
        status_code=status_code,
    )


def _details(
    request,
    page,
    guest,
    start,
    tz,
    guest_when,
    host_when,
    error,
    status_code,
    *,
    show_form: bool,
    duration: int = DEFAULT_DURATION,
    location: str = DEFAULT_LOCATION,
):
    return TEMPLATES.TemplateResponse(
        request,
        "details.html",
        {
            "page": page,
            "guest": guest,
            "start": start,
            "tz": tz,
            "guest_when": guest_when,
            "host_when": host_when,
            "error": error,
            "show_form": show_form,
            "duration": duration,
            "location": location,
            "location_label": dict(LOCATION_CHOICES).get(location, location),
            "back_url": _book_link(page.slug, page.event_slug, None, tz, location),
        },
        status_code=status_code,
    )


def _host_response(
    request,
    page: HostPage,
    saved: bool,
    error: str | None,
    status_code: int = 200,
    block_error: str | None = None,
):
    return TEMPLATES.TemplateResponse(
        request,
        "host.html",
        {
            "page": page,
            "zones": _zone_options(page.timezone),
            "durations": DURATION_CHOICES,
            "public_url": str(request.base_url).rstrip("/") + f"/book/{page.slug}",
            "saved": saved,
            "error": error,
            "block_error": block_error,
        },
        status_code=status_code,
    )


def _contacts_response(
    request: Request,
    session: Session,
    guest: Guest,
    error: str | None = None,
    name: str = "",
    email: str = "",
    phone: str = "",
    job: str = "",
    company: str = "",
    linkedin: str = "",
    timezone_name: str = "Asia/Kolkata",
    status_code: int = 200,
):
    contacts = [
        {
            "name": contact.name,
            "email": contact.email,
            "phone": contact.phone,
            "job": contact.job,
            "company": contact.company,
            "linkedin": contact.linkedin,
            "timezone": contact.timezone,
            "from_meeting": contact.from_meeting,
        }
        for contact in guest_contacts(session, guest)
    ]
    return TEMPLATES.TemplateResponse(
        request,
        "contacts.html",
        {
            "guest": guest,
            "contacts": contacts,
            "error": error,
            "saved": request.query_params.get("saved") == "1",
            "name": name,
            "email": email,
            "phone": phone,
            "job": job,
            "company": company,
            "linkedin": linkedin,
            "timezone": timezone_name,
            "zones": _zone_options(timezone_name),
        },
        status_code=status_code,
    )


def _current_seed_slug() -> str:
    session = session_factory()()
    try:
        return seeded_slug(session)
    finally:
        session.close()


def _host_gate(request: Request, session: Session, slug: str):
    host = _host(request, session)
    if host is None:
        nxt = f"/host/{slug}"
        return RedirectResponse(f"/host/login?{urlencode({'next': nxt})}", status_code=303)
    if host.slug != slug:
        other = session.scalar(select(User).where(User.slug == slug))
        if other is None:
            raise HTTPException(status_code=404, detail="No host for that link.")
        return RedirectResponse(f"/host/{host.slug}", status_code=303)
    return None


def _host(request: Request, session: Session) -> User | None:
    current = read_session(request, "host")
    if current is None or current[0] != "host":
        return None
    return session.get(User, current[1])


def _guest(request: Request, session: Session) -> Guest | None:
    current = read_session(request, "guest")
    if current is None or current[0] != "guest":
        return None
    return session.get(Guest, current[1])


def _day_hours(form) -> list[DayHours]:
    labels = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    days: list[DayHours] = []
    for weekday, label in enumerate(labels):
        days.append(
            DayHours(
                weekday=weekday,
                label=label,
                open=form.get(f"open_{weekday}") == "on",
                start=str(form.get(f"start_{weekday}") or ""),
                end=str(form.get(f"end_{weekday}") or ""),
            )
        )
    return days


def _draft_page(current: HostPage, form) -> HostPage:
    return HostPage(
        slug=current.slug,
        name=str(form.get("host_name") or current.name),
        timezone=str(form.get("host_timezone") or current.timezone),
        title=str(form.get("title") or current.title),
        event_slug=current.event_slug,
        duration_minutes=_draft_duration(form.get("duration_minutes"), current.duration_minutes),
        days=tuple(_day_hours(form)),
        date_blocks=current.date_blocks,
        events=current.events,
        upcoming=current.upcoming,
        cancelled=current.cancelled,
    )


def _draft_duration(raw, fallback: int) -> int:
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        return fallback
    return minutes if minutes in DURATION_CHOICES else fallback


def _book_link(
    slug: str,
    event_slug: str,
    guest_date: date | None,
    tz: str,
    location: str = DEFAULT_LOCATION,
) -> str:
    params = {"tz": tz, "location": location}
    if guest_date is not None:
        params["date"] = guest_date.isoformat()
    return f"/book/{slug}/{event_slug}?{urlencode(params)}"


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
