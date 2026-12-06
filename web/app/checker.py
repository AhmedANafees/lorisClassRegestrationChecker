"""
Background checker. Every CHECK_INTERVAL_SECONDS it:
  1. Finds each unique (term, subject) any confirmed student is watching.
     One LORIS request returns a whole subject (CP is ~93 sections), so 40
     students watching 15 different CP courses still cost ONE request.
  2. Saves those results as a snapshot the website reuses for searches,
     so most student searches never touch LORIS at all.
  3. Compares with section_state and LOGS one alert per subscriber (listing
     every watched section that went from full to open) to the notifications
     table, then sends everything pending, with retries on failure.
  4. Once an hour: deletes unconfirmed sign-ups older than 48h, watches for
     terms that are no longer open, and email-log rows older than 60 days.
If whole check cycles keep failing (LORIS changed or blocked us), it emails
ADMIN_EMAIL once, and again when things recover.
"""

import logging
import os
import threading
import time
from collections import defaultdict
from datetime import timedelta

from sqlalchemy import delete, select

from . import mailer
from .db import Notification, SectionState, SessionLocal, Subscriber, Watch, now
from .loris import LorisClient

log = logging.getLogger(__name__)
REQUEST_GAP_SECONDS = float(os.environ.get("LORIS_REQUEST_GAP_SECONDS", "1.5"))
FAILURES_BEFORE_ADMIN_ALERT = int(os.environ.get("FAILURES_BEFORE_ADMIN_ALERT", "5"))
UNCONFIRMED_TTL_HOURS = int(os.environ.get("UNCONFIRMED_TTL_HOURS", "48"))
LOG_RETENTION_DAYS = int(os.environ.get("LOG_RETENTION_DAYS", "60"))

LAST_RUN = {}  # shown on the admin page
HEALTH = {"consecutive_failures": 0, "admin_alerted": False, "last_maintenance": 0.0}
RUN_LOCK = threading.Lock()  # never run two checks at once (timer + admin button)

# ---- shared snapshot: (term, subject) -> (monotonic time, [sections]) ----
_snapshot, _snap_lock = {}, threading.Lock()


def put_snapshot(term, subject, sections):
    with _snap_lock:
        _snapshot[(term, subject)] = (time.monotonic(), sections)


def get_snapshot(term, subject, max_age):
    with _snap_lock:
        hit = _snapshot.get((term, subject))
    if hit and time.monotonic() - hit[0] <= max_age:
        return hit[1]
    return None


def _default_client():
    return LorisClient(max_wait=60)  # the checker may wait for the shared budget


def run_check(client_factory=_default_client, sleep=time.sleep):
    started = now()
    with SessionLocal() as db:
        watches = db.execute(
            select(Watch, Subscriber).join(Subscriber)
            .where(Subscriber.confirmed.is_(True), Watch.active.is_(True))
        ).all()
        groups = sorted({(w.term, w.subject) for w, _ in watches})
        current, errors = {}, []  # (term, crn) -> section dict

        if groups:
            with client_factory() as client:
                for i, (term, subject) in enumerate(groups):
                    if i:
                        sleep(REQUEST_GAP_SECONDS)
                    try:
                        sections = client.search_subject(term, subject)
                        put_snapshot(term, subject, sections)
                        for s in sections:
                            current[(term, s["crn"])] = s
                    except Exception as e:  # one bad subject shouldn't stop the rest
                        errors.append(f"{subject} ({term}): {type(e).__name__}: {e}"[:200])
                        log.warning("Check failed for %s (%s): %s", subject, term, e)

        # Work out which sections newly opened
        newly_open = set()
        for key, s in current.items():
            state = db.get(SectionState, key)
            if state is None:
                state = SectionState(term=key[0], crn=key[1])
                db.add(state)
                was_open = s["is_open"]  # first sighting is a baseline, no alert
            else:
                was_open = state.is_open
            if s["is_open"] and not was_open:
                newly_open.add(key)
            state.is_open = s["is_open"]
            state.seats_available = s["seats_available"]
            state.seats_total = s["seats_total"]
            state.last_checked = now()

        # Step 1: LOG the alerts (one per subscriber) before sending anything
        per_sub = defaultdict(list)
        for w, sub in watches:
            if (w.term, w.crn) in newly_open:
                per_sub[sub.id].append((w, sub))
        for items in per_sub.values():
            sub = items[0][1]
            mailer.queue_opening_alert(db, sub, [current[(w.term, w.crn)] for w, _ in items])
            for w, _ in items:
                w.last_notified = now()
        db.commit()

        _track_health(db, groups, errors)

        # Step 2: SEND everything pending (this cycle's alerts + earlier retries)
        sent, failed = mailer.deliver_pending(db)

        result = {"subjects": len(groups), "opened": len(newly_open), "queued": len(per_sub),
                  "sent": sent, "failed": failed, "errors": errors}
        LAST_RUN.clear()
        LAST_RUN.update(result, at=started.isoformat(),
                        consecutive_failures=HEALTH["consecutive_failures"])
        log.info("Checked %d subject(s); %d opened; %d alert(s) logged; %d sent; %d failed; %d error(s).",
                 len(groups), len(newly_open), len(per_sub), sent, failed, len(errors))

    if time.time() - HEALTH["last_maintenance"] > 3600:
        try:
            maintenance(client_factory)
        except Exception:
            log.exception("Maintenance failed; will retry next hour.")
    return result


def _track_health(db, groups, errors):
    whole_cycle_failed = bool(groups) and len(errors) == len(groups)
    admin = os.environ.get("ADMIN_EMAIL", "").strip()
    if whole_cycle_failed:
        HEALTH["consecutive_failures"] += 1
        if (HEALTH["consecutive_failures"] >= FAILURES_BEFORE_ADMIN_ALERT
                and not HEALTH["admin_alerted"] and admin):
            mailer.queue_admin_alert(db, admin, "Seat Watch: LORIS checks are failing",
                                     f"The last {HEALTH['consecutive_failures']} check cycles all failed.\n"
                                     "Latest errors:\n" + "\n".join(errors[:10]) +
                                     "\n\nLORIS may have changed or be blocking the server. "
                                     "See the admin page for details.")
            HEALTH["admin_alerted"] = True
            db.commit()
    elif groups:
        if HEALTH["admin_alerted"] and admin:
            mailer.queue_admin_alert(db, admin, "Seat Watch: LORIS checks recovered",
                                     "Checks are succeeding again.")
            db.commit()
        HEALTH["consecutive_failures"] = 0
        HEALTH["admin_alerted"] = False


def maintenance(client_factory=_default_client):
    HEALTH["last_maintenance"] = time.time()
    with SessionLocal() as db:
        cutoff = now() - timedelta(hours=UNCONFIRMED_TTL_HOURS)
        stale = db.scalars(select(Subscriber).where(Subscriber.confirmed.is_(False),
                                                    Subscriber.created_at < cutoff)).all()
        for sub in stale:
            db.delete(sub)
        stale_pending = db.execute(delete(Watch).where(
            Watch.active.is_(False), Watch.created_at < now() - timedelta(hours=48))).rowcount or 0
        old_logs = db.execute(delete(Notification).where(
            Notification.created_at < now() - timedelta(days=LOG_RETENTION_DAYS))).rowcount

        # Drop watches for terms that are no longer open for registration.
        removed = 0
        terms_in_use = {t for (t,) in db.execute(select(Watch.term).distinct())}
        if terms_in_use:
            with client_factory() as client:
                open_terms = {t["code"] for t in client.get_terms() if not t["view_only"]}
            if open_terms:  # never wipe everything because of an empty/failed answer
                for w in db.scalars(select(Watch).where(Watch.term.not_in(open_terms))).all():
                    db.delete(w)
                    removed += 1
        db.commit()
        log.info("Maintenance: removed %d unconfirmed sign-up(s), %d unapproved section(s), "
                 "%d old-term watch(es), %d old log row(s).", len(stale), stale_pending, removed, old_logs or 0)


def start_background_loop():
    interval = int(os.environ.get("CHECK_INTERVAL_SECONDS", "180"))
    if interval <= 0:
        log.info("CHECK_INTERVAL_SECONDS <= 0: background checker disabled.")
        return

    def loop():
        time.sleep(10)
        while True:
            started = time.time()
            try:
                with RUN_LOCK:
                    run_check()
            except Exception:
                log.exception("Check cycle crashed; will retry next interval.")
            time.sleep(max(30, interval - (time.time() - started)))

    threading.Thread(target=loop, name="seat-checker", daemon=True).start()
    log.info("Background checker started (every %ss).", interval)
