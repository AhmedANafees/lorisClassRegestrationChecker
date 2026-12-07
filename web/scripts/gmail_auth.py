"""
One-time setup: link a Gmail account so Hawkeye can send email through it.

Run on your own computer (not on Railway), from the web folder, venv active:
    python scripts\\gmail_auth.py

It asks for the OAuth Client ID and Client Secret from Google Cloud, opens
your browser to sign in (use the Hawkeye Gmail account), then prints the
three values to paste into Railway's Variables.

The app can ONLY send mail with this permission (gmail.send). It can't read,
delete or search the inbox.
"""
import base64
import hashlib
import http.server
import secrets
import sys
import threading
import urllib.parse
import webbrowser

import httpx

SCOPE = "https://www.googleapis.com/auth/gmail.send"
PORT = 8765
REDIRECT = f"http://127.0.0.1:{PORT}/"


def main():
    print(__doc__)
    client_id = input("Client ID: ").strip()
    client_secret = input("Client secret: ").strip()
    if not client_id or not client_secret:
        sys.exit("Both are needed. Find them in Google Cloud: Google Auth Platform > Clients.")

    state = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})

    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            if q.get("state") == state and ("code" in q or "error" in q):
                result.update(q)
                msg = "Done. You can close this tab and go back to the terminal."
            else:
                msg = "Waiting for Google..."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(msg.encode())

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print("\nOpening your browser. Sign in as the HAWKEYE Gmail account and allow sending email.")
    print("If it doesn't open, paste this link into your browser:\n" + url + "\n")
    webbrowser.open(url)
    while not result:
        threading.Event().wait(0.5)
    server.shutdown()

    if "error" in result:
        sys.exit(f"Google said: {result['error']}")
    r = httpx.post("https://oauth2.googleapis.com/token", timeout=20, data={
        "code": result["code"], "client_id": client_id, "client_secret": client_secret,
        "redirect_uri": REDIRECT, "grant_type": "authorization_code", "code_verifier": verifier})
    if r.status_code >= 300:
        sys.exit(f"Token exchange failed: {r.status_code} {r.text[:300]}")
    refresh = r.json().get("refresh_token")
    if not refresh:
        sys.exit("Google didn't return a refresh token. Remove Hawkeye's access at "
                 "myaccount.google.com/permissions, then run this again.")

    print("Success. Add these to Railway > your app > Variables, then Deploy:\n")
    print(f"GMAIL_CLIENT_ID={client_id}")
    print(f"GMAIL_CLIENT_SECRET={client_secret}")
    print(f"GMAIL_REFRESH_TOKEN={refresh}")
    print("EMAIL_FROM=Hawkeye <hawkeye.alerts.waterloo@gmail.com>")
    print("\nKeep these secret: anyone with them can send email as that account.")


if __name__ == "__main__":
    main()
