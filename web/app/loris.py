"""
Client for LORIS's public "Browse Classes" search (Ellucian Banner 9).

No login needed: these are the same JSON endpoints the guest class search
page calls. That means no Playwright, no session.json and no MFA. The
server never touches anyone's Laurier account.

Banner quirks handled here:
  * The search term is stored server-side in the session cookie, so we POST
    term/search before searching.
  * searchResults returns the *previous* query's results unless
    classSearch/resetDataForm is called first. We reset before every search.
"""

import html
import logging
import re
import threading
import time

import httpx

import os

BASE = "https://loris.wlu.ca/register/ssb"
_contact = os.environ.get("LORIS_CONTACT_EMAIL", "").strip()
USER_AGENT = "SeatWatch/1.0 (student-run seat notifier" + (f"; {_contact}" if _contact else "") + ")"
log = logging.getLogger(__name__)


class LorisError(Exception):
    pass


class LorisBusy(LorisError):
    """The site-wide LORIS request budget is used up right now."""


class RequestBudget:
    """Token bucket shared by the WHOLE app (web lookups + checker), so no
    amount of traffic to our site can make us send LORIS more than RATE
    requests/second. That stops anyone using Seat Watch to flood LORIS."""

    def __init__(self, rate, burst):
        self.rate, self.capacity = rate, burst
        self.tokens, self.updated = float(burst), time.monotonic()
        self.lock = threading.Lock()

    def acquire(self, max_wait):
        deadline = time.monotonic() + max_wait
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                wait = (1 - self.tokens) / self.rate
            if time.monotonic() + wait > deadline:
                raise LorisBusy("LORIS request budget exhausted")
            time.sleep(wait)


BUDGET = RequestBudget(rate=float(os.environ.get("LORIS_MAX_RPS", "1")),
                       burst=int(os.environ.get("LORIS_BURST", "5")))


def _fmt_time(t):
    if not t or len(t) != 4:
        return ""
    h, m = int(t[:2]), t[2:]
    suffix = "am" if h < 12 else "pm"
    return f"{(h - 1) % 12 + 1}:{m}{suffix}"


def _meetings(row):
    out = []
    for mf in row.get("meetingsFaculty") or []:
        mt = mf.get("meetingTime") or {}
        days = "".join(
            code for day, code in [("monday", "M"), ("tuesday", "T"), ("wednesday", "W"),
                                   ("thursday", "R"), ("friday", "F"), ("saturday", "S"),
                                   ("sunday", "U")] if mt.get(day)
        )
        if days and mt.get("beginTime"):
            out.append(f"{days} {_fmt_time(mt['beginTime'])}-{_fmt_time(mt.get('endTime'))}")
    return ", ".join(out) or "TBA"


def normalize_section(row):
    faculty = row.get("faculty") or []
    instructor = next((f["displayName"] for f in faculty if f.get("primaryIndicator")),
                      faculty[0]["displayName"] if faculty else "TBA")
    seats = row.get("seatsAvailable")
    u = lambda v: html.unescape(v) if isinstance(v, str) else v  # LORIS sends "&amp;" etc.
    return {
        "term": row.get("term"),
        "term_desc": u(row.get("termDesc")),
        "crn": row.get("courseReferenceNumber"),
        "subject": row.get("subject"),
        "subject_desc": u(row.get("subjectDescription")),
        "course_number": row.get("courseNumber"),
        "section": row.get("sequenceNumber"),
        "title": u(row.get("courseTitle")),
        "type": u(row.get("scheduleTypeDescription")),
        "campus": u(row.get("campusDescription")),
        "instructor": u(instructor),
        "meetings": _meetings(row),
        "seats_available": seats,
        "seats_total": row.get("maximumEnrollment"),
        "enrolled": row.get("enrollment"),
        "wait_available": row.get("waitAvailable"),
        "wait_total": row.get("waitCapacity"),
        "is_open": bool(seats and seats > 0),
    }


class LorisClient:
    """One guest Banner session. Not safe to share across threads, so
    each call site creates its own (they are cheap)."""

    def __init__(self, timeout=20.0, transport=None, max_wait=5.0, budget=None):
        """max_wait: how long to wait for the shared request budget. Web
        lookups use a short wait (fail fast with 'busy'); the checker waits longer."""
        budget = budget or BUDGET

        def take_token(request):
            budget.acquire(max_wait)

        self.http = httpx.Client(
            base_url=BASE, timeout=timeout, follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            transport=transport, event_hooks={"request": [take_token]},
        )
        self.sid = f"lsw{int(time.time() * 1000)}"
        self._term = None

    def close(self):
        self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _json(self, resp):
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError as e:
            raise LorisError(f"LORIS returned non-JSON from {resp.request.url}") from e

    def get_terms(self, max_terms=12):
        data = self._json(self.http.get("/classSearch/getTerms", params={
            "searchTerm": "", "offset": 1, "max": max_terms}))
        return [{"code": t["code"], "description": html.unescape(t["description"]),
                 "view_only": "view only" in t["description"].lower()} for t in data]

    def get_subjects(self, term, query, max_results=15):
        data = self._json(self.http.get("/classSearch/get_subject", params={
            "searchTerm": query, "term": term, "offset": 1, "max": max_results,
            "uniqueSessionId": self.sid}))
        return [{"code": s["code"], "description": html.unescape(s["description"])} for s in data]

    def get_all_subjects(self, term):
        """Every subject code for a term (about 107), for validating input."""
        return self.get_subjects(term, "", max_results=500)

    def _set_term(self, term):
        if self._term == term:
            return
        self.http.post("/term/search", params={"mode": "search"},
                       data={"term": term, "studyPath": "", "studyPathText": "",
                             "startDatepicker": "", "endDatepicker": "",
                             "uniqueSessionId": self.sid}).raise_for_status()
        self._term = term

    def _search(self, term, subject, course_number=None, page_size=500):
        self._set_term(term)
        rows, offset = [], 0
        while True:
            self.http.post("/classSearch/resetDataForm").raise_for_status()
            params = {"txt_subject": subject, "txt_term": term, "startDatepicker": "",
                      "endDatepicker": "", "uniqueSessionId": self.sid, "pageOffset": offset,
                      "pageMaxSize": page_size, "sortColumn": "subjectDescription",
                      "sortDirection": "asc"}
            if course_number:
                params["txt_courseNumber"] = course_number
            data = self._json(self.http.get("/searchResults/searchResults", params=params))
            if not data.get("success", True):
                raise LorisError(f"Search failed for {subject} {course_number or ''} ({term})")
            page = data.get("data") or []
            rows += page
            offset += len(page)
            if not page or offset >= (data.get("totalCount") or 0) or offset >= 3000:
                break
        # Defensive: never trust a stale result set for a different query.
        rows = [r for r in rows if r.get("subject") == subject and (
            course_number is None or str(r.get("courseNumber")).lower() == str(course_number).lower())]
        return [normalize_section(r) for r in rows]

    def search_subject(self, term, subject):
        """Every section of a subject in one term (CP is ~93 sections = 1 request)."""
        return self._search(term, subject)

    def search_course(self, term, subject, course_number):
        """All sections of one course in one term, normalized."""
        return self._search(term, subject, course_number, page_size=100)


    def crn_details(self, term, crn):
        """One request: CRN -> (subject name, course number), or None if unknown."""
        r = self.http.post("/searchResults/getClassDetails",
                           data={"term": term, "courseReferenceNumber": crn})
        if r.status_code >= 500:
            return None  # Banner 500s on unknown CRNs
        r.raise_for_status()
        subj_name, number = _span(r.text, "subject"), _span(r.text, "courseNumber")
        return (subj_name, number) if subj_name and number else None

    def lookup_crn(self, term, crn):
        """Find one section by CRN. LORIS's search ignores CRN filters, so:
        getClassDetails (CRN -> subject name + course number) -> map the
        subject name to its code -> normal course search -> pick the CRN.
        Returns a normalized section dict, or None if the CRN doesn't exist."""
        r = self.http.post("/searchResults/getClassDetails",
                           data={"term": term, "courseReferenceNumber": crn})
        if r.status_code >= 500:
            return None  # Banner 500s on unknown CRNs
        r.raise_for_status()
        subj_name = _span(r.text, "subject")
        number = _span(r.text, "courseNumber")
        if not subj_name or not number:
            return None
        matches = self.get_subjects(term, subj_name, max_results=30)
        codes = [s["code"] for s in matches if s["description"].strip().lower() == subj_name.lower()]
        for code in codes or [s["code"] for s in matches]:
            for s in self.search_course(term, code, number):
                if s["crn"] == str(crn):
                    return s
        return None


def _span(html_text, span_id):
    m = re.search(rf'id="{span_id}"[^>]*>\s*([^<]+?)\s*<', html_text)
    return html.unescape(m.group(1)) if m else None


class TTLCache:
    """Tiny in-memory cache so 50 students searching CP 104 at once only
    cost LORIS one request per minute."""

    def __init__(self, ttl):
        self.ttl, self.data, self.lock = ttl, {}, threading.Lock()

    def get_or_set(self, key, fn):
        now = time.time()
        with self.lock:
            hit = self.data.get(key)
            if hit and now - hit[0] < self.ttl:
                return hit[1]
        value = fn()
        with self.lock:
            self.data[key] = (now, value)
        return value
