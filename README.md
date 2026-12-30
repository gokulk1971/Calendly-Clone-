# TimeKnot

TimeKnot is a small scheduling app. A host sets weekly hours, shares a booking link, and a signed-in client books an open time. Hosts and clients can be in different time zones.

## Run it

You need Python 3.11 or newer. The pages use Tailwind from a CDN, so the browser needs internet access for styling.

On macOS or Linux you can also run `./start.sh`. On Windows you can run `start.bat`.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

On Windows:

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

These commands use the project's own Python. A system `uvicorn` can start, then fail with `No module named 'sqlalchemy'`.

Open http://127.0.0.1:8000.

The first start creates `scheduling.db` and two test accounts:

| Role | Email | Password |
|---|---|---|
| Host | `alex@example.com` | `host-pass-123` |
| Client | `sam@example.com` | `guest-pass-123` |

A fresh seeded host is named Alex Rivera, so the booking link is `/book/alex`. If that host is renamed, the public link follows the new name.

To try a booking:

1. Sign in as the host and copy the booking link from the host page.
2. Sign out, then sign in as the client.
3. Open the booking link, pick an event and a time, and confirm.

Run the tests with:

```bash
.venv/bin/python -m pytest
```

Optional environment variables are listed in `.env.example`. Local use works without them.

## What the app does

- Hosts and clients sign up and sign in with separate accounts.
- A host can keep more than one event, each with its own length and weekly hours.
- Meeting lengths are 15, 30, 45, or 60 minutes.
- A client books only through a host-shared link, after signing in.
- Times are stored in UTC and shown in the viewer's time zone.
- A booking needs at least 15 minutes of notice.
- 10 minutes stay free between meetings.
- Lunch is blocked every day from 1:00 PM to 1:30 PM in the host's time zone.
- A host can block extra time on a specific date.
- Either side can cancel or reschedule. A cancelled time can be booked again.
- The host adds a Zoom or Google Meet link after the booking.
- Chat opens 15 minutes before the meeting and closes when it ends.
- A client can save host contacts and see upcoming, past, and cancelled meetings.

## Decisions

The stack is FastAPI, Jinja templates, SQLAlchemy, and SQLite. A reviewer can run it from this README with Python only. There is no frontend build step.

Every booking time is stored as UTC. Weekly hours, lunch, and date blocks are clock times in the host's zone. The booking page converts those times into the client's chosen zone.

A host cannot be double-booked across events. An active booking occupies that host's calendar, even if another event uses the same hour.

The public link uses the host name. Booking happens from that shared link. The home page looks the same whether or not you are signed in.

A host and a client can be signed in at the same time, for example in two tabs. The page address decides which controls are shown, and signing out of one keeps the other. Session cookies last for the browser session. Restarting the server also ends leftover sign-ins.

## What does not work yet

- There are no email or text reminders.
- Zoom and Google Meet links are pasted by the host. The app does not create those meetings.
- Add to calendar opens Google Calendar. It does not keep the two calendars in sync.
- There is no password reset.
- Chat updates by polling the page. It is not a hosted realtime service.
- The default session secret is for local use. Set `SESSION_SECRET` before putting this on a public server.
- Styling depends on the Tailwind CDN.

## AI tools

Cursor was used to plan the app, write and edit code, run tests, and check pages in the browser. The product choices, booking rules, and final review were done in this repository.
