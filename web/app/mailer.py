"""
Email, in two steps:
  1. queue_*()       -> builds the message and saves it to the notifications
                        table (status "pending"). This is the log.
  2. deliver_pending() -> sends pending messages via Resend, marks them
                        "sent", or retries up to MAX_ATTEMPTS then "failed".

If RESEND_API_KEY isn't set, "sending" just prints to the log, which is
handy for local testing.
"""

import html
import logging
import os

import httpx
from sqlalchemy import select

from .db import Notification, now

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5


def base_url():
    return os.environ.get("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")


def send(to, subject, text, html_body=None):
    """Low-level send. Returns None on success, or an error string."""
    api_key = os.environ.get("RESEND_API_KEY")
    sender = os.environ.get("EMAIL_FROM", "Seat Watch <onboarding@resend.dev>")
    if not api_key:
        log.info("[email disabled - printing instead] To: %s | %s\n%s", to, subject, text)
        return None
    try:
        r = httpx.post("https://api.resend.com/emails", timeout=15, headers={
            "Authorization": f"Bearer {api_key}"}, json={
            "from": sender, "to": [to], "subject": subject, "text": text,
            "html": html_body or f"<pre style='font-family:inherit'>{html.escape(text)}</pre>"})
        if r.status_code >= 300:
            return f"Resend {r.status_code}: {r.text[:300]}"
        return None
    except httpx.HTTPError as e:
        return f"{type(e).__name__}: {e}"[:300]


def _wrap(body_html):
    return (f"<div style='font-family:system-ui,sans-serif;max-width:520px;line-height:1.5'>"
            f"{body_html}</div>")


def queue(db, sub, kind, subject, text, html_body):
    n = Notification(subscriber_id=sub.id, to_email=sub.email, kind=kind,
                     subject=subject[:200], body_text=text, body_html=html_body)
    db.add(n)
    return n


def queue_admin_alert(db, to_email, subject, text):
    n = Notification(subscriber_id=None, to_email=to_email, kind="admin", subject=subject[:200],
                     body_text=text, body_html=f"<pre style='font-family:inherit'>{html.escape(text)}</pre>")
    db.add(n)
    return n


def confirmations_sent_since(db, since):
    """Confirmation + sign-in-link emails in the window (they share the daily cap)."""
    from sqlalchemy import func
    return db.scalar(select(func.count(Notification.id)).where(
        Notification.kind.in_(("confirm", "access")), Notification.created_at >= since)) or 0


def last_access_link(db, email):
    from sqlalchemy import func
    return db.scalar(select(func.max(Notification.created_at)).where(
        Notification.kind == "access", Notification.to_email == email))


def queue_access_link(db, sub):
    """'My alerts' link for a returning student. Unconfirmed emails get the
    confirm link, since clicking it proves they own the address."""
    link = (f"{base_url()}/manage?token={sub.token}" if sub.confirmed
            else f"{base_url()}/confirm?token={sub.token}")
    text = (f"Here's the link to your Seat Watch alerts:\n{link}\n\n"
            "Anyone with this link can change your alerts, so don't share it.\n"
            "If you didn't ask for it, you can ignore this email.")
    return queue(db, sub, "access", "Your Seat Watch alerts link", text, _wrap(
        f"<p>Here's the link to your Seat Watch alerts.</p>"
        f"<p><a href='{link}' style='background:#191711;color:#f5f1e8;padding:12px 18px;font-weight:600;"
        f"border-radius:6px;text-decoration:none'>Open my alerts</a></p>"
        f"<p style='color:#666;font-size:13px'>Anyone with this link can change your alerts, so don't share it. "
        f"If you didn't ask for it, ignore this email.</p>"))


def queue_confirmation(db, sub, code, watches):
    """Asks the email's OWNER to approve these sections. Lists every section, so
    if a stranger typed their email, they can see it and simply ignore it."""
    link = f"{base_url()}/confirm?token={sub.token}&code={code}"
    lines = [f"{w.subject} {w.course_number} {w.section} (CRN {w.crn}, {w.term_desc})" for w in watches]
    first_time = not sub.confirmed
    subject = "Confirm your Seat Watch alerts" if first_time else "Confirm new sections for your Seat Watch alerts"
    intro = ("Someone (hopefully you) asked Seat Watch to email you when a seat opens in:"
             if first_time else "Someone asked to add these sections to your Seat Watch alerts:")
    text = (intro + "\n" + "\n".join("  - " + l for l in lines) +
            f"\n\nConfirm here:\n{link}\n\n"
            "If this wasn't you, ignore this email. Nothing is added unless you click the link, "
            "and the request is deleted after 48 hours.")
    items = "".join(f"<li>{html.escape(l)}</li>" for l in lines)
    return queue(db, sub, "confirm", subject, text, _wrap(
        f"<p>{html.escape(intro)}</p><ul>{items}</ul>"
        f"<p><a href='{link}' style='background:#191711;color:#f5f1e8;padding:12px 18px;font-weight:600;"
        f"border-radius:6px;text-decoration:none'>Confirm</a></p>"
        f"<p style='color:#666;font-size:13px'>If this wasn't you, ignore this email. Nothing is added "
        f"unless you click the button, and the request is deleted after 48 hours.</p>"))


def queue_opening_alert(db, sub, sections):
    manage = f"{base_url()}/manage?token={sub.token}"
    lines = [f"{s['subject']} {s['course_number']} {s['section']} (CRN {s['crn']}, "
             f"{s['term_desc']}): {s['seats_available']} of {s['seats_total']} seats open"
             for s in sections]
    n = len(sections)
    subject = (f"Seat open: {sections[0]['subject']} {sections[0]['course_number']} "
               f"{sections[0]['section']}" if n == 1 else f"{n} watched sections just opened")
    text = ("\n".join(lines) + "\n\nRegister fast on LORIS: https://loris.wlu.ca\n\n"
            f"Manage or stop alerts: {manage}")
    items = "".join(f"<li>{html.escape(l)}</li>" for l in lines)
    return queue(db, sub, "alert", subject, text, _wrap(
        f"<p><b>A seat just opened:</b></p><ul>{items}</ul>"
        f"<p><a href='https://loris.wlu.ca'>Go to LORIS to register</a> - seats go fast.</p>"
        f"<p style='color:#666;font-size:13px'><a href='{manage}'>Manage or stop alerts</a></p>"))


def deliver_pending(db, only_ids=None, limit=200):
    """Send pending notifications, oldest first. Returns (sent, failed)."""
    q = select(Notification).where(Notification.status == "pending").order_by(Notification.id).limit(limit)
    if only_ids is not None:
        q = q.where(Notification.id.in_(only_ids))
    sent = failed = 0
    for n in db.scalars(q).all():
        err = send(n.to_email, n.subject, n.body_text, n.body_html)
        n.attempts += 1
        if err is None:
            n.status, n.sent_at, n.last_error = "sent", now(), None
            sent += 1
        else:
            n.last_error = err
            if n.attempts >= MAX_ATTEMPTS:
                n.status = "failed"
            failed += 1
            log.error("Email %s to %s failed (attempt %d): %s", n.id, n.to_email, n.attempts, err)
        db.commit()  # commit each so a crash never re-sends ones already sent
    return sent, failed
