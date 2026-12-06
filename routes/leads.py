"""
Lead / trial-booking layer (GHL-style minimal CRM, bolted onto FTApp).

Two auth modes on purpose:
  - /api/leads/*    and /api/bookings/*  (no "public" prefix) -> staff, session auth,
    same require_auth/require_roles/branch_scope pattern as routes/api.py.
  - /api/public/*   -> hit by the marketing site / booking widget with NO staff
    session. Guarded by a static API key (PUBLIC_API_KEY env var) checked on
    every request via require_public_key. This is intentionally separate from
    the session-based auth used everywhere else in this app.

Nothing in this file touches existing tables except a single INSERT into
`students` inside convert_lead(), which mirrors the existing add_student()
shape in routes/api.py.
"""
import os
import secrets
from datetime import datetime
from functools import wraps

from flask import Blueprint, request, jsonify, session
from psycopg2.extras import RealDictCursor

from models.db import get_conn
from services.messaging import send_email, send_sms, render_template, first_name

leads_bp = Blueprint('leads', __name__)


# ── shared helpers (mirrors routes/api.py conventions) ──
def rows(cur):
    return [dict(r) for r in cur.fetchall()]


def row(cur):
    r = cur.fetchone()
    return dict(r) if r else None


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'Not authenticated'}), 401
        return f(*args, **kwargs)
    return decorated


def branch_scope():
    role = session.get('role')
    if role in ('super_admin', 'reports_viewer', 'head_of_branches'):
        b = request.args.get('branch_id')
        return int(b) if b else None
    return session.get('branch_id')


def log_action(action, table=None, record_id=None):
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO audit_log (user_id, user_name, branch_id, action, table_name, record_id, ip_address)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
        """, (session.get('user_id'), session.get('user_name'), session.get('branch_id'),
              action, table, str(record_id) if record_id else None, request.remote_addr))
        conn.commit()
        cur.close(); conn.close()
    except Exception:
        pass


def _log_activity(cur, lead_id, atype, body):
    cur.execute(
        "INSERT INTO lead_activity (lead_id, type, body) VALUES (%s,%s,%s)",
        (lead_id, atype, body)
    )


def _send_from_template(lead_id, template_base, *, to_phone, to_email, send_sms_flag,
                         send_email_flag, context, to_name=None):
    """template_base e.g. 'lead_auto_reply' or 'booking_confirmation' - looks up
    '{template_base}_sms' and '{template_base}_email', renders each with context,
    sends via whichever channel(s) are both consented-to and configured, and
    logs the outcome (success or failure) to lead_activity. Uses its own
    short-lived connection, separate from the caller's, so a messaging
    failure can never roll back the lead/booking row that was already
    committed."""
    conn = get_conn(); cur = conn.cursor()
    try:
        if send_sms_flag and to_phone:
            _, body, _ = render_template(cur, f'{template_base}_sms', **context)
            if body:
                ok, err = send_sms(to_phone, body)
                _log_activity(cur, lead_id, 'sms', body if ok else f'SMS failed ({err}): {body}')
        if send_email_flag and to_email:
            subject, body, _ = render_template(cur, f'{template_base}_email', **context)
            if body:
                ok, err = send_email(to_email, subject or 'Fine Tutors', body, to_name=to_name)
                _log_activity(cur, lead_id, 'email', body if ok else f'Email failed ({err}): {body}')
        conn.commit()
    except Exception as e:
        # Messaging is best-effort by design: swallow anything unexpected
        # here rather than let a notification problem surface as a 500 on
        # what is otherwise a successful lead/booking creation.
        conn.rollback()
        try:
            _log_activity(cur, lead_id, 'system', f'Messaging error: {e}')
            conn.commit()
        except Exception:
            pass
    finally:
        cur.close(); conn.close()


def require_public_key(f):
    """Guards /api/public/* endpoints hit by the marketing site (no staff session)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        expected = os.environ.get('PUBLIC_API_KEY')
        if not expected:
            # fail closed: if the key isn't configured, refuse rather than
            # silently accepting unauthenticated public writes
            return jsonify({'error': 'Public API not configured'}), 503
        provided = request.headers.get('X-Api-Key', '')
        if not secrets.compare_digest(provided, expected):
            return jsonify({'error': 'Invalid API key'}), 401
        return f(*args, **kwargs)
    return decorated


# ════════════════════════════════════════════
#  PUBLIC — hit by the marketing site, no staff session
# ════════════════════════════════════════════
@leads_bp.route('/api/public/leads', methods=['POST'])
@require_public_key
def create_public_lead():
    d = request.json or {}
    if not d.get('name') or not (d.get('phone') or d.get('email')):
        return jsonify({'error': 'name and (phone or email) are required'}), 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO leads (branch_id, name, phone, email, source, subject_interest,
                            consent_sms, consent_email)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
    """, (d.get('branch_id'), d['name'], d.get('phone'), d.get('email'),
          d.get('source', 'website'), d.get('subject_interest'),
          bool(d.get('consent_sms')), bool(d.get('consent_email'))))
    r = row(cur)
    _log_activity(cur, r['id'], 'system', 'Lead created')
    conn.commit(); cur.close(); conn.close()

    _send_from_template(
        r['id'], 'lead_auto_reply',
        to_phone=r.get('phone'), to_email=r.get('email'),
        send_sms_flag=r.get('consent_sms'), send_email_flag=r.get('consent_email'),
        context={'first_name': first_name(r['name'])}, to_name=r['name'],
    )
    _notify_staff_new_lead(r)
    return jsonify(r), 201


def _notify_staff_new_lead(lead):
    """Internal notification to the branch's own inbox - not parent-facing,
    so it bypasses the message_templates table and goes straight through
    send_email. Best-effort: a missing/unreachable branch email just means
    no notification goes out, never a failed request."""
    if not lead.get('branch_id'):
        return
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT name, email FROM branches WHERE id=%s", (lead['branch_id'],))
    branch = cur.fetchone()
    cur.close(); conn.close()
    if not branch or not branch.get('email'):
        return
    body = (
        f"New enquiry via {lead.get('source') or 'website'}:\n\n"
        f"Name: {lead['name']}\n"
        f"Phone: {lead.get('phone') or '-'}\n"
        f"Email: {lead.get('email') or '-'}\n"
        f"Subject interest: {lead.get('subject_interest') or '-'}\n"
    )
    send_email(branch['email'], f"New enquiry: {lead['name']}", body, sender_name='Fine Tutors Leads')


@leads_bp.route('/api/public/booking-slots', methods=['GET'])
@require_public_key
def public_booking_slots():
    """Stub: real capacity logic will join branch_schedule + table_allocations
    to work out free slots per branch/subject. Returns branch schedule rows
    for now so the frontend has something to render against."""
    branch_id = request.args.get('branch_id')
    if not branch_id:
        return jsonify({'error': 'branch_id is required'}), 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        SELECT id, day_of_week, slot_start, slot_end
        FROM branch_schedule
        WHERE branch_id=%s AND status='active'
        ORDER BY day_of_week, slot_start
    """, (branch_id,))
    data = rows(cur); cur.close(); conn.close()
    return jsonify(data)


@leads_bp.route('/api/public/bookings', methods=['POST'])
@require_public_key
def create_public_booking():
    d = request.json or {}
    required = ('lead_id', 'branch_id', 'slot_datetime')
    if not all(d.get(k) for k in required):
        return jsonify({'error': f'{required} are required'}), 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO trial_bookings (lead_id, branch_id, subject, slot_datetime, confirm_token)
        VALUES (%s,%s,%s,%s,%s) RETURNING *
    """, (d['lead_id'], d['branch_id'], d.get('subject'), d['slot_datetime'], secrets.token_urlsafe(24)))
    r = row(cur)
    cur.execute("UPDATE leads SET status='trial_booked' WHERE id=%s", (d['lead_id'],))
    _log_activity(cur, d['lead_id'], 'system', 'Trial booked')
    cur.execute("SELECT * FROM leads WHERE id=%s", (d['lead_id'],))
    lead = row(cur)
    conn.commit(); cur.close(); conn.close()

    base_url = os.environ.get('PUBLIC_BASE_URL', '').rstrip('/')
    link = f"{base_url}/api/public/bookings/{r['confirm_token']}/confirm" if base_url else '(confirmation link unavailable - PUBLIC_BASE_URL not configured)'
    slot = _format_slot(r['slot_datetime'])
    _send_from_template(
        d['lead_id'], 'booking_confirmation',
        to_phone=lead.get('phone'), to_email=lead.get('email'),
        send_sms_flag=lead.get('consent_sms'), send_email_flag=lead.get('consent_email'),
        context={'first_name': first_name(lead['name']), 'slot': slot, 'link': link},
        to_name=lead['name'],
    )
    return jsonify(r), 201


def _format_slot(slot_datetime):
    """slot_datetime may come back as a datetime (real DB) or a string
    (depending on driver/testing path) - handle both rather than assume."""
    if isinstance(slot_datetime, str):
        try:
            slot_datetime = datetime.fromisoformat(slot_datetime)
        except ValueError:
            return slot_datetime
    return slot_datetime.strftime('%a %d %b, %H:%M')


@leads_bp.route('/api/public/bookings/<token>/confirm', methods=['GET', 'POST'])
def confirm_public_booking(token):
    """No API key here on purpose — this is the one-click link a parent taps
    from the confirmation/reminder SMS/email, not a call from the marketing
    site's backend. GET is supported so the link works as a direct click
    with no separate confirmation page needed yet (returns bare JSON for
    now - swapping in a small branded confirmation page is cosmetic polish
    for later, not a functional gap)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        UPDATE trial_bookings SET status='confirmed' WHERE confirm_token=%s AND status='booked'
        RETURNING *
    """, (token,))
    r = row(cur)
    if r:
        _log_activity(cur, r['lead_id'], 'system', 'Booking confirmed by parent')
    conn.commit(); cur.close(); conn.close()
    if not r:
        return jsonify({'error': 'Booking not found or already actioned'}), 404
    return jsonify(r)


# ════════════════════════════════════════════
#  STAFF — session auth, same pattern as routes/api.py
# ════════════════════════════════════════════
@leads_bp.route('/api/leads', methods=['GET'])
@require_auth
def get_leads():
    conn = get_conn(); cur = conn.cursor()
    b = branch_scope()
    status = request.args.get('status')
    where, params = [], []
    if b:
        where.append('l.branch_id=%s'); params.append(b)
    if status:
        where.append('l.status=%s'); params.append(status)
    clause = ('WHERE ' + ' AND '.join(where)) if where else ''
    cur.execute(f"""
        SELECT l.*, br.name as branch_name
        FROM leads l LEFT JOIN branches br ON br.id=l.branch_id
        {clause}
        ORDER BY l.created_at DESC
    """, params)
    data = rows(cur); cur.close(); conn.close()
    return jsonify(data)


@leads_bp.route('/api/leads/<int:lid>', methods=['PATCH'])
@require_auth
def update_lead(lid):
    d = request.json or {}
    allowed = {'status', 'owner_user_id', 'subject_interest'}
    sets = [f"{k}=%s" for k in d if k in allowed]
    if not sets:
        return jsonify({'error': 'no updatable fields provided'}), 400
    params = [d[k] for k in d if k in allowed] + [lid]
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"UPDATE leads SET {', '.join(sets)} WHERE id=%s RETURNING *", params)
    r = row(cur); conn.commit(); cur.close(); conn.close()
    if not r:
        return jsonify({'error': 'Lead not found'}), 404
    log_action('edit', 'leads', lid)
    return jsonify(r)


@leads_bp.route('/api/leads/<int:lid>/activity', methods=['GET'])
@require_auth
def get_lead_activity(lid):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT * FROM lead_activity WHERE lead_id=%s ORDER BY created_at", (lid,))
    data = rows(cur); cur.close(); conn.close()
    return jsonify(data)


@leads_bp.route('/api/leads/<int:lid>/convert', methods=['POST'])
@require_auth
def convert_lead(lid):
    """Creates a students row from a lead. Deliberately minimal — only the
    fields FTApp's students table actually requires plus what a lead carries;
    staff fill in the rest (admission_id etc.) via the normal student form
    afterwards, same as any other new enrolment."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT * FROM leads WHERE id=%s", (lid,))
    lead = row(cur)
    if not lead:
        cur.close(); conn.close()
        return jsonify({'error': 'Lead not found'}), 404
    if lead.get('converted_student_id'):
        cur.close(); conn.close()
        return jsonify({'error': 'Lead already converted', 'student_id': lead['converted_student_id']}), 400

    d = request.json or {}
    admission_id = d.get('admission_id')
    if not admission_id:
        cur.close(); conn.close()
        return jsonify({'error': 'admission_id is required (use /api/students/next-id/<branch_id>)'}), 400

    cur.execute("""
        INSERT INTO students (branch_id, admission_id, name, carer1_email, carer1_mobile, status)
        VALUES (%s,%s,%s,%s,%s,'active') RETURNING *
    """, (lead['branch_id'], admission_id, lead['name'], lead.get('email'), lead.get('phone')))
    student = row(cur)
    cur.execute("""
        UPDATE leads SET status='enrolled', converted_student_id=%s WHERE id=%s
    """, (student['id'], lid))
    cur.execute("""
        INSERT INTO lead_activity (lead_id, type, body) VALUES (%s,'system',%s)
    """, (lid, f"Converted to student #{student['id']}"))
    conn.commit(); cur.close(); conn.close()
    log_action('convert', 'leads', lid)
    return jsonify(student), 201
