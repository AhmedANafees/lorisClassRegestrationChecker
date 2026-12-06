"""
Security helpers, all in one place so they're easy to review:

  client_ip()          the real visitor IP behind Railway / Cloudflare (not spoofable)
  limiter              per-IP sliding-window rate limits, by named bucket
  SecurityHeaders      CSP, no framing, HSTS, no-referrer, nosniff...
  BodySizeLimit        rejects oversized request bodies
  RedactTokens         keeps ?token=... out of access logs
  verify_turnstile()   Cloudflare Turnstile CAPTCHA check (only if keys are set)
"""

import logging
import os
import re
import threading
import time
from collections import defaultdict, deque

import httpx
from fastapi import HTTPException, Request
from starlette.responses import JSONResponse

log = logging.getLogger(__name__)


# ---------------- real client IP ----------------
# Railway's proxy APPENDS the real visitor IP to X-Forwarded-For, so the LAST
# entry is trustworthy and anything before it may be faked by the visitor.
# Behind Cloudflare, set CLIENT_IP_HEADER=cf-connecting-ip instead (only when
# the app is reachable ONLY through Cloudflare).
def client_ip(request: Request) -> str:
    header = os.environ.get("CLIENT_IP_HEADER", "").strip().lower()
    if header:
        value = request.headers.get(header, "").strip()
        if value:
            return value
    hops = int(os.environ.get("TRUSTED_PROXY_HOPS", "1" if os.environ.get("RAILWAY_ENVIRONMENT") else "0"))
    xff = request.headers.get("x-forwarded-for", "")
    if hops > 0 and xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-hops] if len(parts) >= hops else parts[0]
    return request.client.host if request.client else "unknown"


# ---------------- rate limiting ----------------
class RateLimiter:
    """In-memory sliding windows. Fine for ONE app instance (keep Railway at 1
    replica). Old IPs are swept so memory can't grow forever."""

    def __init__(self):
        self.hits = defaultdict(deque)
        self.lock = threading.Lock()
        self.last_sweep = time.time()

    def check(self, key, limit, window, cost=1):
        t = time.time()
        with self.lock:
            if t - self.last_sweep > 300:
                for k in [k for k, q in self.hits.items() if not q or t - q[-1] > 3600 * 24]:
                    del self.hits[k]
                self.last_sweep = t
            q = self.hits[key]
            while q and t - q[0] > window:
                q.popleft()
            if len(q) + cost > limit:
                return False
            for _ in range(cost):
                q.append(t)
            return True

    def clear(self):
        with self.lock:
            self.hits.clear()


limiter = RateLimiter()

# bucket name -> (limit, window seconds)
LIMITS = {
    "lookup": (int(os.environ.get("LOOKUPS_PER_MINUTE", "30")), 60),
    "watch": (10, 600),
    "new-email": (int(os.environ.get("NEW_EMAILS_PER_IP_PER_DAY", "5")), 86400),
    "manage": (60, 600),
    "access-link": (5, 600),
    "admin-fail": (10, 600),
}


def rate_limit(request: Request, bucket: str):
    limit, window = LIMITS[bucket]
    if not limiter.check(f"{bucket}:{client_ip(request)}", limit, window):
        raise HTTPException(429, "Too many requests. Wait a few minutes and try again.")


def would_allow(request: Request, bucket: str) -> bool:
    """Peek without counting (used for the new-email cap before we know it's new)."""
    limit, window = LIMITS[bucket]
    key = f"{bucket}:{client_ip(request)}"
    t = time.time()
    with limiter.lock:
        q = limiter.hits.get(key) or deque()
        return sum(1 for x in q if t - x <= window) < limit


def count(request: Request, bucket: str):
    limit, window = LIMITS[bucket]
    limiter.check(f"{bucket}:{client_ip(request)}", 10 ** 9, window)


# ---------------- headers ----------------
CSP = ("default-src 'self'; script-src 'self' https://challenges.cloudflare.com; "
       "frame-src https://challenges.cloudflare.com; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
       "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


class SecurityHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        headers_in = dict(scope.get("headers") or [])
        https = scope.get("scheme") == "https" or headers_in.get(b"x-forwarded-proto") == b"https"

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                h = list(message.get("headers") or [])
                h += [(b"content-security-policy", CSP.encode()),
                      (b"x-content-type-options", b"nosniff"),
                      (b"x-frame-options", b"DENY"),
                      (b"referrer-policy", b"no-referrer"),
                      (b"cross-origin-opener-policy", b"same-origin"),
                      (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=()")]
                if https:
                    h.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
                if path.startswith(("/api/manage", "/api/admin", "/manage", "/admin", "/confirm")):
                    h.append((b"cache-control", b"no-store"))
                message["headers"] = h
            await send(message)

        await self.app(scope, receive, send_wrapper)


class BodySizeLimit:
    def __init__(self, app, max_bytes=16 * 1024):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            length = dict(scope.get("headers") or []).get(b"content-length")
            if length and length.isdigit() and int(length) > self.max_bytes:
                return await JSONResponse({"detail": "Request too large."}, status_code=413)(scope, receive, send)
        return await self.app(scope, receive, send)


# ---------------- logs ----------------
_TOKEN_RE = re.compile(r"(token=)[A-Za-z0-9_\-]+")


class RedactTokens(logging.Filter):
    """Uvicorn access logs include full URLs; confirm/manage links carry a
    secret token. Anyone reading logs could otherwise manage someone's alerts."""

    def filter(self, record):
        if record.args:
            record.args = tuple(_TOKEN_RE.sub(r"\1[redacted]", a) if isinstance(a, str) else a
                                for a in (record.args if isinstance(record.args, tuple) else (record.args,)))
        if isinstance(record.msg, str):
            record.msg = _TOKEN_RE.sub(r"\1[redacted]", record.msg)
        return True


def install_log_redaction():
    # Not app.mailer: it only prints whole emails in local test mode (no RESEND_API_KEY),
    # where you need the link to test.
    for name in ("uvicorn.access", "uvicorn.error", "seatwatch"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, RedactTokens) for f in lg.filters):
            lg.addFilter(RedactTokens())


# ---------------- CAPTCHA ----------------
def turnstile_site_key():
    return os.environ.get("TURNSTILE_SITE_KEY", "").strip()


def verify_turnstile(token: str | None, ip: str):
    """No-op unless TURNSTILE_SECRET is set. Raises 400 if the check fails."""
    secret = os.environ.get("TURNSTILE_SECRET", "").strip()
    if not secret:
        return
    if not token:
        raise HTTPException(400, "Please complete the 'verify you're human' check.")
    try:
        r = httpx.post("https://challenges.cloudflare.com/turnstile/v0/siteverify", timeout=10,
                       data={"secret": secret, "response": token, "remoteip": ip})
        ok = r.json().get("success") is True
    except Exception as e:
        log.warning("Turnstile verify failed to run: %s", e)
        raise HTTPException(503, "Couldn't verify you're human right now. Try again in a minute.")
    if not ok:
        raise HTTPException(400, "The human check failed or expired. Try it again.")


# ---------------- admin brute-force protection ----------------
_admin_lock = threading.Lock()
_admin_global_fails = deque()


def admin_locked() -> bool:
    t = time.time()
    with _admin_lock:
        while _admin_global_fails and t - _admin_global_fails[0] > 600:
            _admin_global_fails.popleft()
        return len(_admin_global_fails) >= 30  # 30 wrong passwords from anywhere in 10 min


def record_admin_failure(request: Request):
    with _admin_lock:
        _admin_global_fails.append(time.time())
    count(request, "admin-fail")


def reset_admin_failures():
    with _admin_lock:
        _admin_global_fails.clear()
