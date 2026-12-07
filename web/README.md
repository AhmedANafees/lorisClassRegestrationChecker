# Hawkeye (web version)

A website where any Laurier student can pick a full course section and get an
email when a seat opens. It runs 24/7 in the cloud, so your PC doesn't have to stay on.

**Why no LORIS login anymore:** LORIS's guest "Browse Classes" search returns
live seat counts as JSON. This app reads those public endpoints, so it never
needs anyone's Laurier password, `session.json`, Playwright or MFA. The old
`phase*.py` scripts in the parent folder still work if you want them.

## How it works

```
Student's browser ──> FastAPI web app (Railway) ──> Postgres (Railway)
                          │   background thread, every 3 min:
                          │   1 request per unique course being watched
                          ├──> loris.wlu.ca guest search API
                          └──> Resend ──> email "Seat open: CP 212 A"
```

- `app/loris.py`: LORIS client. It resets Banner's search form before every
  search, because Banner otherwise returns the previous search's results.
- `app/checker.py`: checks per **subject** (one LORIS request returns every CP
  section), and alerts only on a **full → open** change, the same idea as your
  old `state.json`. Students watching 15 different CP courses cost one request.
- `app/security.py`: rate limits, real-IP detection, security headers, CAPTCHA, log redaction.
- `app/main.py`: the API plus email confirm/manage/unsubscribe links, and the admin page.
- `app/mailer.py`: every email is **logged first** in the `notifications`
  table as `pending`, then sent. A failed send is retried on the next cycles
  (up to 5 tries) before it's marked `failed`, so a Resend outage doesn't lose alerts.

## The flow

1. A student opens the site and finds a section, either **by course code**
   (term + subject + course number) or **by CRN**.
2. They tick the sections and enter an email. That's saved as rows in `watches`
   (the monitoring requests), linked to their email in `subscribers`.
3. They click the confirm link in their email. Unconfirmed requests are never checked.
4. Every `CHECK_INTERVAL_SECONDS` the server checks all confirmed requests,
   **logs** an alert for each student whose section went full → open, then sends them.

## Admin page

Set `ADMIN_PASSWORD`, then open `/admin`. It shows every monitoring request
(with watcher counts and current seats), the email log with status and errors,
and a **Run check now** button.
- Safety built in: email confirmation before any alerts, a manage link in
  every email, a limit of 15 sections per email, and per-IP rate limiting.

## Run it locally

```bash
cd web
python -m venv .venv && .venv\Scripts\activate      # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt pytest
pytest                                  # 25 tests, uses a fake LORIS
uvicorn app.main:app --reload           # http://localhost:8000
```

Without `RESEND_API_KEY`, emails print to the terminal instead of sending,
including the confirm link, which you can paste into your browser.

## Deploy on Railway

1. Push this repo to GitHub (it already has an `origin`).
2. In Railway, go to **New Project → Deploy from GitHub repo**, pick it, and set
   **Root Directory** to `web`.
3. In the same project, go to **+ New → Database → PostgreSQL**.
4. In your web service, go to **Variables** and add:
   - `DATABASE_URL` = `${{Postgres.DATABASE_URL}}`
   - `PUBLIC_BASE_URL` = your service URL. First go to **Settings → Networking → Generate Domain**.
   - `RESEND_API_KEY` and `EMAIL_FROM` (see below)
5. Keep it at **1 replica**. The checker runs inside the web process, and two
   replicas would mean double checks and double emails.

`railway.json` already sets the start command and health check.

## Email: free Gmail option

Railway's Hobby plan blocks SMTP, so email goes through an HTTPS API. The free
option sends from a Gmail account through the Gmail API (about 500 emails a day).

1. Go to console.cloud.google.com and create a project called "Hawkeye".
2. **APIs & Services → Library**: enable the **Gmail API**.
3. **Google Auth Platform**:
   - **Branding:** app name "Hawkeye", with your support email.
   - **Audience:** External. Then **Publish app**, so it's "In production".
     Apps left in "Testing" have their sign-in expire after 7 days.
   - **Data Access:** add the scope `.../auth/gmail.send`.
   - **Clients → Create client:** choose **Desktop app**, then copy the Client ID and secret.
4. On your PC, in the `web` folder with the venv active, run `python scripts\gmail_auth.py`.
   Paste the Client ID and secret, then sign in as the Hawkeye Gmail account. You'll see
   "Google hasn't verified this app", which is expected for your own app: click
   **Advanced → Go to Hawkeye**, then allow sending email.
5. Paste the four printed lines into Railway's **Variables** and **Deploy**.

If emails start failing with "Gmail sign-in failed … invalid_grant", the
link was revoked. Run step 4 again and update `GMAIL_REFRESH_TOKEN`.

## Email with Resend (needs your own domain)

1. Sign up at resend.com. The free tier covers 3,000 emails/month and 100/day.
2. **You need a domain you own** to email other students. Without one,
   Resend's test sender `onboarding@resend.dev` can only send to *your own*
   address. A cheap `.ca` or `.xyz` domain works: add it in **Resend → Domains**,
   then copy the DNS records it gives you to your domain registrar.
3. Set `EMAIL_FROM=Laurier Hawkeye <alerts@yourdomain.ca>` and create an API key.

## Settings

| Variable | Default | |
|---|---|---|
| `CHECK_INTERVAL_SECONDS` | 180 | How often to check. Don't go much lower; be kind to LORIS. |
| `MAX_WATCHES_PER_EMAIL` | 15 | |
| `ADMIN_PASSWORD` | (off) | 12+ characters; turns on the `/admin` page |
| `ADMIN_EMAIL` | (none) | Where "LORIS checks are failing" alerts go |
| `LORIS_MAX_RPS` / `LORIS_BURST` | 1 / 5 | Site-wide cap on requests to LORIS |
| `LORIS_CONTACT_EMAIL` | (none) | Added to the User-Agent so Laurier IT can reach you |
| `LOOKUPS_PER_MINUTE` | 30 | Per-IP search limit |
| `NEW_EMAILS_PER_IP_PER_DAY` | 5 | |
| `CONFIRM_EMAILS_PER_DAY` | 300 | Global daily cap |
| `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET` | (off) | Cloudflare Turnstile CAPTCHA |
| `CLIENT_IP_HEADER` | (none) | e.g. `cf-connecting-ip` behind Cloudflare |
| `ALLOWED_EMAIL_DOMAINS` | (any) | e.g. `mylaurier.ca,wlu.ca` to only allow Laurier emails |
| `LORIS_REQUEST_GAP_SECONDS` | 1.5 | Pause between LORIS requests in a check cycle |

## Design notes

The pages follow the rules from the Impeccable and Taste Skill design skills
(the two "anti-AI-slop" tools in the video):

- **One visual direction**: warm paper, ink, and one gold accent (no purple),
  green/red only for seat state. Bricolage Grotesque for text, IBM Plex Mono
  only for data such as CRNs, seat counts and times. Both fonts are bundled in
  `app/static/fonts` (SIL Open Font License), so nothing loads from Google.
- **One animated moment**: the hero shows a section flipping from full to open
  and the alert email arriving. It plays once and has a Replay button, and
  people with reduced motion turned on see the final state with no animation.
- **Technical drawing** in "How it works": LORIS → checker → inbox, with
  dimension lines for timing.
- No small labels above headings, no cards inside cards, and themed focus
  rings, selection and scrollbars. Buttons and tap targets are at least 44px
  tall. It follows the device's light or dark mode.


## Security

**Protecting LORIS (so Laurier never has a reason to block the server)**
- **Site-wide request cap:** the whole app never sends LORIS more than
  `LORIS_MAX_RPS` requests per second (default 1, short bursts of 5). Web
  searches wait at most 4 s for a slot, then answer "try again in a few seconds".
- **Searches are per subject and cached.** The checker's latest results are
  reused first, then a 2-minute subject cache, so random course numbers can't
  create extra LORIS traffic.
- **Bad input is rejected before LORIS.** Unknown subject codes, closed terms
  and malformed CRNs never reach it. Unknown CRNs are cached for 10 minutes.

**Protecting the site**
- **Per-IP limits:** 30 searches a minute, 10 sign-ups per 10 minutes, at most
  5 new emails per IP per day, and 60 manage-link actions per 10 minutes.
- **Global limit:** at most `CONFIRM_EMAILS_PER_DAY` confirmation emails a day
  (default 300), which protects your email domain's reputation.
- **CAPTCHA:** set `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET` (free from
  Cloudflare). It's off until both are set.
- **Real visitor IP:** the last `X-Forwarded-For` hop (Railway's), so faked
  headers can't dodge limits. Behind Cloudflare, set `CLIENT_IP_HEADER=cf-connecting-ip`.
- **Headers:** a strict content security policy with no inline scripts, no
  framing, HSTS, no-referrer, nosniff, and no-store on private pages.
  `/docs` and `/openapi.json` are off.
- **Request bodies over 16 KB are rejected.**
- **Tokens:** 192-bit random values, compared in constant time, and redacted
  from logs (`token=[redacted]`).
- **Admin:** stays off unless `ADMIN_PASSWORD` is 12+ characters. It locks
  after 10 wrong tries per IP, or 30 from anywhere, within 10 minutes. For
  extra safety, also put `/admin` behind Cloudflare Access.

**Housekeeping and monitoring**
- Every hour: unconfirmed sign-ups older than 48 h, watches for terms that have
  closed, and email-log rows older than 60 days are deleted.
- If `ADMIN_EMAIL` is set, you get an email after 5 failed check cycles in a
  row, and another when checks recover. The admin page shows each failed subject.
