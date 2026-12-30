"""Password checks and a signed session cookie.

The cookie holds a role and an account id. It is signed so a browser
cannot switch from a client session to a host session by editing it.
The cookie lasts only for the current browser session, and a server
restart ends it as well.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets

from fastapi import Request, Response

HOST_COOKIE = "scheduler_host"
GUEST_COOKIE = "scheduler_guest"
_ITERATIONS = 120_000
# New value on every process start, so a restart ends leftover browser sessions.
BOOT_ID = secrets.token_hex(16)


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), _ITERATIONS).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, digest = stored.split("$", 1)
    except ValueError:
        return False
    check = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), _ITERATIONS).hex()
    return hmac.compare_digest(check, digest)


def set_session(response: Response, role: str, account_id: int) -> None:
    """Sign in one role and end the other role's session on this browser."""

    other = "guest" if role == "host" else "host"
    clear_session(response, other)
    payload = f"{role}:{account_id}:{BOOT_ID}"
    response.set_cookie(
        _cookie_name(role),
        f"{payload}.{_sign(payload)}",
        httponly=True,
        samesite="lax",
    )


def clear_session(response: Response, role: str) -> None:
    response.delete_cookie(_cookie_name(role))


def read_session(request: Request, role: str) -> tuple[str, int] | None:
    raw = request.cookies.get(_cookie_name(role))
    if not raw or "." not in raw:
        return None
    payload, signature = raw.rsplit(".", 1)
    if not hmac.compare_digest(signature, _sign(payload)):
        return None
    found_role, _, rest = payload.partition(":")
    account_id, _, boot_id = rest.partition(":")
    if found_role != role or not account_id.isdigit() or boot_id != BOOT_ID:
        return None
    return found_role, int(account_id)


def safe_next(raw: str | None, fallback: str) -> str:
    if raw and raw.startswith("/") and not raw.startswith("//"):
        return raw
    return fallback


def _cookie_name(role: str) -> str:
    if role == "host":
        return HOST_COOKIE
    if role == "guest":
        return GUEST_COOKIE
    raise ValueError("role must be host or guest")


def _sign(payload: str) -> str:
    secret = os.environ.get("SESSION_SECRET", "local-dev-session-secret").encode()
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
