"""
Standalone trial-booking reminder script. Runs once and exits - meant to be
triggered by Railway's Cron Job feature, NOT by the gunicorn web dyno.

Why a separate service rather than an in-process scheduler (APScheduler etc.):
app.py runs under `gunicorn --workers 4 --threads 4`, so anything scheduled
inside the Flask process would fire once per worker - every parent would get
4 copies of every reminder. A Cron Job service runs this script in its own
one-off container on a schedule, so it fires exactly once per run regardless
of how many workers the web service has.

Railway setup (done in the Railway dashboard, not in this repo):
  1. New service in the same project, deployed from this same repo.
  2. Service type: Cron Job.
  3. Start command: python send_reminders.py
  4. Schedule: every 15 minutes, e.g. "*/15 * * * *"
  5. Same env vars as the web service: DATABASE_URL, TWILIO_ACCOUNT_SID,
     TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER, SMTP_EMAIL, SMTP_PASSWORD.

Idempotency: each trial_bookings row has reminder_24h_sent_at /
reminder_2h_sent_at columns, stamped the moment a reminder is sent. A run
only ever considers rows where the relevant column is still NULL, so running
this every 15 minutes (rather than exactly once at T-24h) is safe - a
booking sitting inside the matching window just gets caught on whichever run
finds it first.

NOT in this slice: no-show re-engagement sequences (day+1/day+3 nudges) -
left for a later pass, same as noted in PR #3.
"""
import os
from datetime import datetime, timedelta, timezone

from models.db import get_conn
from services.messaging import send_sms, render_template, first_name

# How wide a window each run considers around the exact T-24h / T-2h mark.
# Must be wider than the cron interval (15 min) so no booking can fall
# through the gap between two runs.
WINDOW_MINUTES = int(os.environ.get('REMINDER_WINDOW_MINUTES', '20'))


def _utc_now_naive():
    """slot_datetime is a naive TIMESTAMP column (no tz), and the rest of
    this app treats NOW()/CURRENT_DATE as UTC-naive throughout - matching
    that here rather than introducing tz-aware datetimes into one script."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _due_window(hours_ahead):
    now = _utc_now_naive()
    target = now + timedelta(hours=hours_ahead)
    return target - timedelta(minutes=WINDOW_MINUTES), target + timedelta(minutes=WINDOW_MINUTES)


def _send_reminder(conn, cur, booking, template_key, sent_at_column):
    if not booking.get('consent_sms') or not booking.get('phone'):
        # SMS-only for reminders in this slice (email reminders are a
        # straightforward follow-up addition using the same pattern below,
        # left out here to keep this first pass small and testable)
        return False
    slot = booking['slot_datetime'].strftime('%a %d %b, %H:%M')
    _, body, _ = render_template(cur, template_key, first_name=first_name(booking['name']), slot=slot)
    if not body:
        return False
    ok, err = send_sms(booking['phone'], body)
    cur.execute(
        "INSERT INTO lead_activity (lead_id, type, body) VALUES (%s,%s,%s)",
        (booking['lead_id'], 'sms', body if ok else f'Reminder SMS failed ({err}): {body}')
    )
    if ok:
        cur.execute(f"UPDATE trial_bookings SET {sent_at_column}=NOW() WHERE id=%s", (booking['id'],))
    conn.commit()
    return ok


def run():
    conn = get_conn()
    cur = conn.cursor()
    counts = {'24h_sent': 0, '24h_seen': 0, '2h_sent': 0, '2h_seen': 0}

    for label, hours, sent_col, template_key in [
        ('24h', 24, 'reminder_24h_sent_at', 'reminder_24h_sms'),
        ('2h', 2, 'reminder_2h_sent_at', 'reminder_2h_sms'),
    ]:
        start, end = _due_window(hours)
        cur.execute(f"""
            SELECT tb.id, tb.lead_id, tb.slot_datetime, l.name, l.phone, l.consent_sms
            FROM trial_bookings tb
            JOIN leads l ON l.id = tb.lead_id
            WHERE tb.status IN ('booked', 'confirmed')
              AND tb.slot_datetime BETWEEN %s AND %s
              AND tb.{sent_col} IS NULL
        """, (start, end))
        bookings = cur.fetchall()
        counts[f'{label}_seen'] = len(bookings)
        for b in bookings:
            if _send_reminder(conn, cur, b, template_key, sent_col):
                counts[f'{label}_sent'] += 1

    cur.close()
    conn.close()
    print(
        f"[{_utc_now_naive().isoformat()}] Reminder run complete. "
        f"24h window: {counts['24h_seen']} seen, {counts['24h_sent']} sent. "
        f"2h window: {counts['2h_seen']} seen, {counts['2h_sent']} sent."
    )


if __name__ == '__main__':
    run()
