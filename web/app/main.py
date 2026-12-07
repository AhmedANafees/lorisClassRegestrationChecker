import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import Integer, func, select

from . import checker, mailer, security
from .db import Notification, SectionState, SessionLocal, Subscriber, Watch, init_db, new_token, now
from .loris import LorisBusy, LorisClient, TTLCache

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("seatwatch")
security.install_log_redaction()

STATIC = Path(__file__).parent / "static"
MAX_WATCHES_PER_EMAIL = int(os.environ.get("MAX_WATCHES_PER_EMAIL", "15"))
CONFIRM_EMAILS_PER_DAY = int(os.environ.get("CONFIRM_EMAILS_PER_DAY", "300"))
ALLOWED_DOMAINS = [d.strip().lower() for d in os.environ.get("ALLOWED_EMAIL_DOMAINS", "").split(",") if d.strip()]
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[A-Za-z]{2,}$")
TERM_RE, CODE_RE, CRN_RE = re.compile(r"\d{6}"), re.compile(r"[A-Za-z0-9]{1,6}"), re.compile(r"\d{3,6}")


@asynccontextmanager
async def lifespan(_app):
    init_db()
    checker.start_background_loop()
    yield


app = FastAPI(title="Hawkeye", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(security.BodySizeLimit)
app.add_middleware(security.SecurityHeaders)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

# Students' searches are served from (1) the checker's latest snapshot, then
# (2) a whole-subject cache. Both are per SUBJECT, so random course numbers
# can't create extra LORIS traffic, and unknown subjects are rejected first.
terms_cache = TTLCache(3600)
subject_list_cache = TTLCache(6 * 3600)   # term -> every subject code (~107)
subject_cache = TTLCache(120)             # (term, subject) -> all sections
crn_cache = TTLCache(600)                 # (term, crn) -> (subject name, number) or None


def loris_call(fn):
    """Web lookups wait at most a few seconds for the shared LORIS budget,
    then fail fast instead of queueing a flood behind them."""
    try:
        with LorisClient(max_wait=4) as c:
            return fn(c)
    except LorisBusy:
        raise HTTPException(503, "Lots of people are searching right now. Try again in a few seconds.")
    except HTTPException:
        raise
    except Exception as e:
        log.warning("LORIS lookup failed: %s", e)
        raise HTTPException(502, "Couldn't reach LORIS right now. Try again in a minute.")


def check_term(term):
    if not TERM_RE.fullmatch(term or ""):
        raise HTTPException(400, "Pick a term from the list.")
    open_terms = {t["code"] for t in terms()}
    if term not in open_terms:
        raise HTTPException(400, "That term isn't open for registration.")


def subject_codes(term):
    subs = subject_list_cache.get_or_set(term, lambda: loris_call(lambda c: c.get_all_subjects(term)))
    return {s["code"]: s["description"] for s in subs}


def fetch_subject(term, subject):
    max_age = max(300, 2 * int(os.environ.get("CHECK_INTERVAL_SECONDS", "180")))
    snap = checker.get_snapshot(term, subject, max_age)
    if snap is not None:
        return snap
    return subject_cache.get_or_set((term, subject), lambda: loris_call(lambda c: c.search_subject(term, subject)))


# ---------- pages ----------
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/privacy")
def privacy_page():
    return FileResponse(STATIC / "privacy.html")


@app.get("/manage")
def manage_page():
    return FileResponse(STATIC / "manage.html")


@app.get("/confirm")
def confirm(token: str, request: Request, code: str | None = None):
    """Clicking the emailed link proves the person owns the email. It confirms
    the email and turns on exactly the sections that email listed."""
    security.rate_limit(request, "manage")
    with SessionLocal() as db:
        sub = _sub_by_token(db, token)
        sub.confirmed = True
        activated = 0
        if code and len(code) <= 64:
            for w in sub.watches:
                if not w.active and w.pending_code and secrets.compare_digest(w.pending_code, code):
                    w.active, w.pending_code = True, None
                    activated += 1
        db.commit()
    flag = "confirmed=1" if activated or not code else "stale=1"
    return RedirectResponse(f"/manage?token={token}&{flag}", status_code=303)


@app.get("/health")
def health():
    return {"ok": True, "loris_failures_in_a_row": checker.HEALTH["consecutive_failures"]}


@app.get("/api/config")
def config():
    return {"turnstile_site_key": security.turnstile_site_key() or None,
            "sender_email": mailer.sender_address() if mailer.is_configured() else None}


# ---------- LORIS lookups ----------
@app.get("/api/terms")
def terms():
    all_terms = terms_cache.get_or_set("terms", lambda: loris_call(lambda c: c.get_terms()))
    return [t for t in all_terms if not t["view_only"]]


@app.get("/api/subjects")
def subjects(term: str, request: Request, q: str = ""):
    """No q: every subject, sorted by name (for the dropdown).
    With q: code matches first, then names where a WORD starts with q
    (so "hr" finds HR, not antHRopology)."""
    security.rate_limit(request, "lookup")
    check_term(term)
    q = q.strip().lower()[:40]
    items = sorted(({"code": c, "description": d} for c, d in subject_codes(term).items()),
                   key=lambda s: s["description"].lower())
    if not q:
        return items

    def rank(s):
        code, words = s["code"].lower(), re.split(r"[^a-z0-9]+", s["description"].lower())
        if code == q:
            return 0
        if code.startswith(q):
            return 1
        if s["description"].lower().startswith(q):
            return 2
        if any(w.startswith(q) for w in words):
            return 3
        return None
    hits = [(r, s) for s in items if (r := rank(s)) is not None]
    return [s for _, s in sorted(hits, key=lambda x: x[0])][:15]


def course_sections(term, subject, course):
    check_term(term)
    subject, course = subject.upper(), course.upper()
    if not (CODE_RE.fullmatch(subject) and CODE_RE.fullmatch(course)):
        raise HTTPException(400, "Enter a subject code like CP and a course number like 212.")
    codes = subject_codes(term)
    if subject not in codes:
        raise HTTPException(400, f"{subject} isn't a Laurier subject code this term. Try typing the subject name to see codes.")
    return [s for s in fetch_subject(term, subject) if s["course_number"].upper() == course]


@app.get("/api/sections")
def sections(term: str, subject: str, course: str, request: Request):
    security.rate_limit(request, "lookup")
    return course_sections(term, subject, course)


@app.get("/api/crn")
def crn_lookup(term: str, crn: str, request: Request):
    security.rate_limit(request, "lookup")
    crn = crn.strip()
    if not CRN_RE.fullmatch(crn):
        raise HTTPException(400, "A CRN is a number like 1123.")
    check_term(term)
    details = crn_cache.get_or_set((term, crn), lambda: loris_call(lambda c: c.crn_details(term, crn)))
    if details:
        subj_name, number = details
        codes = subject_codes(term)
        for code in [c for c, d in codes.items() if d.strip().lower() == subj_name.strip().lower()]:
            for s in course_sections(term, code, number):
                if s["crn"] == crn:
                    return s
    raise HTTPException(404, f"No section with CRN {crn} in that term.")


# ---------- sign up ----------
class WatchRequest(BaseModel):
    email: str = Field(max_length=254)
    term: str = Field(max_length=10)
    subject: str = Field(max_length=10)
    course: str = Field(max_length=10)
    crns: list[str] = Field(min_length=1, max_length=20)
    captcha: str | None = Field(default=None, max_length=4096)
    token: str | None = Field(default=None, max_length=64)  # this browser's alerts link, if it has one


@app.post("/api/watch")
def add_watch(body: WatchRequest, request: Request):
    security.rate_limit(request, "watch")
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "That email doesn't look right.")
    if ALLOWED_DOMAINS and email.split("@")[1] not in ALLOWED_DOMAINS:
        raise HTTPException(400, f"Please use your {' or '.join('@' + d for d in ALLOWED_DOMAINS)} email.")
    security.verify_turnstile(body.captcha, security.client_ip(request))

    secs = {s["crn"]: s for s in course_sections(body.term, body.subject, body.course)}
    chosen = [secs[c] for c in dict.fromkeys(body.crns) if c in secs]
    if not chosen:
        raise HTTPException(400, "None of those sections were found. Search again.")

    with SessionLocal() as db:
        sub = db.scalar(select(Subscriber).where(Subscriber.email == email))
        if not sub:
            if not security.would_allow(request, "new-email"):
                raise HTTPException(429, "Too many different emails signed up from your network today.")
            security.count(request, "new-email")
            sub = Subscriber(email=email)
            db.add(sub)
            db.flush()

        # Is this the email's owner? Only if this browser holds the secret alerts
        # link for THIS email (it gets it by clicking a link sent to that inbox).
        is_owner = bool(sub.confirmed and body.token and secrets.compare_digest(sub.token, body.token))

        _refresh_baseline(db, chosen)
        by_key = {(w.term, w.crn): w for w in sub.watches}

        if is_owner:
            active = [w for w in sub.watches if w.active]
            new = [s for s in chosen if not (by_key.get((s["term"], s["crn"])) and by_key[(s["term"], s["crn"])].active)]
            if len(active) + len(new) > MAX_WATCHES_PER_EMAIL:
                raise HTTPException(400, f"You can watch up to {MAX_WATCHES_PER_EMAIL} sections. "
                                         "Remove some from My alerts first.")
            for s in new:
                w = by_key.get((s["term"], s["crn"]))
                if w:  # was pending: the owner just approved it
                    w.active, w.pending_code = True, None
                else:
                    db.add(_new_watch(sub, s, active=True))
            db.commit()
            return {"status": "added", "added": len(new), "already_watching": len(chosen) - len(new)}

        # Anyone else: save as pending and email the owner to approve. The answer
        # is the same whether the email is new, unconfirmed or confirmed, so it
        # reveals nothing about who is signed up.
        for s in chosen:
            if (s["term"], s["crn"]) not in by_key:
                w = _new_watch(sub, s, active=False)
                db.add(w)
                sub.watches.append(w)
        db.flush()
        pending = sorted((w for w in sub.watches if not w.active), key=lambda w: (_aware(w.created_at), w.id))
        while len(pending) > MAX_WATCHES_PER_EMAIL:  # keep the newest 15: strangers can't fill the owner's list
            sub.watches.remove(pending.pop(0))       # (delete-orphan removes the row)

        to_send = None
        recently = sub.last_confirm_sent and now() - _aware(sub.last_confirm_sent) <= timedelta(minutes=10)
        if pending and not recently:
            if mailer.confirmations_sent_since(db, now() - timedelta(days=1)) >= CONFIRM_EMAILS_PER_DAY:
                db.rollback()
                log.warning("Daily confirmation-email cap (%d) reached.", CONFIRM_EMAILS_PER_DAY)
                raise HTTPException(503, "Sign-ups are paused for today because of unusual traffic. Try again tomorrow.")
            code = new_token()  # one code per email: older emails' links stop working
            for w in pending:
                w.pending_code = code
            to_send = mailer.queue_confirmation(db, sub, code, pending)
            sub.last_confirm_sent = now()
        db.commit()
        if to_send is not None:
            mailer.deliver_pending(db, only_ids=[to_send.id])

    return {"status": "check_email",
            # No email service set up = local testing: emails print in the server window.
            "email_mode": "send" if mailer.is_configured() else "log"}


def _new_watch(sub, s, active):
    return Watch(subscriber_id=sub.id, term=s["term"], term_desc=s["term_desc"], crn=s["crn"],
                 subject=s["subject"], course_number=s["course_number"], section=s["section"],
                 title=s["title"][:120], active=active)


def _refresh_baseline(db, chosen):
    """Record what the student just saw, so alerts fire only on changes from
    here on (and a stale saved state can't hide an alert)."""
    for s in chosen:
        st = db.get(SectionState, (s["term"], s["crn"]))
        if not st:
            st = SectionState(term=s["term"], crn=s["crn"])
            db.add(st)
        st.is_open, st.seats_available, st.seats_total = s["is_open"], s["seats_available"], s["seats_total"]
        st.last_checked = now()


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------- manage ----------
def _sub_by_token(db, token):
    if not token or len(token) > 64:
        raise HTTPException(404, "That link is invalid.")
    sub = db.scalar(select(Subscriber).where(Subscriber.token == token))
    if not sub or not secrets.compare_digest(sub.token, token):
        raise HTTPException(404, "That link is invalid.")
    return sub


@app.get("/api/manage")
def manage(token: str, request: Request):
    security.rate_limit(request, "manage")
    with SessionLocal() as db:
        sub = _sub_by_token(db, token)
        out = []
        for w in sorted(sub.watches, key=lambda w: (w.term, w.subject, w.course_number, w.section)):
            st = db.get(SectionState, (w.term, w.crn))
            out.append({"id": w.id, "term_desc": w.term_desc, "crn": w.crn, "subject": w.subject,
                        "course_number": w.course_number, "section": w.section, "title": w.title,
                        "seats_available": st.seats_available if st else None,
                        "seats_total": st.seats_total if st else None,
                        "last_checked": st.last_checked.isoformat() if st else None,
                        "last_notified": w.last_notified.isoformat() if w.last_notified else None,
                        "pending": not w.active})
        return {"email": sub.email, "confirmed": sub.confirmed, "watches": out}


class AccessLinkRequest(BaseModel):
    email: str = Field(max_length=254)
    captcha: str | None = Field(default=None, max_length=4096)


@app.post("/api/access-link")
def access_link(body: AccessLinkRequest, request: Request):
    """Email a returning student the link to their alerts page.
    Always gives the same answer, so nobody can use it to find out
    which emails are signed up."""
    security.rate_limit(request, "access-link")
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "That email doesn't look right.")
    security.verify_turnstile(body.captcha, security.client_ip(request))
    answer = {"ok": True, "email_mode": "send" if mailer.is_configured() else "log"}
    with SessionLocal() as db:
        sub = db.scalar(select(Subscriber).where(Subscriber.email == email))
        if not sub:
            return answer
        last = mailer.last_access_link(db, email)
        if last and now() - _aware(last) < timedelta(minutes=10):
            return answer  # one link per 10 minutes per email
        if mailer.confirmations_sent_since(db, now() - timedelta(days=1)) >= CONFIRM_EMAILS_PER_DAY:
            log.warning("Daily email cap reached; access link not sent.")
            return answer
        n = mailer.queue_access_link(db, sub)
        db.commit()
        mailer.deliver_pending(db, only_ids=[n.id])
    return answer


class RemoveRequest(BaseModel):
    token: str = Field(max_length=64)
    watch_id: int | None = None  # None = remove everything


@app.post("/api/manage/remove")
def remove(body: RemoveRequest, request: Request):
    security.rate_limit(request, "manage")
    with SessionLocal() as db:
        sub = _sub_by_token(db, body.token)
        if body.watch_id is None:
            db.delete(sub)  # cascades to watches; forgets the email entirely
        else:
            w = db.get(Watch, body.watch_id)
            if not w or w.subscriber_id != sub.id:
                raise HTTPException(404, "Not found.")
            db.delete(w)
        db.commit()
    return {"ok": True}


# ---------- admin (set ADMIN_PASSWORD, 12+ characters, to enable) ----------
def require_admin(request: Request):
    pw = os.environ.get("ADMIN_PASSWORD", "")
    if len(pw) < 12:
        raise HTTPException(404, "Not found.")  # off unless a strong password is set
    if security.admin_locked() or not security.would_allow(request, "admin-fail"):
        raise HTTPException(429, "Too many wrong passwords. Wait 10 minutes.")
    given = request.headers.get("x-admin-key", "")
    if not secrets.compare_digest(given.encode(), pw.encode()):
        security.record_admin_failure(request)
        log.warning("Wrong admin password from %s", security.client_ip(request))
        raise HTTPException(401, "Wrong password.")


@app.get("/admin")
def admin_page():
    if len(os.environ.get("ADMIN_PASSWORD", "")) < 12:
        raise HTTPException(404, "Not found.")
    return FileResponse(STATIC / "admin.html")


@app.get("/api/admin/overview")
def admin_overview(request: Request):
    require_admin(request)
    with SessionLocal() as db:
        subs = db.scalar(select(func.count(Subscriber.id))) or 0
        confirmed = db.scalar(select(func.count(Subscriber.id)).where(Subscriber.confirmed.is_(True))) or 0
        rows = db.execute(
            select(Watch.term_desc, Watch.term, Watch.subject, Watch.course_number, Watch.section,
                   Watch.crn, Watch.title, func.count(Watch.id),
                   func.sum(func.cast(Subscriber.confirmed, Integer)))
            .join(Subscriber)
            .where(Watch.active.is_(True))
            .group_by(Watch.term_desc, Watch.term, Watch.subject, Watch.course_number,
                      Watch.section, Watch.crn, Watch.title)
            .order_by(Watch.term, Watch.subject, Watch.course_number, Watch.section)).all()
        requests_ = []
        for td, term, subj, num, sec, crn, title, n, n_conf in rows:
            st = db.get(SectionState, (term, crn))
            requests_.append({"term_desc": td, "subject": subj, "course_number": num, "section": sec,
                              "crn": crn, "title": title, "watchers": n, "confirmed_watchers": int(n_conf or 0),
                              "seats_available": st.seats_available if st else None,
                              "seats_total": st.seats_total if st else None,
                              "last_checked": st.last_checked.isoformat() if st else None})
        log_rows = db.scalars(select(Notification).order_by(Notification.id.desc()).limit(100)).all()
        counts = dict(db.execute(select(Notification.status, func.count()).group_by(Notification.status)).all())
        return {
            "subscribers": subs, "confirmed": confirmed,
            "subjects_tracked": len({(r["term_desc"], r["subject"]) for r in requests_}),
            "requests": requests_, "email_counts": counts, "last_run": checker.LAST_RUN,
            "check_interval": int(os.environ.get("CHECK_INTERVAL_SECONDS", "180")),
            "log": [{"id": n.id, "to": n.to_email, "kind": n.kind, "subject": n.subject, "status": n.status,
                     "attempts": n.attempts, "error": n.last_error, "created_at": n.created_at.isoformat(),
                     "sent_at": n.sent_at.isoformat() if n.sent_at else None} for n in log_rows],
        }


@app.post("/api/admin/run-check")
def admin_run_check(request: Request):
    require_admin(request)
    if not checker.RUN_LOCK.acquire(blocking=False):
        raise HTTPException(409, "A check is already running.")
    try:
        return checker.run_check()
    finally:
        checker.RUN_LOCK.release()
