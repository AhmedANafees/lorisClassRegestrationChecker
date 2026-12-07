import logging
import os
import tempfile

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["CHECK_INTERVAL_SECONDS"] = "0"
os.environ["LORIS_MAX_RPS"] = "10000"   # tests shouldn't wait on the real budget
os.environ["LORIS_BURST"] = "10000"
for k in ("RESEND_API_KEY", "TURNSTILE_SECRET", "TURNSTILE_SITE_KEY", "ADMIN_PASSWORD", "ADMIN_EMAIL",
          "RAILWAY_ENVIRONMENT", "CLIENT_IP_HEADER", "TRUSTED_PROXY_HOPS"):
    os.environ.pop(k, None)

from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import checker, db as dbmod, loris, main, mailer, security

ADMIN_PW = "correct-horse-battery"

# ---------------- fake LORIS ----------------
SEATS = {"1122": 0, "1123": 5}


def row(crn, sec, seats, number="212"):
    return {"term": "202701", "termDesc": "Winter 2027", "courseReferenceNumber": crn,
            "courseNumber": number, "subject": "CP", "subjectDescription": "Computer Science",
            "sequenceNumber": sec, "campusDescription": "Waterloo", "scheduleTypeDescription": "Lecture",
            "courseTitle": "Windows App. Programming", "maximumEnrollment": 50, "enrollment": 50 - seats,
            "seatsAvailable": seats, "waitCapacity": 0, "waitAvailable": 0,
            "faculty": [{"displayName": "Li Wei", "primaryIndicator": True}],
            "meetingsFaculty": [{"meetingTime": {"beginTime": "1430", "endTime": "1550",
                                                 "monday": True, "wednesday": True}}]}


class FakeLoris:
    """Mimics Banner, including the stale-results-unless-reset quirk."""

    def __init__(self):
        self.reset, self.last, self.calls, self.down = False, None, [], False

    def __call__(self, request: httpx.Request):
        p = request.url.path
        self.calls.append(p)
        if self.down:
            return httpx.Response(503, text="<html>down</html>")
        if p.endswith("/classSearch/getTerms"):
            return httpx.Response(200, json=[{"code": "202701", "description": "Winter 2027"},
                                             {"code": "202601", "description": "Winter 2026 (View Only)"}])
        if p.endswith("/classSearch/get_subject"):
            return httpx.Response(200, json=[{"code": "CP", "description": "Computer Science"},
                                             {"code": "MA", "description": "Mathematics"},
                                             {"code": "AN", "description": "Anthropology"},
                                             {"code": "HR", "description": "Human Rights &amp; Human Diversity"}])
        if p.endswith("/searchResults/getClassDetails"):
            crn = dict(httpx.QueryParams(request.content.decode()))["courseReferenceNumber"]
            if crn not in SEATS:
                return httpx.Response(500, text="Ambiguous method overloading")
            return httpx.Response(200, text='<span id="subject">Computer Science</span>'
                                            '<span id="courseNumber" style="display:none;">212</span>')
        if p.endswith("/term/search"):
            return httpx.Response(200, json={"fwdURL": "/x"})
        if p.endswith("/classSearch/resetDataForm"):
            self.reset = True
            return httpx.Response(200, text="true")
        if p.endswith("/searchResults/searchResults"):
            q = (request.url.params.get("txt_subject"), request.url.params.get("txt_courseNumber"))
            if not self.reset and self.last:
                q = self.last  # Banner's stale-result behaviour
            self.reset, self.last = False, q
            subj, course = q
            data = []
            if subj == "CP":
                data = [row(c, s, SEATS[c]) for c, s in [("1122", "A"), ("1123", "B")]] + [row("2000", "A", 9, "104")]
                if course:
                    data = [d for d in data if d["courseNumber"] == course]
            return httpx.Response(200, json={"success": True, "totalCount": len(data), "data": data})
        return httpx.Response(404)


fake = FakeLoris()


def fake_client(**_):
    return loris.LorisClient(transport=httpx.MockTransport(fake))


def run(**kw):
    return checker.run_check(client_factory=fake_client, sleep=lambda s: None, **kw)


@pytest.fixture(autouse=True)
def patch(monkeypatch):
    monkeypatch.setattr(main, "LorisClient", fake_client)
    dbmod.init_db()
    with dbmod.SessionLocal() as db:  # fresh database for every test
        for model in (dbmod.Notification, dbmod.Watch, dbmod.Subscriber, dbmod.SectionState):
            db.query(model).delete()
        db.commit()
    for c in (main.terms_cache, main.subject_list_cache, main.subject_cache, main.crn_cache):
        c.data.clear()
    checker._snapshot.clear()
    checker.HEALTH.update(consecutive_failures=0, admin_alerted=False, last_maintenance=float("inf"))
    security.limiter.clear()
    security.reset_admin_failures()
    fake.down = False
    SEATS.update({"1122": 0, "1123": 5})
    sent = []
    patch_state["fail"] = {"n": 0}

    def fake_send(to, subject, text, html_body=None):
        if patch_state["fail"]["n"]:
            patch_state["fail"]["n"] -= 1
            return "Resend 503: try later"
        sent.append((to, subject, text))
        return None
    monkeypatch.setattr(mailer, "send", fake_send)
    yield sent


patch_state = {}


@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


def signup(client, email="a@x.ca", crns=("1122",), **extra):
    return client.post("/api/watch", json={"email": email, "term": "202701", "subject": "CP",
                                           "course": "212", "crns": list(crns), **extra}, headers=extra.pop("headers", None) or {})


def confirm_all():
    """Shortcut for tests: as if every owner clicked their confirmation link."""
    with dbmod.SessionLocal() as db:
        db.query(dbmod.Subscriber).update({"confirmed": True})
        db.query(dbmod.Watch).update({"active": True, "pending_code": None})
        db.commit()


def link_from(sent_item):
    return sent_item[2].split("http://localhost:8000")[1].split()[0]


# ---------------- core behaviour ----------------
def test_client_resets_between_searches():
    with fake_client() as c:
        assert {s["crn"] for s in c.search_course("202701", "CP", "212")} == {"1122", "1123"}
        assert c.search_course("202701", "CP", "999") == []  # would be stale 212 rows without reset
        s = c.search_course("202701", "CP", "212")[0]
        assert s["meetings"] == "MW 2:30pm-3:50pm" and s["instructor"] == "Li Wei"
        assert len(c.search_subject("202701", "CP")) == 3


def test_terms_hide_view_only(client):
    assert [t["code"] for t in client.get("/api/terms").json()] == ["202701"]


def test_full_flow(client, patch):
    sent = patch
    r = signup(client, "Ana@MyLaurier.ca")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "check_email"
    assert len(sent) == 1 and "Confirm" in sent[0][1] and "CP 212 A" in sent[0][2]
    confirm_link = link_from(sent[0])
    token = confirm_link.split("token=")[1].split("&")[0]

    SEATS["1122"] = 3  # unconfirmed subscribers are never checked
    assert run()["subjects"] == 0
    SEATS["1122"] = 0

    assert client.get(confirm_link, follow_redirects=False).status_code == 303
    assert run()["queued"] == 0           # still full
    SEATS["1122"] = 2
    res = run()
    assert (res["subjects"], res["opened"], res["queued"], res["sent"]) == (1, 1, 1, 1)
    assert "Seat open: CP 212 A" in sent[-1][1] and "2 of 50" in sent[-1][2]
    assert run()["queued"] == 0           # stays open -> no repeat
    SEATS["1122"] = 0; run()
    SEATS["1122"] = 1
    assert run()["queued"] == 1           # re-opens -> alert again

    m = client.get(f"/api/manage?token={token}").json()
    assert m["email"] == "ana@mylaurier.ca" and m["watches"][0]["seats_available"] == 1
    wid = m["watches"][0]["id"]
    assert client.post("/api/manage/remove", json={"token": token, "watch_id": wid}).status_code == 200
    assert client.post("/api/manage/remove", json={"token": token}).status_code == 200
    assert client.get(f"/api/manage?token={token}").status_code == 404


def test_one_request_per_subject_for_many_students(client, patch):
    sent = patch
    SEATS.update({"1122": 0, "1123": 0})
    for i in range(5):
        signup(client, f"s{i}@x.ca", ("1122", "1123"))
    confirm_all()
    fake.calls.clear()
    SEATS["1123"] = 4
    sent.clear()
    res = run()
    assert fake.calls.count("/register/ssb/searchResults/searchResults") == 1
    assert res["queued"] == 5 and res["sent"] == 5 and len(sent) == 5


def test_crn_lookup(client):
    r = client.get("/api/crn?term=202701&crn=1123")
    assert r.status_code == 200 and r.json()["section"] == "B" and r.json()["subject"] == "CP"
    assert client.get("/api/crn?term=202701&crn=5555").status_code == 404
    assert client.get("/api/crn?term=202701&crn=abc").status_code == 400


def test_alerts_are_logged_then_sent_with_retry(client, patch):
    sent = patch
    SEATS["1122"] = 0
    signup(client, "r@x.ca")
    confirm_all()
    SEATS["1122"] = 1
    patch_state["fail"]["n"] = 1  # Resend is down for the first attempt
    res = run()
    assert res["queued"] == 1 and res["sent"] == 0 and res["failed"] == 1
    res = run()
    assert res["queued"] == 0 and res["sent"] == 1 and "Seat open" in sent[-1][1]
    with dbmod.SessionLocal() as db:
        n = db.query(dbmod.Notification).filter_by(kind="alert", to_email="r@x.ca").one()
        assert n.status == "sent" and n.attempts == 2


def test_validation(client):
    assert signup(client, "nope").status_code == 400
    assert client.get("/api/sections?term=abc&subject=CP&course=212").status_code == 400
    assert signup(client, "a@b.ca", ("9999",)).status_code == 400
    assert client.get("/api/manage?token=wrong").status_code == 404


# ---------------- security ----------------
def test_searches_reuse_one_subject_fetch(client):
    fake.calls.clear()
    for course in ("212", "104", "999", "212", "300"):
        assert client.get(f"/api/sections?term=202701&subject=CP&course={course}").status_code == 200
    # five different course searches -> one LORIS search request
    assert fake.calls.count("/register/ssb/searchResults/searchResults") == 1


def test_unknown_subject_never_reaches_loris(client):
    client.get("/api/sections?term=202701&subject=CP&course=212")  # warm the subject list
    fake.calls.clear()
    r = client.get("/api/sections?term=202701&subject=ZZ&course=101")
    assert r.status_code == 400 and "isn't a Laurier subject" in r.json()["detail"]
    assert "/register/ssb/searchResults/searchResults" not in fake.calls


def test_closed_term_rejected(client):
    assert client.get("/api/sections?term=202601&subject=CP&course=212").status_code == 400


def test_checker_snapshot_serves_student_searches(client):
    signup(client, "a@x.ca"); confirm_all(); run()
    fake.calls.clear()
    assert client.get("/api/sections?term=202701&subject=CP&course=104").status_code == 200
    assert "/register/ssb/searchResults/searchResults" not in fake.calls


def test_lookup_rate_limit(client):
    codes = [client.get("/api/sections?term=202701&subject=CP&course=212").status_code for _ in range(35)]
    assert codes.count(200) == 30 and codes[-1] == 429


def test_spoofed_forwarded_for_doesnt_bypass_limits(client, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    codes = [client.get("/api/sections?term=202701&subject=CP&course=212",
                        headers={"x-forwarded-for": f"6.6.6.{i}, 9.9.9.9"}).status_code for i in range(35)]
    assert 429 in codes  # fake first hop changes every time; real (last) hop is the same


def test_global_loris_budget(client, monkeypatch):
    tiny = loris.RequestBudget(rate=0.001, burst=2)
    monkeypatch.setattr(main, "LorisClient",
                        lambda **kw: loris.LorisClient(transport=httpx.MockTransport(fake), budget=tiny, max_wait=0))
    r = client.get("/api/terms")  # 1 token
    assert r.status_code == 200
    r = client.get("/api/sections?term=202701&subject=CP&course=212")  # needs several more
    assert r.status_code == 503 and "Try again" in r.json()["detail"]


def test_new_email_cap_per_ip(client):
    codes = [signup(client, f"bot{i}@x.ca").status_code for i in range(7)]
    assert codes[:5] == [200] * 5 and codes[5] == 429


def test_daily_confirmation_cap(client, monkeypatch, patch):
    monkeypatch.setattr(main, "CONFIRM_EMAILS_PER_DAY", 2)
    assert signup(client, "a@x.ca").status_code == 200
    assert signup(client, "b@x.ca").status_code == 200
    r = signup(client, "c@x.ca")
    assert r.status_code == 503
    with dbmod.SessionLocal() as db:
        assert db.query(dbmod.Subscriber).filter_by(email="c@x.ca").count() == 0


def test_turnstile_required_when_configured(client, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET", "s")
    assert signup(client, "a@x.ca").status_code == 400  # no captcha token
    monkeypatch.setattr(security.httpx, "post", lambda *a, **k: httpx.Response(200, json={"success": False}))
    assert signup(client, "a@x.ca", captcha="bad").status_code == 400
    monkeypatch.setattr(security.httpx, "post", lambda *a, **k: httpx.Response(200, json={"success": True}))
    assert signup(client, "a@x.ca", captcha="good").status_code == 200


def test_security_headers(client):
    h = client.get("/").headers
    assert "frame-ancestors 'none'" in h["content-security-policy"]
    assert "'unsafe-inline'" not in h["content-security-policy"].split("script-src")[1].split(";")[0]
    assert h["x-frame-options"] == "DENY" and h["referrer-policy"] == "no-referrer"
    assert h["x-content-type-options"] == "nosniff"
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/api/manage?token=x").headers["cache-control"] == "no-store"


def test_no_inline_scripts():
    for page in ("index.html", "manage.html", "admin.html"):
        html = (main.STATIC / page).read_text()
        assert "<script>" not in html and " onclick=" not in html


def test_big_body_rejected(client):
    r = client.post("/api/watch", content=b"x" * 20000, headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_tokens_redacted_from_logs():
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s"', ("1.2.3.4", "GET", "/confirm?token=SECRET123"), None)
    security.RedactTokens().filter(rec)
    assert "SECRET123" not in rec.getMessage() and "token=[redacted]" in rec.getMessage()


def test_admin(client, monkeypatch):
    assert client.get("/api/admin/overview").status_code == 404   # off without password
    monkeypatch.setenv("ADMIN_PASSWORD", "short")
    assert client.get("/admin").status_code == 404                 # weak password = still off
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN_PW)
    assert client.get("/api/admin/overview", headers={"x-admin-key": "no"}).status_code == 401
    d = client.get("/api/admin/overview", headers={"x-admin-key": ADMIN_PW}).json()
    assert "requests" in d and "log" in d
    assert client.post("/api/admin/run-check", headers={"x-admin-key": ADMIN_PW}).status_code == 200


def test_admin_bruteforce_lockout(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN_PW)
    codes = [client.get("/api/admin/overview", headers={"x-admin-key": f"guess{i}"}).status_code for i in range(12)]
    assert codes[:10] == [401] * 10 and codes[10] == 429
    # even the right password is refused while locked out
    assert client.get("/api/admin/overview", headers={"x-admin-key": ADMIN_PW}).status_code == 429


# ---------------- reliability ----------------
def test_admin_emailed_when_loris_keeps_failing(client, monkeypatch, patch):
    sent = patch
    monkeypatch.setenv("ADMIN_EMAIL", "me@x.ca")
    signup(client, "a@x.ca"); confirm_all()
    fake.down = True
    for _ in range(checker.FAILURES_BEFORE_ADMIN_ALERT):
        res = run()
    assert res["errors"] and any(to == "me@x.ca" and "failing" in subj for to, subj, _ in sent)
    n_before = len(sent)
    run()  # still failing -> no second alert
    assert len(sent) == n_before
    fake.down = False
    run()
    assert "recovered" in sent[-1][1]


def test_maintenance_cleans_up(client):
    signup(client, "old@x.ca")
    signup(client, "new@x.ca")
    with dbmod.SessionLocal() as db:
        old = db.query(dbmod.Subscriber).filter_by(email="old@x.ca").one()
        old.created_at = dbmod.now() - timedelta(hours=72)
        new = db.query(dbmod.Subscriber).filter_by(email="new@x.ca").one()
        new.confirmed = True
        db.query(dbmod.Watch).filter_by(subscriber_id=new.id).update({"active": True})
        db.add(dbmod.Watch(subscriber_id=new.id, term="202601", term_desc="Winter 2026", crn="1",
                           subject="CP", course_number="1", section="A", title="old term"))
        db.commit()
    with dbmod.SessionLocal() as db:   # a stranger's request that was never approved
        sub = db.query(dbmod.Subscriber).filter_by(email="new@x.ca").one()
        db.add(dbmod.Watch(subscriber_id=sub.id, term="202701", term_desc="Winter 2027", crn="1123",
                           subject="CP", course_number="212", section="B", title="x", active=False,
                           created_at=dbmod.now() - timedelta(hours=72)))
        db.commit()
    checker.maintenance(fake_client)
    with dbmod.SessionLocal() as db:
        assert db.query(dbmod.Subscriber).filter_by(email="old@x.ca").count() == 0
        assert db.query(dbmod.Watch).filter_by(active=False).count() == 0
        assert db.query(dbmod.Watch).filter_by(term="202601").count() == 0
        assert db.query(dbmod.Watch).filter_by(term="202701").count() == 1


def test_subject_list_and_search(client):
    allsubs = client.get("/api/subjects?term=202701").json()
    assert [x["code"] for x in allsubs] == ["AN", "CP", "HR", "MA"]           # sorted by name
    assert allsubs[2]["description"] == "Human Rights & Human Diversity"      # &amp; decoded
    assert [x["code"] for x in client.get("/api/subjects?term=202701&q=hr").json()] == ["HR"]  # not antHRopology
    assert [x["code"] for x in client.get("/api/subjects?term=202701&q=sci").json()] == ["CP"]


def test_stranger_cannot_add_alerts_to_someones_email(client, patch):
    sent = patch
    # The real owner signs up and confirms.
    signup(client, "victim@x.ca", ("1122",))
    owner_token = link_from(sent[-1]).split("token=")[1].split("&")[0]
    client.get(link_from(sent[-1]), follow_redirects=False)
    sent.clear()

    # A stranger types the victim's email and picks a section.
    with dbmod.SessionLocal() as db:   # (let the 10-minute email throttle pass)
        db.query(dbmod.Subscriber).update({"last_confirm_sent": None}); db.commit()
    r = signup(client, "victim@x.ca", ("1123",))
    assert r.json()["status"] == "check_email"            # nothing says "confirmed"/"already watching"
    with dbmod.SessionLocal() as db:
        w = db.query(dbmod.Watch).filter_by(crn="1123").one()
        assert w.active is False                           # not live
    # ...so a seat opening in it sends the victim nothing.
    SEATS["1123"] = 0; run(); SEATS["1123"] = 3
    assert run()["queued"] == 0
    # The victim got one email that lists exactly what the stranger asked for.
    assert len(sent) == 1 and "CP 212 B" in sent[0][2] and "wasn't you" in sent[0][2]

    # The answer is identical for a brand-new email (no way to probe who's signed up).
    assert signup(client, "brandnew@x.ca", ("1123",)).json() == r.json()

    # The owner, from their own browser (has the token), adds directly.
    r = signup(client, "victim@x.ca", ("1123",), token=owner_token)
    assert r.json()["status"] == "added" and r.json()["added"] == 1
    # A wrong token is treated like a stranger.
    assert signup(client, "victim@x.ca", ("1122",), token="nope").json()["status"] == "check_email"


def test_confirm_link_turns_on_only_the_listed_sections(client, patch):
    sent = patch
    signup(client, "o@x.ca", ("1122",))
    first = link_from(sent[-1])
    with dbmod.SessionLocal() as db:
        db.query(dbmod.Subscriber).update({"last_confirm_sent": None}); db.commit()
    signup(client, "o@x.ca", ("1123",))        # a second request = a new email, new code
    second = link_from(sent[-1])
    assert "CP 212 A" in sent[-1][2] and "CP 212 B" in sent[-1][2]
    # The old link no longer turns anything on
    r = client.get(first, follow_redirects=False)
    assert "stale=1" in r.headers["location"]
    with dbmod.SessionLocal() as db:
        assert db.query(dbmod.Watch).filter_by(active=True).count() == 0
    r = client.get(second, follow_redirects=False)
    assert "confirmed=1" in r.headers["location"]
    with dbmod.SessionLocal() as db:
        assert db.query(dbmod.Watch).filter_by(active=True).count() == 2


def test_strangers_cannot_fill_the_owners_list(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_WATCHES_PER_EMAIL", 1)
    signup(client, "full@x.ca", ("1122", "1123"))
    with dbmod.SessionLocal() as db:
        assert db.query(dbmod.Watch).filter_by(active=False).count() == 1   # capped, oldest dropped


def test_access_link_for_returning_students(client, patch):
    sent = patch
    # Unknown email: same answer, no email (can't be used to probe who's signed up)
    r = client.post("/api/access-link", json={"email": "nobody@x.ca"})
    assert r.status_code == 200 and r.json()["ok"] and not sent
    # Unconfirmed student gets the confirm link (clicking it proves they own the email)
    signup(client, "ret@x.ca"); sent.clear()
    client.post("/api/access-link", json={"email": "RET@x.ca"})
    assert len(sent) == 1 and "/confirm?token=" in sent[0][2]
    # Asking again within 10 minutes sends nothing more
    client.post("/api/access-link", json={"email": "ret@x.ca"})
    assert len(sent) == 1
    # Confirmed student gets the manage link
    confirm_all()
    with dbmod.SessionLocal() as db:
        db.query(dbmod.Notification).filter_by(kind="access").delete(); db.commit()
    client.post("/api/access-link", json={"email": "ret@x.ca"})
    assert "/manage?token=" in sent[-1][2] and "alerts link" in sent[-1][1]


def test_access_link_rate_limited(client):
    codes = [client.post("/api/access-link", json={"email": f"p{i}@x.ca"}).status_code for i in range(7)]
    assert codes[:5] == [200] * 5 and codes[5] == 429


def test_gmail_api_sending(monkeypatch):
    import base64, email
    monkeypatch.setenv("GMAIL_CLIENT_ID", "cid"); monkeypatch.setenv("GMAIL_CLIENT_SECRET", "cs")
    monkeypatch.setenv("GMAIL_REFRESH_TOKEN", "rt"); monkeypatch.setenv("EMAIL_FROM", "Hawkeye <hawkeye.alerts.waterloo@gmail.com>")
    mailer._gmail_token.update(value=None, expires=0)
    calls = []

    def fake_post(url, **kw):
        calls.append((url, kw))
        if "oauth2" in url:
            return httpx.Response(200, json={"access_token": "AT", "expires_in": 3600})
        return httpx.Response(200, json={"id": "m1"})
    monkeypatch.setattr(mailer.httpx, "post", fake_post)
    assert mailer.provider() == "gmail" and mailer.is_configured()
    err = mailer._send_gmail("s@x.ca", "Seat open: CP 212 A", "2 of 50 seats open", "<p>2 of 50</p>")
    assert err is None
    assert calls[0][1]["data"]["grant_type"] == "refresh_token"
    url, kw = calls[1]
    assert url.endswith("/users/me/messages/send") and kw["headers"]["Authorization"] == "Bearer AT"
    msg = email.message_from_bytes(base64.urlsafe_b64decode(kw["json"]["raw"]))
    assert msg["To"] == "s@x.ca" and "hawkeye.alerts.waterloo@gmail.com" in msg["From"]
    assert msg["Subject"] == "Seat open: CP 212 A" and msg.is_multipart()
    # Second send reuses the cached access token (no new sign-in call)
    mailer._send_gmail("t@x.ca", "Hi", "x", "<p>x</p>")
    assert sum(1 for u, _ in calls if "oauth2" in u) == 1


def test_gmail_bad_refresh_token_is_a_retryable_error(monkeypatch):
    monkeypatch.setenv("GMAIL_CLIENT_ID", "cid"); monkeypatch.setenv("GMAIL_CLIENT_SECRET", "cs")
    monkeypatch.setenv("GMAIL_REFRESH_TOKEN", "revoked")
    mailer._gmail_token.update(value=None, expires=0)
    monkeypatch.setattr(mailer.httpx, "post", lambda url, **kw: httpx.Response(400, json={"error": "invalid_grant"}))
    err = mailer._send_gmail("s@x.ca", "x", "x", "x")
    assert err and "Gmail sign-in failed" in err and "invalid_grant" in err


def test_privacy_page(client):
    r = client.get("/privacy")
    assert r.status_code == 200 and "Deleting your data" in r.text and "<script>" not in r.text
    assert 'href="/privacy"' in client.get("/").text


def test_contacts_tip(client, monkeypatch, patch):
    sent = patch
    assert client.get("/api/config").json()["sender_email"] is None   # test mode: no tip
    monkeypatch.setenv("GMAIL_CLIENT_ID", "a"); monkeypatch.setenv("GMAIL_CLIENT_SECRET", "b")
    monkeypatch.setenv("GMAIL_REFRESH_TOKEN", "c"); monkeypatch.setenv("EMAIL_FROM", "Hawkeye <hawkeye.alerts.waterloo@gmail.com>")
    assert client.get("/api/config").json()["sender_email"] == "hawkeye.alerts.waterloo@gmail.com"
    signup(client, "tip@x.ca")
    assert "add hawkeye.alerts.waterloo@gmail.com to your contacts" in sent[-1][2]
