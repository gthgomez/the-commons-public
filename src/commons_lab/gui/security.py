"""Local-session, origin and header defenses for the Commons GUI.

Loopback is necessary but not sufficient: a malicious web origin can still send
requests to a localhost service. Mutations therefore require an exact Origin,
a per-session CSRF header and a server-side session. Bootstrap tokens are
single-use, short-lived and delivered in a URL fragment so they never reach the
HTTP request line or server logs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hmac
import secrets
import threading
import time

BOOTSTRAP_TTL = timedelta(minutes=5)
SESSION_TTL = timedelta(hours=8)
SESSION_IDLE = timedelta(hours=2)
COOKIE_NAME = "commons_session"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _now():
    return datetime.now(timezone.utc)


@dataclass
class Session:
    id: str
    csrf: str
    created_at: datetime
    expires_at: datetime
    last_seen: datetime = field(default_factory=_now)


class SessionStore:
    def __init__(self, instance_id: str):
        self.instance_id = instance_id
        self._sessions = {}
        self._bootstraps = {}
        self._lock = threading.Lock()

    def issue_bootstrap(self):
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._prune()
            self._bootstraps[token] = _now() + BOOTSTRAP_TTL
        return token

    def exchange(self, token):
        if not isinstance(token, str) or not 16 <= len(token) <= 128:
            return None
        with self._lock:
            self._prune()
            expiry = self._bootstraps.pop(token, None)
            if expiry is None or expiry <= _now():
                return None
            session = Session(
                id=secrets.token_hex(32),
                csrf=secrets.token_urlsafe(32),
                created_at=_now(),
                expires_at=_now() + SESSION_TTL,
            )
            self._sessions[session.id] = session
            return session

    def get(self, session_id):
        if not isinstance(session_id, str) or len(session_id) != 64:
            return None
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            now = _now()
            if session.expires_at <= now or now - session.last_seen > SESSION_IDLE:
                self._sessions.pop(session_id, None)
                return None
            session.last_seen = now
            return session

    def revoke(self, session_id):
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def revoke_all(self):
        with self._lock:
            self._sessions.clear()
            self._bootstraps.clear()

    def _prune(self):
        now = _now()
        for token, expiry in list(self._bootstraps.items()):
            if expiry <= now:
                self._bootstraps.pop(token, None)
        for session_id, session in list(self._sessions.items()):
            if session.expires_at <= now or now - session.last_seen > SESSION_IDLE:
                self._sessions.pop(session_id, None)


def csrf_matches(session, provided):
    return bool(session and isinstance(provided, str) and provided.isascii()
                and hmac.compare_digest(session.csrf, provided))


class RateLimiter:
    """Small in-memory limiter for bootstrap and control attempts."""

    def __init__(self, limit=10, window=60.0):
        self.limit = limit
        self.window = window
        self._hits = {}
        self._lock = threading.Lock()

    def allow(self, key):
        now = time.monotonic()
        with self._lock:
            entries = [stamp for stamp in self._hits.get(key, []) if now - stamp < self.window]
            if len(entries) >= self.limit:
                self._hits[key] = entries
                return False
            entries.append(now)
            self._hits[key] = entries
            return True


SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; "
        "frame-ancestors 'none'; frame-src 'none'; worker-src 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def cookie_header(session, *, secure=False):
    value = (
        f"{COOKIE_NAME}={session.id}; Path=/; HttpOnly; SameSite=Strict; "
        f"Max-Age={int(SESSION_TTL.total_seconds())}"
    )
    if secure:
        value += "; Secure"
    return value


def clear_cookie_header():
    return f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"


def parse_cookie(header, name=COOKIE_NAME):
    if not header:
        return None
    for part in header.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name and value:
            return value
    return None
