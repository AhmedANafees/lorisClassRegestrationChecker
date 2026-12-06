"""
Local testing only: makes Seat Watch think every watched section is FULL,
so the next "Run check now" sends a "Seat open" alert for any section that
really has seats on LORIS.

Run from the web folder, with the venv active:
    python scripts\fake_opening.py
"""
import sqlite3
import sys

db = sqlite3.connect("seatwatch.db")
rows = db.execute(
    "select w.subject, w.course_number, w.section, w.crn, s.seats_available "
    "from watches w join subscribers u on u.id = w.subscriber_id "
    "left join section_state s on s.term = w.term and s.crn = w.crn "
    "where u.confirmed = 1").fetchall()
if not rows:
    sys.exit("No confirmed watches yet. Sign up and confirm your email first.")

will_fire = [r for r in rows if (r[4] or 0) > 0]
db.execute("update section_state set is_open = 0")
db.commit()

print("Marked every section as full.")
if will_fire:
    print("These should alert when you click 'Run check now' in /admin:")
    for subj, num, sec, crn, seats in will_fire:
        print(f"  {subj} {num} section {sec} (CRN {crn}), {seats} seats open at last check")
else:
    print("But every section you watch is really full, so nothing will alert.")
    print("Watch a section that has open seats (e.g. BU 111 section 13), then run this again.")
