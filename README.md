# LORIS Seat Watcher

Get an email the moment a seat opens in a full course at Wilfrid Laurier.

LORIS, Laurier's registration system (Ellucian Banner), only shows whether a section has seats when you search for it by hand. This tool keeps one logged-in browser session open, re-checks your list of courses on a timer, and emails you only when a section goes from full to open. You don't get an email on every check.

Built with Python and Playwright for my own use during course registration (2026).

## Features

- **One-time manual login, then hands-off.** You sign in yourself (password and MFA push) once. The session is saved and reused, so the tool never sees or stores your password.
- **Batch checking from a config file.** List courses in `courses.json`, optionally pinned to a term. Courses without a term are checked in each default term (`DEFAULT_TERMS_TO_CHECK`) that's currently open for registration.
- **Alerts only on changes.** Seat state is saved to `state.json`, so you get one email when a section opens and nothing on later checks. Restarting the script doesn't resend old alerts.
- **Seat parsing.** Banner's status text, such as `"55 of 200 seats remain. 20 of 20 waitlist seats remain."` or `"FULL"`, becomes structured data: open or full, seats, capacity and waitlist.
- **Handles Banner's quirks:**
  - **Single-session lock.** Banner shows "Multiple sessions open" if a session is reopened too quickly. The tool keeps one browser page alive for the whole run instead of relaunching it every time, which avoids the error. If the dialog appears anyway, the tool detects and clears it.
  - **Cookie rotation.** `session.json` is re-saved with the latest cookies so the session doesn't go stale.
  - **SSO expiry.** MFA can't (and shouldn't) be automated, so when the login expires the tool sends a single "please log in again" email and keeps retrying quietly.
- **Resilient by design.** A failure on one course is logged and skipped rather than ending the run. Logs go to a rotating file capped at 2 MB × 3. An optional `--debug` flag saves a screenshot and the page HTML when a step fails.
- **Email through Gmail SMTP** with an App Password, never your real Gmail password.

## How it works

```
phase0_login.py ──► session.json (your cookies, gitignored)
                          │
                          ▼
phase4_loop.py ── every N seconds ──► select term ► search subject + course
     │                                      │
     │                       parse_seats() for every section (CRN)
     │                                      │
     └── compare with state.json ──► newly open? ──► notifier.send_email()
```

| File | Purpose |
|---|---|
| `phase0_login.py` | Opens a real browser so you can log in yourself; saves `session.json` |
| `phase1_check_course.py` | One-off check of a single course |
| `phase2_check_courses.py` | One pass over every course in `courses.json`, in a single session |
| `phase4_loop.py` | The watcher: repeats phase 2 on an interval, tracks state, sends alerts |
| `loris_common.py` | Shared Playwright logic: term and subject selection, search, seat parsing, session handling, logging |
| `notifier.py` | Gmail SMTP email sender |

## Getting started

Run this on your own computer, since the login step opens a visible browser window.

```bash
git clone https://github.com/AhmedANafees/lorisClassRegestrationChecker.git
cd lorisClassRegestrationChecker
python3 -m venv venv
source venv/bin/activate            # Windows: venv\Scripts\activate
pip install -r requirements.txt
python3 -m playwright install chromium

cp .env.example .env                # then fill in your Gmail sender, App Password and recipient
```

1. **Log in once:**
   ```bash
   python3 phase0_login.py
   ```
   Sign in as usual. When you see the LORIS dashboard, press Enter in the terminal.
2. **List your courses** in `courses.json`:
   ```json
   [
     {"subject": "Computer Science", "course": "212"},
     {"subject": "Computer Science", "course": "400v", "term": "Winter 2027"}
   ]
   ```
3. **Check once, or start watching:**
   ```bash
   python3 phase1_check_course.py --term "Winter 2027" --subject "Computer Science" --course 212
   python3 phase4_loop.py --interval 300      # check every 5 minutes
   ```
   While the watcher is waiting between checks, press Enter to log out and stop.

## Responsible use

- This tool is for watching your own registration. It only reads seat counts and never registers you or changes anything in LORIS.
- Keep the interval reasonable. The default is 5 minutes, and polling more often doesn't help much while adding load to a university system.
- `session.json`, `.env`, `state.json`, logs and debug captures hold personal data and are gitignored. Never commit them.
- Review Laurier's acceptable-use policy before running any automation against university systems.

## Next steps

- Text or push notifications (Twilio or ntfy) alongside email
- Optional auto-registration once a seat opens, which would need care around Banner's registration rules
- Package it as a single command (`loris-watch`) with a setup wizard for `courses.json`
