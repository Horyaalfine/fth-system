"""
Shared SMS/email helpers for the lead/trial-booking layer.

Deliberately best-effort: every function here returns (ok, error) instead of
raising, so a misconfigured or down provider never breaks the HTTP request
that triggered it (a parent booking a trial lesson should never get a 500
because Twilio is briefly unreachable). Callers log the outcome to
lead_activity for visibility instead of surfacing it to the caller.

Reuses the same SMTP_EMAIL/SMTP_PASSWORD env vars and smtp.gmail.com setup
already used for announcement emails in routes/api.py, so no new email
infrastructure/credentials are needed - just the existing ones.

Message wording lives in the message_templates table (seeded in
models/db.py) rather than hardcoded here, so staff can tweak copy without a
redeploy.
"""
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

try:
    from twilio.rest import Client as TwilioClient
except ImportError:
    TwilioClient = None


def send_email(to_email, subject, body_text, to_name=None, sender_name='Fine Tutors'):
    """Returns (ok: bool, error: str|None). Never raises."""
    smtp_email = os.environ.get('SMTP_EMAIL', '')
    smtp_password = os.environ.get('SMTP_PASSWORD', '')
    if not smtp_email or not smtp_password:
        return False, 'Email not configured (SMTP_EMAIL/SMTP_PASSWORD missing)'
    if not to_email:
        return False, 'No email address provided'
    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = f"{sender_name} <{smtp_email}>"
        msg['To'] = f"{to_name} <{to_email}>" if to_name else to_email
        msg.attach(MIMEText(body_text, 'plain'))
        server = smtplib.SMTP('smtp.gmail.com', 587, timeout=15)
        server.starttls()
        server.login(smtp_email, smtp_password)
        server.sendmail(smtp_email, [to_email], msg.as_string())
        server.quit()
        return True, None
    except Exception as e:
        return False, str(e)


def send_sms(to_phone, body):
    """Returns (ok: bool, error: str|None). Never raises."""
    if TwilioClient is None:
        return False, 'twilio package not installed'
    sid = os.environ.get('TWILIO_ACCOUNT_SID', '')
    token = os.environ.get('TWILIO_AUTH_TOKEN', '')
    from_number = os.environ.get('TWILIO_FROM_NUMBER', '')
    if not (sid and token and from_number):
        return False, 'SMS not configured (TWILIO_ACCOUNT_SID/TWILIO_AUTH_TOKEN/TWILIO_FROM_NUMBER missing)'
    if not to_phone:
        return False, 'No phone number provided'
    try:
        client = TwilioClient(sid, token)
        client.messages.create(to=to_phone, from_=from_number, body=body)
        return True, None
    except Exception as e:
        return False, str(e)


def render_template(cur, key, **context):
    """Fetches a message_templates row by key and formats its subject/body
    with the given context. Returns (subject: str|None, body: str|None, channel: str|None).
    Returns (None, None, None) if the template key doesn't exist - callers
    should treat that as "skip the send" rather than crash."""
    cur.execute("SELECT * FROM message_templates WHERE key=%s", (key,))
    t = cur.fetchone()
    if not t:
        return None, None, None
    try:
        subject = t['subject'].format(**context) if t.get('subject') else None
        body = t['body'].format(**context)
        return subject, body, t['channel']
    except (KeyError, IndexError):
        # a template referencing a placeholder we didn't pass - fail soft,
        # same philosophy as send_sms/send_email above
        return None, None, None


def first_name(full_name):
    return (full_name or 'there').strip().split(' ')[0] or 'there'
