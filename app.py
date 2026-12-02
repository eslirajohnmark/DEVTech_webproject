import sys
# Make `from app import db, Customer` (used by blueprints/commands/models) resolve to THIS
# module even when started with `python app.py` (otherwise app.py is imported twice
# and the blueprint imports fail circularly).
sys.modules.setdefault('app', sys.modules[__name__])
from flask import (Flask, render_template, request, redirect, url_for, session,
                   flash, jsonify, g, abort, json, make_response)
from flask_sqlalchemy import SQLAlchemy
from flask_bcrypt import Bcrypt
from functools import wraps
import os
import collections
import hashlib
import hmac
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
import re
import random
import secrets
import tempfile
import shutil
from werkzeug.utils import secure_filename
from sqlalchemy import text, or_, and_, func, case as sa_case
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session as SASession
import threading
import time
from markupsafe import escape as escape_markupsafe
from jinja2.utils import htmlsafe_json_dumps
from dotenv import load_dotenv
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_caching import Cache
from flask_talisman import Talisman
from commands import register_commands
from flask import send_file
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from services import email_service, profile_presets, delivery_eta, paymongo_service, troubleshooter, geo, file_store
from services.job_status import (STAGES, STATUS_LABELS, ACTIVE_STATUSES,
                                 FINISHED_STATUSES, SLOT_STATUSES)
 
load_dotenv()

# ==================== ENVIRONMENT ====================
IS_PRODUCTION = os.environ.get('FLASK_ENV', 'development') == 'production'
 
# Vercel (it sets VERCEL=1) runs the app as serverless functions: the project
# folder is read-only, only the temp folder can be written, and nothing runs
# between requests. Uploads then live in the temp folder and, permanently, in
# Supabase Storage (services/file_store.py).
ON_VERCEL = os.environ.get('VERCEL') == '1'

app = Flask(__name__, instance_path=(os.path.join(tempfile.gettempdir(), 'devtech-instance') if ON_VERCEL else None))
# Behind a hosting proxy (Render, PythonAnywhere, Nginx) set BEHIND_PROXY=1: the app
# then trusts the proxy's X-Forwarded-* headers, so links it builds (Google/Facebook
# sign-in callbacks, emails) are https and rate limits see each visitor's own IP
# instead of the proxy's. Leave it unset when nothing sits in front of the app.
if os.environ.get('BEHIND_PROXY') == '1' or ON_VERCEL:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
# No secrets in source. SECRET_KEY and DATABASE_URL come from the environment / .env.
_secret_key = os.environ.get('SECRET_KEY', '')
if not _secret_key:
    if IS_PRODUCTION:
        raise RuntimeError('SECRET_KEY is not set. Put a long random value in your production .env file.')
    # Dev only: a throwaway key, so sessions reset whenever the server restarts.
    _secret_key = secrets.token_urlsafe(64)
    print('WARNING: SECRET_KEY is not set; using a temporary key. Set it in .env.')
app.config['SECRET_KEY'] = _secret_key

if not os.environ.get('DATABASE_URL'):
    raise RuntimeError('DATABASE_URL is not set. Copy .env.example to .env and fill it in.')
def database_url(url):
    """DATABASE_URL as SQLAlchemy needs it. Supabase and Render hand out
    postgres:// / postgresql:// links; the app talks to PostgreSQL through psycopg 3."""
    for prefix in ('postgres://', 'postgresql://'):
        if url.startswith(prefix):
            return 'postgresql+psycopg://' + url[len(prefix):]
    return url

app.config['SQLALCHEMY_DATABASE_URI'] = database_url(os.environ['DATABASE_URL'])
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# Recycle before MySQL drops idle connections. Not for SQLite: an in-memory
# database lives in its one connection, so recycling it (every 280 s) swapped in
# an empty database mid-run - the random "no such table" test failures.
# PostgreSQL (Supabase): a small pool, because the free session pooler allows only
# a few connections, and no server-side prepared statements, which a
# transaction-mode pooler cannot keep between statements.
if app.config['SQLALCHEMY_DATABASE_URI'].startswith('sqlite'):
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {}
elif app.config['SQLALCHEMY_DATABASE_URI'].startswith('postgresql'):
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_recycle': 280, 'pool_pre_ping': True, 'pool_size': 5,
                                               'max_overflow': 2, 'connect_args': {'prepare_threshold': None}}
else:
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_recycle': 280, 'pool_pre_ping': True}
app.config['UPLOAD_FOLDER'] = 'static/uploads'
# Payment receipts are private: kept outside static/ and served by receipt_file().
app.config['RECEIPT_UPLOAD_FOLDER'] = os.path.join(app.instance_path, 'uploads', 'receipts')
app.config['MESSAGE_UPLOAD_FOLDER'] = os.path.join(app.instance_path, 'uploads', 'messages')
app.config['AVATAR_UPLOAD_FOLDER'] = os.path.join(app.instance_path, 'uploads', 'avatars')
app.config['TECH_UPLOAD_FOLDER'] = os.path.join(app.instance_path, 'uploads', 'tech')
# Technician ID documents (identity verification): private, admin + owner only.
app.config['ID_UPLOAD_FOLDER'] = os.path.join(app.instance_path, 'uploads', 'id_documents')
# Technicians' certificates / achievements: shown to admins and to their customers.
app.config['CREDENTIAL_UPLOAD_FOLDER'] = os.path.join(app.instance_path, 'uploads', 'credentials')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
app.config['DEBUG'] = not IS_PRODUCTION


# ---- PayMongo (Hosted Checkout) ----
app.config['PAYMONGO_ENABLED']        = os.environ.get('PAYMONGO_ENABLED', 'false').lower() == 'true'
app.config['PAYMONGO_SECRET_KEY']     = os.environ.get('PAYMONGO_SECRET_KEY', '')
app.config['PAYMONGO_PUBLIC_KEY']     = os.environ.get('PAYMONGO_PUBLIC_KEY', '')
app.config['PAYMONGO_WEBHOOK_SECRET'] = os.environ.get('PAYMONGO_WEBHOOK_SECRET', '')
app.config['PAYMONGO_SUCCESS_URL']    = os.environ.get('PAYMONGO_SUCCESS_URL', '')
app.config['PAYMONGO_CANCEL_URL']     = os.environ.get('PAYMONGO_CANCEL_URL', '')
 
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = IS_PRODUCTION
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)
# A session without "Remember me" ends after this many minutes with no activity.
app.config['SESSION_IDLE_MINUTES'] = int(os.environ.get('SESSION_IDLE_MINUTES') or 30)
# Requests a page makes by itself; they do not keep an idle session alive.
BACKGROUND_PATHS = {'/api/live', '/api/ping', '/api/notifications/unread-count', '/api/admin/session-check'}
 
# ==================== LOGGING ====================
if not app.debug:
    if ON_VERCEL:
        # Read-only project folder: log to the console, which Vercel keeps in its Logs tab.
        file_handler = logging.StreamHandler()
    else:
        # Next to app.py, not wherever the server happened to start (hosts differ).
        _log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
        os.makedirs(_log_dir, exist_ok=True)
        file_handler = RotatingFileHandler(os.path.join(_log_dir, 'devtech.log'), maxBytes=5 * 1024 * 1024, backupCount=5)
    file_handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]'))
    file_handler.setLevel(logging.INFO)
    app.logger.addHandler(file_handler)
    app.logger.setLevel(logging.INFO)
    app.logger.info('DEVTech startup (production mode)')

# ==================== CSRF PROTECTION ====================
# ==================== CSRF ====================
csrf = CSRFProtect(app)
 
@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    if request.path.startswith('/technician/api/'):
        return jsonify({'ok': False, 'reason': 'Security token missing or expired. Refresh and retry.'}), 400
    if request.path.startswith('/api/'):
        return jsonify({'success': False, 'ok': False,
                        'message': 'Your session security token expired. Please refresh the page and try again.',
                        'reason': 'Your session security token expired. Please refresh the page and try again.'}), 400
    flash('Your form session expired. Please try again.', 'danger')
    return redirect(request.referrer or url_for('home'))
 
# ==================== RATE LIMITING ====================
# The default is generous on purpose: many customers share one public IP
# (mobile data, school Wi-Fi). Login/registration/contact have their own strict
# limits, and the pages' background polls are exempt (see @limiter.exempt).
limiter = Limiter(key_func=get_remote_address, app=app, default_limits=['3000 per hour'],
                  storage_uri=os.environ.get('RATELIMIT_STORAGE_URI', 'memory://'))
 
# ==================== CACHING ====================
cache = Cache(app, config={
    'CACHE_TYPE': os.environ.get('CACHE_TYPE', 'SimpleCache'),
    'CACHE_REDIS_URL': os.environ.get('CACHE_REDIS_URL', ''),
    'CACHE_DEFAULT_TIMEOUT': 60,
})

# ==================== TECHNICIAN CSP NONCE ====================
# Registered BEFORE Talisman on purpose: after_request hooks run in reverse order,
# so this one runs last and its strict CSP replaces Talisman's on /technician/* only.
@app.before_request
def _make_tech_nonce():
    g.tech_nonce = secrets.token_urlsafe(16)
 
@app.context_processor
def _inject_tech_nonce():
    return {'tech_nonce': getattr(g, 'tech_nonce', '')}

@app.context_processor
def _inject_technician_globals():
    return {
        'today_str': datetime.utcnow().strftime('%a, %b %d'),
    }

@app.context_processor
def _inject_job_status():
    return {'job_stages': STAGES, 'status_labels': STATUS_LABELS}

# Sidebar sections and the page that "views" them: opening the page clears its badge.
SEEN_PAGES = {
    'admin_notifications': ('admin', 'notifications'), 'admin_support': ('admin', 'support'),
    'admin_requests': ('admin', 'requests'), 'admin_technician_activity': ('admin', 'activity'),
    'admin_tech_verification': ('admin', 'verifications'), 'admin_payments': ('admin', 'payments'),
    'admin_refunds': ('admin', 'refunds'),
    'technician.notifications': ('technician', 'notifications'), 'technician.my_jobs': ('technician', 'jobs'),
    'notifications': ('customer', 'notifications'), 'monitor_device': ('customer', 'approvals'),
}
NEVER_SEEN = datetime(2000, 1, 1)

def seen_times(role, uid):
    """{section: when it was last opened}; a section never opened counts everything."""
    times = collections.defaultdict(lambda: NEVER_SEEN)
    times.update({r.section: r.seen_at for r in NavSeen.query.filter_by(user_role=role, user_id=uid)})
    return times

def mark_seen(role, uid, section, when=None):
    """This account just opened that section. Commits."""
    when = when or datetime.utcnow()
    updated = NavSeen.query.filter_by(user_role=role, user_id=uid, section=section)\
        .update({'seen_at': when}, synchronize_session=False)
    if not updated:
        db.session.add(NavSeen(user_role=role, user_id=uid, section=section, seen_at=when))
    try:
        db.session.commit()
    except IntegrityError:                 # the same page opened in two tabs at once
        db.session.rollback()

def unseen_notifications(role, uid, since=None):
    """Unread notifications that arrived after the Notifications page was last opened."""
    since = since or seen_times(role, uid)['notifications']
    return _notifications_for(role, uid).filter(Notification.is_read.is_(False), Notification.created_at > since)

def nav_count_values(role, uid):
    """Sidebar badge numbers: what is new for this account since it last opened each
    section (messages: unread, since opening a conversation reads it). Rendered with
    the page and sent with every live update (see api_live), so the badges stay current."""
    from models.technician_models import ApprovalRequest, IncidentReport
    seen = seen_times(role, uid)
    text = lambda section: seen[section].strftime('%Y-%m-%d %H:%M:%S')   # columns stored as text (UTC)
    counts = {
        'notifications': unseen_notifications(role, uid, seen['notifications']).count(),
        'messages': Message.query.filter_by(recipient_role=role, recipient_id=uid, is_read=False).count(),
    }
    if role == 'admin':
        counts['tickets'] = SupportTicket.query.filter(
            SupportTicket.status == 'open',
            func.coalesce(SupportTicket.last_customer_message_at, SupportTicket.created_at) > seen['support']).count()
        counts['inquiries'] = ContactInquiry.query.filter(ContactInquiry.status == 'new',
                                                          ContactInquiry.created_at > seen['support']).count()
        counts['support'] = counts['tickets'] + counts['inquiries']
        counts['refunds'] = Refund.query.filter(Refund.status == 'pending', Refund.created_at > seen['refunds']).count()
        counts['verifications'] = Technician.query.filter(
            Technician.verification_status == 'pending',
            Technician.verification_submitted_at > seen['verifications']).count()
        counts['requests'] = Booking.query.filter(Booking.status == 'pending',
                                                  Booking.created_at > seen['requests']).count()
        counts['payments'] = Transaction.query.filter(Transaction.payment_status == 'pending',
                                                      Transaction.updated_at > seen['payments'])\
            .filter(not_an_unpaid_fee_hold()).count()
        counts['activity'] = IncidentReport.query.filter(IncidentReport.status != 'resolved',
                                                         IncidentReport.reported_at > text('activity')).count()
    elif role == 'technician':
        # New jobs assigned to them since they last opened My Jobs (intake not recorded yet).
        counts['jobs'] = Booking.query.filter(Booking.technician_id == uid, Booking.status == 'confirmed',
                                              func.coalesce(Booking.assigned_at, Booking.created_at) > seen['jobs']).count()
    else:
        # Extra work / cost the technician asked them about since they last opened Monitor Device.
        counts['approvals'] = ApprovalRequest.query.join(Booking, ApprovalRequest.booking_id == Booking.id)\
            .filter(Booking.customer_id == uid, ApprovalRequest.status == 'pending',
                    ApprovalRequest.requested_at > text('approvals')).count()
    return counts

def _badge_key(counts):
    return ','.join(f'{k}{counts[k]}' for k in sorted(counts))

@app.context_processor
def _inject_nav_counts():
    """nav_counts() for sidebar badges. A function, so the count queries only
    run on pages whose template actually calls it."""
    def nav_counts():
        uid, role = session.get('user_id'), session.get('role')
        if not uid or role not in ('customer', 'technician', 'admin'):
            return {}
        return nav_count_values(role, uid)
    return {'nav_counts': nav_counts}

@app.context_processor
def _inject_profile():
    """signed_in() -> the current account (or None), for avatars in the layouts."""
    def signed_in():
        try:
            return current_account()
        except Exception:
            db.session.rollback()
            return None
    return {'signed_in': signed_in}

# A global (not context) so imported macros like partials/profile_studio.html see it too.
app.jinja_env.globals['profile_presets'] = profile_presets

@app.context_processor
def _inject_site_details():
    """site() -> business details from System Settings (one query per request)."""
    def site():
        if 'site_details' not in g:
            try:
                values = {s.setting_key: (s.value or '').strip() for s in SystemSetting.query.all()}
            except Exception:
                db.session.rollback()
                values = {}
            shop = shop_location()
            g.site_details = {
                'name': values.get('system_name') or 'DEVTech Computer Services',
                'phone': values.get('contact_phone', ''),
                'email': values.get('contact_email') or values.get('system_email', ''),
                # The downtown shop until an admin sets the real details in Settings.
                'address': values.get('contact_address') or geo.DEFAULT_SHOP['address'],
                'hours': values.get('business_hours') or geo.DEFAULT_SHOP['hours'],
                'shop_lat': shop['lat'], 'shop_lng': shop['lng'],
                'cod_enabled': values.get('enable_cod', 'true') == 'true',
                'online_payments': paymongo_service.is_enabled(app),
                # Paid when booking by scanning the shop's QR code (screenshot as proof).
                'booking_fee': (int(values['booking_fee']) if values.get('booking_fee', '').isdigit()
                                else DEFAULT_BOOKING_FEE),
                'pay_qr': url_for('payment_qr_image') if payment_qr_file(values) else '',
                'pay_name': values.get('payment_account_name', ''),
                'pay_number': values.get('payment_account_number', ''),
            }
        return g.site_details
    return {'site': site, 'current_year': datetime.utcnow().year}

@app.context_processor
def _inject_photo_notice():
    """Technician portal: the "add a profile photo of yourself" notice (2 days) for
    verified technicians. Admin pages: tell the admins once when a deadline passed."""
    role = session.get('role')
    if role not in ('technician', 'admin') or not session.get('user_id') or request.endpoint in (None, 'static'):
        return {}
    from services import profile_photo_rule
    try:
        if role == 'admin':
            if request.path.startswith('/admin'):
                profile_photo_rule.report_overdue()
            return {}
        tech = current_account()
        if not isinstance(tech, Technician) or not (request.blueprint or '').startswith('technician'):
            return {}
        profile_photo_rule.ensure_notice(tech)
        if profile_photo_rule.applies(tech) and tech.photo_notice_at:
            return {'photo_notice': {'due': profile_photo_rule.due_text(tech),
                                     'overdue': profile_photo_rule.overdue(tech)}}
    except Exception:
        db.session.rollback()
    return {}

MONITOR_STAGES = STAGES
 
SIGN_IN_ENDPOINTS = {'login', 'admin_login', 'technician.login', 'register', 'technician.register',
                     'forgot_password', 'reset_password', 'logout'}

@app.after_request
def _no_store_for_signed_in_pages(resp):
    """Pages shown to a signed-in person, and the sign-in pages, are never kept in the
    browser's cache: after signing out, Back asks the server again (and lands on the
    sign-in page) instead of showing a stored copy of someone's account."""
    if resp.mimetype == 'text/html' and (session.get('user_id') or request.endpoint in SIGN_IN_ENDPOINTS):
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, private, max-age=0'
        resp.headers['Pragma'] = 'no-cache'
        resp.headers['Expires'] = '0'
        resp.vary.add('Cookie')
    return resp

@app.after_request
def _technician_csp(resp):
    if request.path.startswith('/technician'):
        n = getattr(g, 'tech_nonce', '')
        resp.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{n}'; "
            "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://fonts.googleapis.com; "
            "font-src 'self' https://cdnjs.cloudflare.com https://fonts.gstatic.com; "
            "img-src 'self' data: https:; connect-src 'self'; frame-ancestors 'none'")
    elif request.path == '/admin/technician-roster':
        # Reading the printed text off a valid ID runs Tesseract.js in the admin's browser:
        # its script, WebAssembly engine and English language data come from jsDelivr, and it
        # works in a blob: worker. Only this page gets these; the photo itself is never uploaded.
        resp.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' https://cdn.jsdelivr.net blob:; "
            "worker-src 'self' blob:; "
            "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://fonts.googleapis.com; "
            "font-src 'self' https://cdnjs.cloudflare.com https://fonts.gstatic.com; "
            "img-src 'self' data: blob: https:; "
            "connect-src 'self' https://cdn.jsdelivr.net https://tessdata.projectnaptha.com; "
            "frame-ancestors 'none'")
    return resp
 
# ==================== SECURITY HEADERS ====================
csp = {
    'default-src': "'self'",
    'style-src': ["'self'", "'unsafe-inline'", 'https://cdnjs.cloudflare.com',
                  'https://fonts.googleapis.com'],
    'font-src': ["'self'", 'https://cdnjs.cloudflare.com', 'https://fonts.gstatic.com'],
    'script-src': ["'self'", "'unsafe-inline'", 'https://cdn.jsdelivr.net'],   # Leaflet is bundled in static/vendor
    'img-src': ["'self'", 'data:', 'https:'],
    'connect-src': ["'self'", 'https://nominatim.openstreetmap.org'],
}
Talisman(app, force_https=IS_PRODUCTION, strict_transport_security=IS_PRODUCTION,
         session_cookie_secure=IS_PRODUCTION, content_security_policy=csp)
 

# ==================== DATABASE / BCRYPT (created early: /healthz needs db) ====================
db = SQLAlchemy(app)
bcrypt = Bcrypt(app)
 
@app.route('/healthz')
def healthz():
    try:
        db.session.execute(text('SELECT 1'))
        return jsonify({'status': 'ok', 'database': 'connected'}), 200
    except Exception as e:
        app.logger.error(f'Health check failed: {e}')
        return jsonify({'status': 'error', 'database': 'unreachable'}), 503

PORTAL_ENTRY = {'admin': ('admin', 'admin_dashboard', 'admin_login'),
                'technician': ('technician', 'technician.dashboard', 'technician.login'),
                'user': ('customer', 'user_dashboard', 'login')}

@app.route('/go/<side>')
def go_to_portal(side):
    """Target of the Ctrl+Shift+L / Y / U shortcuts: that portal's dashboard when
    already signed in there, otherwise its sign-in page."""
    if side not in PORTAL_ENTRY:
        abort(404)
    role, dashboard, sign_in = PORTAL_ENTRY[side]
    signed_in_here = session.get('role') == role and current_account() is not None
    return redirect(url_for(dashboard if signed_in_here else sign_in))

@app.route('/favicon.ico')
def favicon():
    # Browsers ask for /favicon.ico on pages without a <link rel="icon">.
    return redirect(url_for('static', filename='images/favicon.svg'), code=301)

# ==================== GOOGLE / FACEBOOK SIGN-IN (customers only) ====================
# Both are free: a Google Cloud OAuth client and a Meta for Developers app (see .env.example).
# A provider's button shows only when both its ID and secret are set, so a missing key
# never gives a broken button. The sign-in state lives in the signed session cookie, so it
# works on Vercel, where each request may reach a different server.
from authlib.integrations.flask_client import OAuth

SOCIAL_PROVIDERS = {'google': 'Google', 'facebook': 'Facebook'}
FACEBOOK_GRAPH_URL = 'https://graph.facebook.com/' + (os.environ.get('FACEBOOK_GRAPH_VERSION') or 'v23.0')

oauth = OAuth(app)
oauth.register(name='google',
               client_id=os.environ.get('GOOGLE_CLIENT_ID'),
               client_secret=os.environ.get('GOOGLE_CLIENT_SECRET'),
               server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
               client_kwargs={'scope': 'openid email profile'})
oauth.register(name='facebook',
               client_id=os.environ.get('FACEBOOK_CLIENT_ID'),
               client_secret=os.environ.get('FACEBOOK_CLIENT_SECRET'),
               access_token_url=FACEBOOK_GRAPH_URL + '/oauth/access_token',
               authorize_url='https://www.facebook.com/' + FACEBOOK_GRAPH_URL.rsplit('/', 1)[-1] + '/dialog/oauth',
               api_base_url=FACEBOOK_GRAPH_URL + '/',
               client_kwargs={'scope': 'email public_profile'})


def social_enabled(provider):
    key = provider.upper()
    return provider in SOCIAL_PROVIDERS and bool(os.environ.get(f'{key}_CLIENT_ID')
                                                  and os.environ.get(f'{key}_CLIENT_SECRET'))


def social_providers():
    """[('google', 'Google'), ...]: the sign-in buttons the login page shows."""
    return [(name, label) for name, label in SOCIAL_PROVIDERS.items() if social_enabled(name)]


app.jinja_env.globals['social_providers'] = social_providers


@app.route('/privacy')
def privacy():
    # Public. Facebook needs a privacy policy and data deletion URL before the app goes Live.
    return render_template('privacy.html')


# HTML-safe: escapes < > & ' so the output can't break out of a <script> block
# or a single-quoted attribute. Never replace this with a plain json.dumps.
app.jinja_env.filters['tojson'] = lambda obj: htmlsafe_json_dumps(obj, default=str)
app.jinja_env.filters['escape'] = lambda s: escape_markupsafe(s) if s else ''
# For values a <script> later drops into innerHTML: HTML-escape the text, then
# JSON-encode it so quotes/newlines can't break out of the script. None -> null.
app.jinja_env.filters['js_html'] = lambda v: htmlsafe_json_dumps(
    None if v is None else str(escape_markupsafe(v)))
app.jinja_env.filters['fromjson'] = lambda s: json.loads(s) if s else []
 
if not ON_VERCEL:                          # legacy folder inside static/ (read-only on Vercel)
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['TECH_UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['RECEIPT_UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['MESSAGE_UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['ID_UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['CREDENTIAL_UPLOAD_FOLDER'], exist_ok=True)
 
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'pdf'}
 
def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS
 
FILE_SIGNATURES = {
    'png': [b'\x89PNG\r\n\x1a\n'], 'jpg': [b'\xff\xd8\xff'], 'jpeg': [b'\xff\xd8\xff'],
    'gif': [b'GIF87a', b'GIF89a'], 'pdf': [b'%PDF-'],
}
MAX_RECEIPT_SIZE = 5 * 1024 * 1024
 
def validate_uploaded_file(file_storage, extension):
    signatures = FILE_SIGNATURES.get(extension, [])
    if not signatures:
        return False, 'Unsupported file type.'
    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size > MAX_RECEIPT_SIZE:
        return False, 'File is too large. Maximum size is 5MB.'
    if size == 0:
        return False, 'The uploaded file is empty.'
    header = file_storage.stream.read(8)
    file_storage.stream.seek(0)
    if not any(header.startswith(sig) for sig in signatures):
        return False, 'The file content does not match its extension. Please upload a genuine JPG, PNG, GIF, or PDF.'
    return True, None

# ==================== DATABASE MODELS ====================
 
# ==================== ACCOUNTS: three separate tables ====================
# Customers, technicians and admins each have their own table and their own
# login. An account is identified by (role, id): ids are only unique within a
# table, so customer 1 and admin 1 are different people. The session stores
# both session['role'] and session['user_id'].

class AccountMixin:
    ROLE = None

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    full_name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(20))
    is_active = db.Column(db.Boolean, default=True)
    last_active = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Profile look, chosen by the account holder (see services/profile_presets.py).
    display_name = db.Column(db.String(60))
    headline = db.Column(db.String(120))
    avatar_file = db.Column(db.String(64))
    avatar_icon = db.Column(db.String(30))
    avatar_color = db.Column(db.String(20))
    avatar_frame = db.Column(db.String(20))
    banner = db.Column(db.String(20))

    @property
    def role(self):
        return self.ROLE

    @property
    def shown_name(self):
        """What the account wants to be called; falls back to the full name."""
        return (self.display_name or '').strip() or self.full_name or ''

    @property
    def initials(self):
        parts = self.shown_name.split()
        return ''.join(p[0] for p in parts[:2]).upper() or '?'

    @property
    def avatar_color_key(self):
        return profile_presets.pick(self.avatar_color, profile_presets.AVATAR_COLORS,
                                    profile_presets.DEFAULT_COLOR[self.ROLE])

    @property
    def avatar_frame_key(self):
        return profile_presets.pick(self.avatar_frame, profile_presets.AVATAR_FRAMES,
                                    profile_presets.DEFAULT_FRAME)

    @property
    def banner_key(self):
        return profile_presets.pick(self.banner, profile_presets.BANNERS,
                                    profile_presets.DEFAULT_BANNER[self.ROLE])

    @property
    def avatar_mode(self):
        if self.avatar_file:
            return 'photo'
        return 'icon' if self.avatar_icon in profile_presets.AVATAR_ICONS else 'initials'

    @property
    def avatar_url(self):
        return url_for('account_avatar', filename=self.avatar_file) if self.avatar_file else None

    @property
    def key(self):
        """'customer-5' / 'technician-2' / 'admin-1': unique across all three tables."""
        return f'{self.ROLE}-{self.id}'

    def set_password(self, password):
        self.password_hash = bcrypt.generate_password_hash(password).decode('utf-8')

    def check_password(self, password):
        stored = self.password_hash or ''
        # Older databases may hold Werkzeug hashes ("pbkdf2:..." / "scrypt:...").
        # Accept them once and upgrade to bcrypt so the next check is the normal path.
        if stored.startswith(('pbkdf2:', 'scrypt:')):
            from werkzeug.security import check_password_hash as werkzeug_check
            if not werkzeug_check(stored, password):
                return False
            self.set_password(password)
            db.session.commit()
            return True
        try:
            return bcrypt.check_password_hash(stored, password)
        except ValueError:          # not a bcrypt hash at all: never matches
            return False

    def to_dict(self):
        return {'id': self.id, 'role': self.ROLE, 'username': getattr(self, 'username', None),
                'email': self.email, 'full_name': self.full_name, 'phone': self.phone,
                'address': getattr(self, 'address', None), 'city': getattr(self, 'city', None),
                'province': getattr(self, 'province', None), 'postal_code': getattr(self, 'postal_code', None),
                'is_active': self.is_active,
                'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None}


class Customer(AccountMixin, db.Model):
    __tablename__ = 'customers'
    __table_args__ = (db.UniqueConstraint('oauth_provider', 'oauth_id', name='uq_customers_oauth_identity'),)
    ROLE = 'customer'

    username = db.Column(db.String(80), unique=True, nullable=False)
    address = db.Column(db.String(255))
    city = db.Column(db.String(50))
    province = db.Column(db.String(50))
    postal_code = db.Column(db.String(10))
    latitude = db.Column(db.Numeric(10, 7))
    longitude = db.Column(db.Numeric(10, 7))
    birth_date = db.Column(db.Date)
    oauth_provider = db.Column(db.String(20), nullable=True)
    oauth_id = db.Column(db.String(255), nullable=True)
    # True only while a new email sign-up waits for its confirmation link. NULL/False =
    # confirmed (accounts made before this rule, Google/Facebook sign-ups, admin-made accounts).
    email_confirm_pending = db.Column(db.Boolean, nullable=True, default=False)

    bookings = db.relationship('Booking', back_populates='customer', lazy=True)
    transactions = db.relationship('Transaction', back_populates='customer', lazy=True)
    support_tickets = db.relationship('SupportTicket', back_populates='customer', lazy=True)
    shopping_carts = db.relationship('ShoppingCart', back_populates='customer', lazy=True)
    orders = db.relationship('Order', back_populates='customer', lazy=True)
    preferences = db.relationship('UserPreference', back_populates='customer', uselist=False)

    # Technician-only fields, so templates can ask any account safely.
    id_verified = None
    id_type = None


class Technician(AccountMixin, db.Model):
    __tablename__ = 'technicians'
    ROLE = 'technician'

    username = db.Column(db.String(80), unique=True, nullable=False)   # Tech ID, e.g. TECH-0001
    address = db.Column(db.String(255))
    city = db.Column(db.String(50))
    province = db.Column(db.String(50))
    gender = db.Column(db.String(20))
    birth_date = db.Column(db.Date)
    # id_number: admin-only audit record, never serialized to customers.
    id_type = db.Column(db.String(30), nullable=True)
    id_number = db.Column(db.String(50), nullable=True, index=True)
    id_verified = db.Column(db.Boolean, default=False)
    id_verified_at = db.Column(db.DateTime, nullable=True)
    # Identity verification (keys of TECH_VERIFICATION_STATUSES). id_verified
    # mirrors status == 'verified', because job assignment and many views filter
    # on it; accounts created verified (admin tools, imports) start 'verified'.
    verification_status = db.Column(
        db.String(20), nullable=False, index=True,
        default=lambda ctx: 'verified' if ctx.get_current_parameters().get('id_verified') else 'pending')
    verification_reason = db.Column(db.String(500))      # why it was rejected / what to correct / why suspended
    verification_submitted_at = db.Column(db.DateTime)   # last time the technician sent their ID
    verification_decided_at = db.Column(db.DateTime)
    verified_by_admin_id = db.Column(db.Integer, db.ForeignKey('admins.id', ondelete='SET NULL'))
    # Stored file name in ID_UPLOAD_FOLDER (random; never the uploaded name).
    id_document_file = db.Column(db.String(64))      # front of the ID
    id_document_mime = db.Column(db.String(40))
    id_back_file = db.Column(db.String(64))          # back of the ID, when it has one
    id_back_mime = db.Column(db.String(40))
    # Profile photo rule (services/profile_photo_rule.py): a verified technician
    # without a photo of themselves gets a 2-day notice.
    photo_notice_at = db.Column(db.DateTime)                     # when the current notice started
    photo_notice_count = db.Column(db.Integer, nullable=False, default=0)   # notices sent so far
    photo_overdue_reported_at = db.Column(db.DateTime)           # admins told the deadline passed

    jobs = db.relationship('Booking', back_populates='technician', lazy=True)
    verified_by = db.relationship('Admin', foreign_keys=[verified_by_admin_id])

    @property
    def verification_label(self):
        return TECH_VERIFICATION_STATUSES.get(self.verification_status, self.verification_status or 'Pending Verification')

    @property
    def can_take_jobs(self):
        """Only an active, identity-verified technician may get new jobs."""
        return bool(self.is_active and self.id_verified and self.verification_status == 'verified')


class Admin(AccountMixin, db.Model):
    __tablename__ = 'admins'
    ROLE = 'admin'

    username = db.Column(db.String(80), unique=True, nullable=False)

    id_verified = None
    id_type = None


ACCOUNT_MODELS = {'customer': Customer, 'technician': Technician, 'admin': Admin}

TECH_VERIFICATION_STATUSES = {
    'pending': 'Pending Verification',
    'verified': 'Verified',
    'rejected': 'Rejected',
    'needs_correction': 'Requires Correction',
    'suspended': 'Suspended',
}


class TechnicianVerificationEvent(db.Model):
    """One step in a technician's identity verification: a submission by the
    technician or a decision by an admin. Never holds the ID number itself."""
    __tablename__ = 'technician_verification_events'

    id = db.Column(db.Integer, primary_key=True)
    technician_id = db.Column(db.Integer, db.ForeignKey('technicians.id', ondelete='CASCADE'),
                              nullable=False, index=True)
    action = db.Column(db.String(30), nullable=False)   # submitted | resubmitted | approved | rejected | correction_requested | suspended
    status = db.Column(db.String(20), nullable=False)   # status after this step
    reason = db.Column(db.String(500))
    admin_id = db.Column(db.Integer, db.ForeignKey('admins.id', ondelete='SET NULL'))
    actor = db.Column(db.String(120), nullable=False)   # who did it, kept even if that account goes
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    technician = db.relationship('Technician', backref=db.backref(
        'verification_events', order_by='TechnicianVerificationEvent.id.desc()',
        cascade='all, delete-orphan'))


class TechnicianCredential(db.Model):
    """A certificate or achievement a technician adds to their profile. Admins
    and the customers whose jobs they handle can see it."""
    __tablename__ = 'technician_credentials'

    id = db.Column(db.Integer, primary_key=True)
    technician_id = db.Column(db.Integer, db.ForeignKey('technicians.id', ondelete='CASCADE'),
                              nullable=False, index=True)
    title = db.Column(db.String(120), nullable=False)
    issuer = db.Column(db.String(120))
    issued_on = db.Column(db.Date)
    file = db.Column(db.String(64), nullable=False)        # random name in CREDENTIAL_UPLOAD_FOLDER
    mime = db.Column(db.String(40), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    technician = db.relationship('Technician', backref=db.backref(
        'credentials', order_by='TechnicianCredential.id.desc()',
        cascade='all, delete-orphan'))

    @property
    def is_image(self):
        return self.mime.startswith('image/')


class TechnicianEmployee(db.Model):
    """A hired technician as recorded by DEVTech, before they have an account.
    Admins add these (Technician Roster page); a technician can only register
    with a Tech ID listed here, and only when the name, birth date and ID on
    their valid ID match this record. technician_id is set once they register."""
    __tablename__ = 'technician_employees'

    id = db.Column(db.Integer, primary_key=True)
    tech_id = db.Column(db.String(20), unique=True, nullable=False)          # TECH-0042, assigned on hiring
    full_name = db.Column(db.String(100), nullable=False)                    # as printed on their ID
    birth_date = db.Column(db.Date, nullable=False)
    id_type = db.Column(db.String(30), nullable=False)
    id_number = db.Column(db.String(50), nullable=False, index=True)
    hired_on = db.Column(db.Date)
    note = db.Column(db.String(255))
    address = db.Column(db.String(255))
    # Photos of the valid ID the admin checked when hiring (ID_UPLOAD_FOLDER, random names).
    id_front_file = db.Column(db.String(64))
    id_front_mime = db.Column(db.String(40))
    id_back_file = db.Column(db.String(64))
    id_back_mime = db.Column(db.String(40))
    created_by = db.Column(db.String(120))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    technician_id = db.Column(db.Integer, db.ForeignKey('technicians.id', ondelete='SET NULL'),
                              unique=True, nullable=True)
    registered_at = db.Column(db.DateTime)

    technician = db.relationship('Technician', backref=db.backref('employee_record', uselist=False))
ROLES = tuple(ACCOUNT_MODELS)


def get_account(role, account_id):
    """The Customer/Technician/Admin with this id, or None."""
    model = ACCOUNT_MODELS.get(role)
    if not model or not account_id:
        return None
    try:
        return db.session.get(model, int(account_id))
    except (TypeError, ValueError):
        return None


def current_account():
    """The signed-in account (any role), cached for the request."""
    # Keyed by the session identity: g can outlive one request (e.g. an app
    # context held open around several test-client requests).
    ident = (session.get('role'), session.get('user_id'))
    cached = g.get('current_account')
    if cached is None or cached[0] != ident:
        cached = g.current_account = (ident, get_account(*ident))
    return cached[1]


def find_account_by_email(email):
    """Account with this email in any of the three tables (emails are unique overall)."""
    email = (email or '').strip().lower()
    if not email:
        return None
    for model in ACCOUNT_MODELS.values():
        account = model.query.filter(func.lower(model.email) == email).first()
        if account:
            return account
    return None


def email_in_use(email, exclude=None):
    """True if another account (in any table) already uses this email."""
    other = find_account_by_email(email)
    return bool(other and (exclude is None or other.key != exclude.key))


def parse_account_key(key):
    """'technician-3' -> ('technician', 3); anything invalid -> (None, None)."""
    role, _, raw_id = (key or '').partition('-')
    if role in ACCOUNT_MODELS and raw_id.isdigit():
        return role, int(raw_id)
    return None, None


def all_accounts():
    """Every account from all three tables, newest first."""
    rows = Customer.query.all() + Technician.query.all() + Admin.query.all()
    return sorted(rows, key=lambda a: a.created_at or datetime.min, reverse=True)


def login_account(account, remember=False):
    """Start a fresh session for this account."""
    session.clear()
    session.permanent = bool(remember)
    session['user_id'] = account.id
    session['role'] = account.ROLE
    session['username'] = getattr(account, 'username', None) or account.full_name
    session['seen'] = int(time.time())          # last activity, for the idle timeout
    g.pop('current_account', None)


def home_endpoint_for(role):
    return {'admin': 'admin_dashboard', 'technician': 'technician.dashboard'}.get(role, 'user_dashboard')


class ServiceCategory(db.Model):
    __tablename__ = 'service_categories'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    description = db.Column(db.Text)
    icon = db.Column(db.String(50))
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # catalog visuals (match database/migrate_service_categories.sql)
    slug = db.Column(db.String(50), unique=True, nullable=True)
    color = db.Column(db.String(20), nullable=False, default='#2563eb')
    display_order = db.Column(db.Integer, nullable=False, default=100)
    tagline = db.Column(db.String(200))

    services = db.relationship('Service', backref='category', lazy=True)

class Service(db.Model):
    __tablename__ = 'services'

    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey('service_categories.id'), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    price = db.Column(db.Numeric(10, 2), nullable=False)
    # Charged on top of the starting price (0 = no fee). See suggested_service_fee().
    service_fee = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    estimated_hours = db.Column(db.Integer, default=1)
    is_active = db.Column(db.Boolean, default=True)
    device_types = db.Column(db.String(120))      # e.g. "laptop,desktop"; empty = any device
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    bookings = db.relationship('Booking', backref='service', lazy=True)

    @property
    def starting_total(self):
        """Starting price plus service fee: the least a customer pays for this service."""
        return float(self.price or 0) + float(self.service_fee or 0)

    @property
    def device_list(self):
        return [d for d in (self.device_types or '').split(',') if d]

    def fits_device(self, device_label):
        """True if this service is offered for the booking form's device label."""
        key = BOOKING_DEVICE_KEYS.get(device_label)
        return key is None or not self.device_list or key in self.device_list

# Device types on the booking form, and the catalog key each one maps to
# ("Other" fits every service: the customer describes it themselves).
BOOKING_DEVICE_KEYS = {'Laptop': 'laptop', 'Desktop PC': 'desktop', 'Tablet': 'tablet', 'Smartphone': 'smartphone',
                       'Monitor': 'monitor', 'Storage Device': 'storage', 'Other': None}

class Booking(db.Model):
    __tablename__ = 'bookings'
    # Slot capacity checks count bookings per (date, time); the index also lets
    # MySQL lock just that slot while a new booking is being placed.
    __table_args__ = (db.Index('ix_bookings_slot', 'booking_date', 'booking_time'),)

    id = db.Column(db.Integer, primary_key=True)
    booking_number = db.Column(db.String(50), unique=True, nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey('services.id'), nullable=False)
    device_type = db.Column(db.String(50), nullable=False)
    device_brand = db.Column(db.String(50))     # optional, from the booking form
    device_model = db.Column(db.String(80))     # optional, "if known"
    latitude = db.Column(db.Numeric(10, 7))     # home service: where the customer pinned on the map
    longitude = db.Column(db.Numeric(10, 7))
    description = db.Column(db.Text, nullable=False)
    address = db.Column(db.String(255))
    booking_date = db.Column(db.Date, nullable=False)
    booking_time = db.Column(db.Time, nullable=False)
    status = db.Column(db.String(20), default='pending')
    is_in_shop = db.Column(db.Boolean, default=False)
    technician_id = db.Column(db.Integer, db.ForeignKey('technicians.id'), nullable=True, index=True)
    assigned_at = db.Column(db.DateTime, nullable=True)
    terms_accepted_at = db.Column(db.DateTime, nullable=True)   # customer ticked the Terms box
    # Paid by QR when booking and deducted from the final bill: the booking's own
    # transaction is the balance (service price + approved extras - this fee).
    booking_fee = db.Column(db.Numeric(10, 2), nullable=True)
    # Ready for Collection: the customer presses "I received my device"; only then
    # can the technician release the job.
    customer_received_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    transaction = db.relationship('Transaction', backref='booking', uselist=False, foreign_keys='Transaction.booking_id')
    customer = db.relationship('Customer', back_populates='bookings')
    technician = db.relationship('Technician', back_populates='jobs')
    # Older code says booking.user / booking.user_id for the customer.
    user_id = db.synonym('customer_id')
    user = db.synonym('customer')

    def charges(self):
        """What the customer pays for the repair: the service's starting price, its
        service fee, and every extra-work request the customer approved (pending,
        declined and withdrawn requests are not charged). A price of 0 means the
        price is set on diagnosis, so it is not counted yet."""
        from models.technician_models import ApprovalRequest
        price = round(float(self.service.price or 0), 2) if self.service else 0.0
        fee = round(float(self.service.service_fee or 0), 2) if self.service else 0.0
        additional = [{'work': ((a.proposed_work or a.findings or '').strip() or 'Additional work'),
                       'cost': round(float(a.additional_cost or 0), 2)}
                      for a in ApprovalRequest.query.filter_by(booking_id=self.id, status='approved')
                                                    .order_by(ApprovalRequest.id).all()]
        additional_total = round(sum(a['cost'] for a in additional), 2)
        return {'service_price': price, 'price_on_diagnosis': price <= 0, 'service_fee': fee,
                'additional': additional, 'additional_total': additional_total,
                'total': round(price + fee + additional_total, 2)}

class Transaction(db.Model):
    __tablename__ = 'transactions'

    id = db.Column(db.Integer, primary_key=True)
    transaction_number = db.Column(db.String(50), unique=True, nullable=False)
    booking_id = db.Column(db.Integer, db.ForeignKey('bookings.id'), nullable=True)
    order_id = db.Column(db.Integer, db.ForeignKey('orders.id'), nullable=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    payment_method = db.Column(db.String(50), nullable=False)
    payment_status = db.Column(db.String(20), default='pending')
    reference_number = db.Column(db.String(50))
    gcash_reference = db.Column(db.String(50))
    receipt_image = db.Column(db.String(255))
    rejection_reason = db.Column(db.Text)
    reviewed_by = db.Column(db.String(120))         # admin who confirmed / rejected it
    reviewed_at = db.Column(db.DateTime)
    transaction_date = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    order = db.relationship('Order', backref='transactions')
    customer = db.relationship('Customer', back_populates='transactions')
    user_id = db.synonym('customer_id')
    user = db.synonym('customer')
    
    paymongo_checkout_id = db.Column(db.String(64), nullable=True, index=True)
    paymongo_payment_id  = db.Column(db.String(64), nullable=True, index=True)
    paymongo_paid_at     = db.Column(db.DateTime, nullable=True)
    paymongo_intent_id   = db.Column(db.String(64), nullable=True, index=True)   # QR Ph payment

class Refund(db.Model):
    """Money owed back to a customer for a payment (a cancelled paid booking or
    order, or one an admin opens by hand). An admin marks it refunded (how and
    with what reference) or declines it (e.g. the money never arrived)."""
    __tablename__ = 'refunds'

    id = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    booking_id = db.Column(db.Integer, db.ForeignKey('bookings.id'), nullable=True)
    order_id = db.Column(db.Integer, db.ForeignKey('orders.id'), nullable=True)
    amount = db.Column(db.Numeric(10, 2), nullable=False)        # what is owed; set to what was paid back
    reason = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)  # pending|refunded|declined
    method = db.Column(db.String(30))                             # GCash | Cash | Bank transfer
    reference = db.Column(db.String(80))
    note = db.Column(db.Text)
    payout_account = db.Column(db.String(60))                     # where the customer asked for it (GCash number)
    created_by = db.Column(db.String(120), nullable=False, default='system')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    processed_by = db.Column(db.String(120))
    processed_at = db.Column(db.DateTime)

    transaction = db.relationship('Transaction', backref=db.backref('refunds', order_by='Refund.id'))
    customer = db.relationship('Customer')

class Product(db.Model):
    __tablename__ = 'products'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    price = db.Column(db.Numeric(10, 2), nullable=False)
    category = db.Column(db.String(50))
    stock_quantity = db.Column(db.Integer, default=0)
    compatibility = db.Column(db.String(100))
    image_url = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True)
    sale_price = db.Column(db.Numeric(10, 2))      # below price = on sale; empty = regular price
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    cart_items = db.relationship('CartItem', backref='product', lazy=True)
    order_items = db.relationship('OrderItem', backref='product', lazy=True)

    @property
    def on_sale(self):
        return self.sale_price is not None and 0 < self.sale_price < self.price

    @property
    def effective_price(self):
        """What the customer pays now: the sale price while the product is on sale."""
        return self.sale_price if self.on_sale else self.price

    @property
    def discount_percent(self):
        return int(round((1 - self.sale_price / self.price) * 100)) if self.on_sale else 0

class Notification(db.Model):
    """For any account: (user_role, user_id) says whose it is."""
    __tablename__ = 'notifications'
    __table_args__ = (db.Index('ix_notifications_owner', 'user_role', 'user_id', 'is_read'),)

    id = db.Column(db.Integer, primary_key=True)
    user_role = db.Column(db.String(20), nullable=False)
    user_id = db.Column(db.Integer, nullable=False)
    title = db.Column(db.String(100), nullable=False)
    message = db.Column(db.Text, nullable=False)
    type = db.Column(db.String(20), default='info')
    is_read = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Message(db.Model):
    """Sender and recipient can be any kind of account, so each side is (role, id)."""
    __tablename__ = 'messages'
    __table_args__ = (db.Index('ix_messages_recipient', 'recipient_role', 'recipient_id', 'is_read'),
                      db.Index('ix_messages_sender', 'sender_role', 'sender_id'))

    id = db.Column(db.Integer, primary_key=True)
    sender_role = db.Column(db.String(20), nullable=False)
    sender_id = db.Column(db.Integer, nullable=False)
    recipient_role = db.Column(db.String(20), nullable=False)
    recipient_id = db.Column(db.Integer, nullable=False)
    subject = db.Column(db.String(200))
    content = db.Column(db.Text, nullable=False)
    is_read = db.Column(db.Boolean, default=False)
    parent_id = db.Column(db.Integer, db.ForeignKey('messages.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    replies = db.relationship('Message', backref=db.backref('parent', remote_side=[id]), lazy=True)

    @property
    def sender(self):
        return get_account(self.sender_role, self.sender_id)

    @property
    def recipient(self):
        return get_account(self.recipient_role, self.recipient_id)

class MessageAttachment(db.Model):
    """Image or PDF attached to a message. Stored privately under
    instance/uploads/messages and served only to the sender and recipient."""
    __tablename__ = 'message_attachments'

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey('messages.id'), nullable=False, index=True)
    filename = db.Column(db.String(64), nullable=False)
    original_name = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(80), nullable=False)
    size_bytes = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class SupportTicket(db.Model):
    __tablename__ = 'support_tickets'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    subject = db.Column(db.String(200), nullable=False)
    message = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(50), default='general')
    status = db.Column(db.String(20), default='open')     # open (needs a reply) | waiting (on the customer) | resolved
    admin_response = db.Column(db.Text)                   # first-version single reply, kept for old tickets
    assigned_admin_id = db.Column(db.Integer, db.ForeignKey('admins.id'), nullable=True)
    last_message_at = db.Column(db.DateTime)
    last_customer_message_at = db.Column(db.DateTime)
    last_admin_message_at = db.Column(db.DateTime)
    customer_seen_at = db.Column(db.DateTime)
    admin_seen_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    customer = db.relationship('Customer', back_populates='support_tickets')
    assigned_admin = db.relationship('Admin')
    messages = db.relationship('SupportMessage', backref='ticket', lazy=True,
                               order_by='SupportMessage.id', cascade='all, delete-orphan')
    user_id = db.synonym('customer_id')
    user = db.synonym('customer')

    @property
    def unread_for_admin(self):
        return bool(self.last_customer_message_at and
                    (not self.admin_seen_at or self.last_customer_message_at > self.admin_seen_at))

    @property
    def unread_for_customer(self):
        return bool(self.last_admin_message_at and
                    (not self.customer_seen_at or self.last_admin_message_at > self.customer_seen_at))

class SupportMessage(db.Model):
    """One message in a support conversation (customer, admin, or a system note)."""
    __tablename__ = 'support_messages'

    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey('support_tickets.id'), nullable=False, index=True)
    sender_role = db.Column(db.String(20), nullable=False)        # customer | admin | system
    sender_id = db.Column(db.Integer)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class ContactInquiry(db.Model):
    """Message sent from the public landing-page contact form (no account needed)."""
    __tablename__ = 'contact_inquiries'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), nullable=False)
    subject = db.Column(db.String(200), nullable=False)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default='new')   # new | handled
    ip_address = db.Column(db.String(45))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class ActivityLog(db.Model):
    """Who did what. (user_role, user_id) is the actor; both empty for anonymous events."""
    __tablename__ = 'activity_logs'

    id = db.Column(db.Integer, primary_key=True)
    user_role = db.Column(db.String(20), nullable=True)
    user_id = db.Column(db.Integer, nullable=True)
    action = db.Column(db.String(100), nullable=False)
    details = db.Column(db.Text)
    ip_address = db.Column(db.String(45))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def actor(self):
        return get_account(self.user_role, self.user_id)

class SystemSetting(db.Model):
    __tablename__ = 'system_settings'

    id = db.Column(db.Integer, primary_key=True)
    setting_key = db.Column(db.String(50), unique=True, nullable=False)
    value = db.Column(db.Text)
    description = db.Column(db.String(200))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class NavSeen(db.Model):
    """When an account last opened a sidebar section (Notifications, Service Requests,
    Payments...). Its badge counts only what is new since then, so opening the page
    clears it and anything new makes it appear again."""
    __tablename__ = 'nav_seen'
    __table_args__ = (db.UniqueConstraint('user_role', 'user_id', 'section', name='uq_nav_seen'),)
    id = db.Column(db.Integer, primary_key=True)
    user_role = db.Column(db.String(20), nullable=False)
    user_id = db.Column(db.Integer, nullable=False)
    section = db.Column(db.String(30), nullable=False)
    seen_at = db.Column(db.DateTime, nullable=False)

class LoginAttempt(db.Model):
    """Failed sign-ins per portal and email / Tech ID (services/login_guard.py). Kept in
    the database, so the lockout holds on every server instance (Vercel runs several)."""
    __tablename__ = 'login_attempts'

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(190), unique=True, nullable=False)   # '<portal>:<email or Tech ID>'
    failures = db.Column(db.Integer, nullable=False, default=0)    # wrong passwords since the last lockout
    lockouts = db.Column(db.Integer, nullable=False, default=0)    # lockouts in a row: each one lasts twice as long
    locked_until = db.Column(db.DateTime)
    last_failed_at = db.Column(db.DateTime)

class ShoppingCart(db.Model):
    __tablename__ = 'shopping_carts'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    status = db.Column(db.String(20), default='active')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    items = db.relationship('CartItem', backref='cart', lazy=True, cascade='all, delete-orphan')
    customer = db.relationship('Customer', back_populates='shopping_carts')
    user_id = db.synonym('customer_id')
    user = db.synonym('customer')

class CartItem(db.Model):
    __tablename__ = 'cart_items'

    id = db.Column(db.Integer, primary_key=True)
    cart_id = db.Column(db.Integer, db.ForeignKey('shopping_carts.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    quantity = db.Column(db.Integer, default=1)
    price = db.Column(db.Numeric(10, 2))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class DeliveryRider(db.Model):
    """A shop delivery rider. Riders on duty are who the delivery estimate counts
    and who an admin can send an order out with."""
    __tablename__ = 'delivery_riders'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(20))
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    on_duty = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Order(db.Model):
    __tablename__ = 'orders'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    order_number = db.Column(db.String(50), unique=True, nullable=False)
    total_amount = db.Column(db.Numeric(10, 2), nullable=False)
    status = db.Column(db.String(20), default='pending')
    shipping_address = db.Column(db.String(255))
    recipient_name = db.Column(db.String(100))
    recipient_phone = db.Column(db.String(20))
    address_line = db.Column(db.String(255))
    city = db.Column(db.String(50))
    province = db.Column(db.String(50))
    postal_code = db.Column(db.String(10))
    latitude = db.Column(db.Numeric(10, 7))
    longitude = db.Column(db.Numeric(10, 7))
    payment_method = db.Column(db.String(20))
    payment_status = db.Column(db.String(20), default='pending')
    # Delivery: road distance and the window promised at checkout (UTC), the rider,
    # and when the order left the shop / was delivered.
    distance_km = db.Column(db.Numeric(7, 1))
    eta_from = db.Column(db.DateTime)
    eta_to = db.Column(db.DateTime)
    rider_id = db.Column(db.Integer, db.ForeignKey('delivery_riders.id'), nullable=True)
    dispatched_at = db.Column(db.DateTime)
    delivered_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    items = db.relationship('OrderItem', backref='order', lazy=True, cascade='all, delete-orphan')
    rider = db.relationship('DeliveryRider')
    customer = db.relationship('Customer', back_populates='orders')
    user_id = db.synonym('customer_id')
    user = db.synonym('customer')

class OrderItem(db.Model):
    __tablename__ = 'order_items'

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('orders.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    quantity = db.Column(db.Integer, default=1)
    price = db.Column(db.Numeric(10, 2), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class UserPreference(db.Model):
    """Customer preferences (theme, email notifications, ...)."""
    __tablename__ = 'user_preferences'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, unique=True)
    language = db.Column(db.String(10), default='en')
    theme = db.Column(db.String(20), default='light')
    email_notifications = db.Column(db.Boolean, default=True)
    sms_notifications = db.Column(db.Boolean, default=False)
    booking_reminders = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    customer = db.relationship('Customer', back_populates='preferences')
    user_id = db.synonym('customer_id')

# ==================== DECORATORS ====================

def _portal_redirect(role):
    """Where to send a signed-in person who opened another role's page."""
    if role in ('admin', 'technician'):
        return redirect(url_for(home_endpoint_for(role)))
    flash('Please log in to access this page.', 'warning')
    return redirect(url_for('login'))

def login_required(f):
    """Customer pages. Staff are sent to their own portal."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session or session.get('role') != 'customer':
            if request.path.startswith('/api/') and session.get('role') != 'customer':
                return jsonify({'success': False, 'ok': False, 'message': 'Please sign in as a customer.'}), 401
            return _portal_redirect(session.get('role'))
        return f(*args, **kwargs)
    return decorated_function

def account_required(f):
    """Pages any signed-in account may open (each checks access itself)."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_account():
            flash('Please log in to access this page.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in to access this page.', 'warning')
            return redirect(url_for('admin_login'))
        admin = current_account()
        if session.get('role') != 'admin' or not admin or not admin.is_active:
            flash('Admin access required.', 'danger')
            return redirect(url_for('home'))
        return f(*args, **kwargs)
    return decorated_function

PRESENCE_WRITE_INTERVAL_SECONDS = 30

def _end_session(message):
    """Sign out and send the person to their portal's sign-in page (JSON for API calls)."""
    session.clear()
    g.pop('current_account', None)
    if request.path.startswith(('/api/', '/technician/api/')) or request.is_json:
        return jsonify({'ok': False, 'success': False, 'reason': message, 'message': message}), 401
    flash(message, 'warning')
    if request.path.startswith('/technician'):
        return redirect(url_for('technician.login'))
    if request.path.startswith('/admin'):
        return redirect(url_for('admin_login'))
    return redirect(url_for('login'))

def _is_background_request():
    """Not activity: polling a page does by itself (live updates, pings, counters) and
    any data a page fetches on its own (a GET from script, not a page the person opened).
    Only opening a page or sending something (a form, a save) counts. Fewer session
    writes also means a fetch finishing just after sign-out can't put the old session back."""
    if request.path in BACKGROUND_PATHS or request.path.endswith('/monitor'):
        return True
    return request.method == 'GET' and request.headers.get('Sec-Fetch-Mode', 'navigate') != 'navigate'

@app.before_request
def check_session_user():
    """Ends the session of any account that was deleted or deactivated since it
    signed in, or that sat idle too long (sessions without "Remember me"), and
    records presence (throttled, not every request)."""
    if request.endpoint == 'static':
        return
    if not session.get('user_id'):
        return
    user = current_account()
    if not user or not user.is_active:
        return _end_session('Your session has ended. Please sign in again.')
    if not session.permanent:
        now_ts, seen = int(time.time()), session.get('seen')
        idle = app.config['SESSION_IDLE_MINUTES'] * 60
        if seen and now_ts - seen > idle:
            return _end_session(f'You were signed out after {app.config["SESSION_IDLE_MINUTES"]} minutes '
                                'of inactivity. Please sign in again.')
        if not _is_background_request() and (not seen or now_ts - seen >= 30):
            session['seen'] = now_ts
    now = datetime.utcnow()
    if not user.last_active or (now - user.last_active).total_seconds() >= PRESENCE_WRITE_INTERVAL_SECONDS:
        try:
            # Being online is not a profile change: keep updated_at as it is, because the
            # live updates watch it to refresh other people's pages when a profile is edited.
            type(user).query.filter_by(id=user.id).update(
                {'last_active': now, 'updated_at': user.updated_at}, synchronize_session=False)
            from sqlalchemy.orm.attributes import set_committed_value
            set_committed_value(user, 'last_active', now)     # in memory too, without another UPDATE
            db.session.commit()
        except Exception:
            db.session.rollback()

@app.before_request
def _mark_section_seen():
    if request.method != 'GET' or _is_background_request():
        return
    page = SEEN_PAGES.get(request.endpoint or '')
    uid, role = session.get('user_id'), session.get('role')
    if page and uid and role == page[0]:
        mark_seen(role, uid, page[1])

@app.route('/api/ping', methods=['POST'])
@limiter.exempt
def api_ping():
    return jsonify({'ok': True})

@app.route('/api/admin/session-check')
@limiter.exempt
def api_admin_session_check():
    if not session.get('user_id'):
        return jsonify({'ok': False, 'reason': 'logged_out'}), 401
    admin = current_account()
    if session.get('role') != 'admin' or not admin or not admin.is_active:
        return jsonify({'ok': False, 'reason': 'not_admin'}), 401
    return jsonify({'ok': True})
# ==================== HELPER FUNCTIONS ====================

def placeholder_number():
    """Unique stand-in for a NOT NULL UNIQUE number column until the row has an id."""
    return 'TMP-' + secrets.token_hex(8)

# Numbers are built from the row's auto-increment id after flush(), so two
# simultaneous requests can never compute the same one.
def assign_booking_number(booking):
    booking.booking_number = f"BK{datetime.utcnow():%y%m%d}{booking.id:04d}"

EXTRA_TXN_PREFIX = 'EXTRA-'   # EXTRA-<booking number>-<id>: approved extra work on a paid booking

def extra_work_booking(transaction):
    """Booking number an extra-work charge belongs to, or None."""
    number = transaction.transaction_number or ''
    if not number.startswith(EXTRA_TXN_PREFIX):
        return None
    return number[len(EXTRA_TXN_PREFIX):].rsplit('-', 1)[0]

FEE_TXN_PREFIX = 'FEE-'       # FEE-<booking number>-<id>: the booking fee, paid when booking
DEFAULT_BOOKING_FEE = 100

# FEE-NEW-<id>: a booking fee paid through PayMongo before the booking is sent
# (the form can only be submitted once it is paid). It becomes FEE-<booking number>-<id>
# when the booking is made; a paid one that was never used is used for the next booking.
FEE_HOLD_PREFIX = 'FEE-NEW-'


def is_fee_hold(transaction):
    return (transaction.transaction_number or '').startswith(FEE_HOLD_PREFIX)


def not_an_unpaid_fee_hold():
    """Filter: leaves out fee payments a customer started but never paid (no booking yet)."""
    return ~and_(Transaction.payment_status == 'pending', Transaction.transaction_number.like(f'{FEE_HOLD_PREFIX}%'))


def booking_fee_booking(transaction):
    """Booking number a booking-fee charge belongs to, or None."""
    number = transaction.transaction_number or ''
    if not number.startswith(FEE_TXN_PREFIX) or number.startswith(FEE_HOLD_PREFIX):
        return None
    return number[len(FEE_TXN_PREFIX):].rsplit('-', 1)[0]

# Suggested service fee: 10% of the starting price, rounded to the nearest ₱50,
# kept between ₱50 and ₱500. Admins can set any fee from 0 to SERVICE_FEE_LIMIT.
SERVICE_FEE_MIN, SERVICE_FEE_MAX = 50, 500
SERVICE_FEE_LIMIT = 100000


def suggested_service_fee(price):
    from services.service_catalog import suggested_fee
    return suggested_fee(price)


def current_booking_fee():
    """The booking fee set in Admin > Settings (whole pesos), or the default."""
    row = SystemSetting.query.filter_by(setting_key='booking_fee').first()
    try:
        return Decimal(str(int((row.value or '').strip()))) if row else Decimal(DEFAULT_BOOKING_FEE)
    except ValueError:
        return Decimal(DEFAULT_BOOKING_FEE)

def payment_label(transaction):
    """What a payment is for, in words (PayMongo description, receipts)."""
    if transaction.order:
        return f'Shop order {transaction.order.order_number}'
    if booking_fee_booking(transaction):
        return f'Booking fee for {booking_fee_booking(transaction)}'
    if is_fee_hold(transaction):
        return 'DEVTech booking fee'
    if extra_work_booking(transaction):
        return f'Extra work on {extra_work_booking(transaction)}'
    if transaction.booking and transaction.booking.service:
        return transaction.booking.service.name
    return 'DEVTech payment'

def assign_transaction_number(transaction):
    transaction.transaction_number = f"TRX{datetime.utcnow():%y%m%d}{transaction.id:04d}"

def calculate_trend(model, date_column, extra_filter=None, days=7):
    now = datetime.utcnow()
    current_start = now - timedelta(days=days)
    previous_start = now - timedelta(days=days * 2)
    query = model.query
    if extra_filter is not None:
        query = query.filter(extra_filter)
    total_count = query.count()
    current_count = query.filter(date_column >= current_start).count()
    previous_count = query.filter(date_column >= previous_start, date_column < current_start).count()
    if current_count == previous_count:
        direction = 'flat'
    else:
        direction = 'up' if current_count > previous_count else 'down'
    percent = round((current_count / total_count) * 100) if total_count > 0 else 0
    # 'current' = how many were added in the last `days` days; direction compares
    # that with the `days` before it.
    return {'percent': percent, 'direction': direction, 'current': current_count}

def create_notification(user_id, title, message, type='info', email=True, *, role):
    """In-app notification for the (role, user_id) account, also emailed unless
    they turned email off. `role` is required: ids repeat across the three tables."""
    if role not in ACCOUNT_MODELS:
        raise ValueError(f'unknown role {role!r}')
    notification = Notification(user_role=role, user_id=user_id, title=title, message=message, type=type)
    db.session.add(notification)
    db.session.commit()
    if email:
        email_notification(role, user_id, title, message)
    return notification

def notify_admins(title, message, type='info'):
    for admin in Admin.query.filter_by(is_active=True).all():
        create_notification(admin.id, title, message, type, role='admin')

def _external_url(endpoint, **values):
    """Absolute link for emails. APP_BASE_URL (e.g. https://devtech.ph) wins when set,
    which matters behind a proxy; otherwise the current request's host is used."""
    base = os.environ.get('APP_BASE_URL', '').rstrip('/')
    try:
        if base:
            return base + url_for(endpoint, **values)
        return url_for(endpoint, _external=True, **values)
    except RuntimeError:          # no request context (e.g. a CLI command)
        return base or None

def _site_name():
    row = SystemSetting.query.filter_by(setting_key='system_name').first()
    return (row.value if row and row.value else 'DEVTech Computer Services')

def email_notification(role, user_id, title, message):
    """Email a copy of a notification. Skipped when email is off, the account is
    inactive/placeholder, or a customer disabled email notifications."""
    if not email_service.is_enabled(app):
        return False
    user = get_account(role, user_id)
    if not user or not user.is_active or not email_service.deliverable(user.email):
        return False
    if role == 'customer':
        pref = UserPreference.query.filter_by(customer_id=user_id).first()
        if pref is not None and pref.email_notifications is False:
            return False
    endpoint = {'admin': 'admin_notifications', 'technician': 'technician.notifications'}.get(role, 'notifications')
    site_name = _site_name()
    html_body, text_body = email_service.render(title, message, _external_url(endpoint),
                                                'Open notifications', site_name)
    return email_service.queue_email(user.email, f'{title} - {site_name}', html_body, text_body, app)

def log_activity(user_id, action, details=None, ip_address=None, role=None):
    """Record an action. The actor's role defaults to the signed-in role;
    pass role= when logging for someone else (or None for anonymous)."""
    if user_id is not None and role is None:
        role = session.get('role')
    db.session.add(ActivityLog(user_role=role if user_id is not None else None, user_id=user_id,
                               action=action, details=details,
                               ip_address=ip_address or request.remote_addr))
    db.session.commit()

    
# ==================== SCHEMA SELF-HEAL (MySQL) ====================
 
def _try_sql(sql, ok_msg=None):
    try:
        db.session.execute(text(sql))
        db.session.commit()
        if ok_msg:
            print(ok_msg)
        return True
    except Exception as e:
        db.session.rollback()
        return False
 
def create_messages_table():
    with app.app_context():
        try:
            if not db.session.execute(text("SHOW TABLES LIKE 'messages'")).fetchone():
                db.create_all()
            return True
        except Exception as e:
            db.session.rollback()
            print(f"Note: messages table check skipped: {e}")
            return False
 
def create_support_tickets_table():
    with app.app_context():
        try:
            if not db.session.execute(text("SHOW TABLES LIKE 'support_tickets'")).fetchone():
                db.create_all()
            return True
        except Exception as e:
            db.session.rollback()
            print(f"Note: support_tickets check skipped: {e}")
            return False
 
def update_payment_method_column():
    with app.app_context():
        _try_sql("ALTER TABLE transactions MODIFY COLUMN payment_method VARCHAR(50) NOT NULL")
 
def add_receipt_image_column():
    with app.app_context():
        _try_sql("ALTER TABLE transactions ADD COLUMN receipt_image VARCHAR(255) NULL")
 
PROFILE_COLUMNS = [("display_name", "VARCHAR(60) NULL"), ("headline", "VARCHAR(120) NULL"),
                   ("avatar_file", "VARCHAR(64) NULL"), ("avatar_icon", "VARCHAR(30) NULL"),
                   ("avatar_color", "VARCHAR(20) NULL"), ("avatar_frame", "VARCHAR(20) NULL"),
                   ("banner", "VARCHAR(20) NULL")]

def add_profile_columns():
    """Profile look columns (avatar, banner, display name) on all three account tables."""
    with app.app_context():
        for table in ('customers', 'technicians', 'admins'):
            for name, d in PROFILE_COLUMNS:
                _try_sql(f"ALTER TABLE {table} ADD COLUMN {name} {d}")

def add_workflow_columns():
    """Columns and index added by the workflow audit (booking terms, payment
    reviewer, slot index). Safe to run repeatedly."""
    with app.app_context():
        _try_sql("ALTER TABLE bookings ADD COLUMN terms_accepted_at DATETIME NULL")
        _try_sql("ALTER TABLE transactions ADD COLUMN reviewed_by VARCHAR(120) NULL")
        _try_sql("ALTER TABLE transactions ADD COLUMN reviewed_at DATETIME NULL")
        _try_sql("CREATE INDEX ix_bookings_slot ON bookings (booking_date, booking_time)")

def add_technician_verification_columns():
    """Registration details, verification status/decision and ID document columns
    on technicians, for databases created before them. Safe to run repeatedly."""
    with app.app_context():
        for name, d in [("gender", "VARCHAR(20) NULL"), ("birth_date", "DATE NULL"),
                        ("verification_reason", "VARCHAR(500) NULL"),
                        ("verification_submitted_at", "DATETIME NULL"),
                        ("verification_decided_at", "DATETIME NULL"),
                        ("verified_by_admin_id", "INT NULL"),
                        ("id_document_file", "VARCHAR(64) NULL"),
                        ("id_document_mime", "VARCHAR(40) NULL")]:
            _try_sql(f"ALTER TABLE technicians ADD COLUMN {name} {d}")
        if _try_sql("ALTER TABLE technicians ADD COLUMN verification_status VARCHAR(20) NOT NULL DEFAULT 'pending'"):
            # Column just added: technicians verified before it existed stay verified.
            _try_sql("UPDATE technicians SET verification_status = 'verified' WHERE id_verified = 1")
        _try_sql("ALTER TABLE technicians ADD CONSTRAINT fk_technicians_verified_by "
                 "FOREIGN KEY (verified_by_admin_id) REFERENCES admins (id) ON DELETE SET NULL")
        _try_sql("CREATE INDEX ix_technicians_verification_status ON technicians (verification_status)")
        _try_sql("CREATE INDEX ix_technicians_id_number ON technicians (id_number)")

def add_booking_device_columns():
    """Optional device brand / model on bookings (booking form). Safe to repeat."""
    with app.app_context():
        _try_sql("ALTER TABLE bookings ADD COLUMN device_brand VARCHAR(50) NULL")
        _try_sql("ALTER TABLE bookings ADD COLUMN device_model VARCHAR(80) NULL")
        _try_sql("ALTER TABLE bookings ADD COLUMN latitude DECIMAL(10,7) NULL")
        _try_sql("ALTER TABLE bookings ADD COLUMN longitude DECIMAL(10,7) NULL")
        _try_sql("ALTER TABLE bookings ADD COLUMN booking_fee DECIMAL(10,2) NULL")

def add_shop_delivery_columns():
    """Sale prices, delivery tracking on orders and the refund payout account.
    The delivery_riders table itself comes from create_all(). Safe to repeat."""
    with app.app_context():
        _try_sql("ALTER TABLE products ADD COLUMN sale_price DECIMAL(10,2) NULL")
        for col, kind in (('distance_km', 'DECIMAL(7,1)'), ('eta_from', 'DATETIME'), ('eta_to', 'DATETIME'),
                          ('rider_id', 'INT'), ('dispatched_at', 'DATETIME'), ('delivered_at', 'DATETIME')):
            _try_sql(f"ALTER TABLE orders ADD COLUMN {col} {kind} NULL")
        _try_sql("ALTER TABLE orders ADD CONSTRAINT fk_orders_rider FOREIGN KEY (rider_id) REFERENCES delivery_riders(id)")
        _try_sql("ALTER TABLE refunds ADD COLUMN payout_account VARCHAR(60) NULL")

def support_messages_from_ticket(t):
    """An old-style ticket (one message, one reply) as chat messages. Returns True if
    it changed anything. Does not commit."""
    if t.messages:
        return False
    first = t.created_at or datetime.utcnow()
    db.session.add(SupportMessage(ticket_id=t.id, sender_role='customer', sender_id=t.customer_id,
                                  body=f'{t.subject}\n\n{t.message}' if t.subject else t.message, created_at=first))
    t.last_message_at = t.last_customer_message_at = first
    if t.admin_response:
        replied = t.updated_at or first
        db.session.add(SupportMessage(ticket_id=t.id, sender_role='admin', body=t.admin_response, created_at=replied))
        t.last_message_at = t.last_admin_message_at = replied
        t.admin_seen_at = replied
    if t.status == 'in_progress':
        t.status = 'waiting' if t.admin_response else 'open'
    db.session.flush()
    db.session.refresh(t)
    return True

def add_service_fee_and_receipt_columns():
    """Per-service fee, the customer's "I received my device" time, and the
    technician profile-photo notice. Safe to repeat. Services that get the fee
    column now start with the suggested fee for their price."""
    with app.app_context():
        when = 'TIMESTAMP' if db.engine.dialect.name == 'postgresql' else 'DATETIME'
        if _try_sql("ALTER TABLE services ADD COLUMN service_fee DECIMAL(10,2) NOT NULL DEFAULT 0"):
            for svc in Service.query.all():
                svc.service_fee = suggested_service_fee(svc.price)
            db.session.commit()
        _try_sql(f"ALTER TABLE bookings ADD COLUMN customer_received_at {when} NULL")
        _try_sql(f"ALTER TABLE technicians ADD COLUMN photo_notice_at {when} NULL")
        _try_sql("ALTER TABLE technicians ADD COLUMN photo_notice_count INT NOT NULL DEFAULT 0")
        _try_sql(f"ALTER TABLE technicians ADD COLUMN photo_overdue_reported_at {when} NULL")

def add_id_back_and_address_columns():
    """Front and back photos of a technician's ID (roster and registration) and the
    roster address. Safe to repeat."""
    with app.app_context():
        for col, kind in (('id_back_file', 'VARCHAR(64)'), ('id_back_mime', 'VARCHAR(40)')):
            _try_sql(f"ALTER TABLE technicians ADD COLUMN {col} {kind} NULL")
        for col, kind in (('address', 'VARCHAR(255)'), ('id_front_file', 'VARCHAR(64)'),
                          ('id_front_mime', 'VARCHAR(40)'), ('id_back_file', 'VARCHAR(64)'),
                          ('id_back_mime', 'VARCHAR(40)')):
            _try_sql(f"ALTER TABLE technician_employees ADD COLUMN {col} {kind} NULL")


def add_email_confirm_column():
    """Email confirmation for new customer sign-ups. Safe to repeat."""
    with app.app_context():
        _try_sql("ALTER TABLE customers ADD COLUMN email_confirm_pending BOOLEAN NULL")


def ensure_schema():
    """Bring the database up to the models: create missing tables, add missing columns
    (as NULL-able). Hosts like Vercel never run `python app.py` or `flask upgrade-db`, so
    a new column in the code would otherwise break every page that reads that table
    (a 500 on the home page). One query when nothing is missing. Returns what it added."""
    engine = db.engine
    dialect = engine.dialect.name
    if dialect == 'sqlite':
        from sqlalchemy import inspect as sa_inspect
        insp = sa_inspect(engine)
        existing = {t.lower(): {c['name'].lower() for c in insp.get_columns(t)} for t in insp.get_table_names()}
    else:
        where = 'database()' if dialect in ('mysql', 'mariadb') else 'current_schema()'
        rows = db.session.execute(text('SELECT table_name, column_name FROM information_schema.columns '
                                       f'WHERE table_schema = {where}')).fetchall()
        db.session.commit()
        existing = {}
        for table_name, column_name in rows:
            existing.setdefault(str(table_name).lower(), set()).add(str(column_name).lower())
    added = []
    new_tables = [t for name, t in db.metadata.tables.items() if name.lower() not in existing]
    if new_tables:
        db.metadata.create_all(engine, tables=new_tables, checkfirst=True)
        added += [f'table {t.name}' for t in new_tables]
    quote = engine.dialect.identifier_preparer.quote
    for name, table in db.metadata.tables.items():
        have = existing.get(name.lower())
        if have is None:
            continue
        for col in table.columns:
            if col.name.lower() in have:
                continue
            kind = col.type.compile(dialect=engine.dialect)
            if _try_sql(f'ALTER TABLE {quote(name)} ADD COLUMN {quote(col.name)} {kind} NULL'):
                added.append(f'{name}.{col.name}')
    if added:
        app.logger.warning('Database schema updated: %s', ', '.join(added))
    return added


_schema_state = {'checked': False}
_schema_lock = threading.Lock()

def _ensure_schema_once():
    """First request of each server instance (Vercel, or AUTO_SCHEMA_UPDATE=1)."""
    if _schema_state['checked'] or request.endpoint == 'static':
        return
    with _schema_lock:
        if _schema_state['checked']:
            return
        try:
            ensure_schema()
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not check the database schema')
        _schema_state['checked'] = True

if ON_VERCEL or os.environ.get('AUTO_SCHEMA_UPDATE') == '1':
    app.before_request_funcs.setdefault(None, []).insert(0, _ensure_schema_once)

def add_support_chat_columns():
    """Support tickets become conversations: their columns, and each old ticket's
    message and reply carried over as the first chat messages. Safe to repeat."""
    with app.app_context():
        for col, kind in (('assigned_admin_id', 'INT'), ('last_message_at', 'DATETIME'),
                          ('last_customer_message_at', 'DATETIME'), ('last_admin_message_at', 'DATETIME'),
                          ('customer_seen_at', 'DATETIME'), ('admin_seen_at', 'DATETIME')):
            _try_sql(f"ALTER TABLE support_tickets ADD COLUMN {col} {kind} NULL")
        try:
            moved = sum(1 for t in SupportTicket.query.filter(SupportTicket.last_message_at.is_(None)).all()
                        if support_messages_from_ticket(t))
            db.session.commit()
            if moved:
                print(f'Support: {moved} old ticket(s) moved into conversations.')
        except Exception as exc:          # table not there yet on a brand-new database
            db.session.rollback()
            print(f'Note: support conversation backfill skipped: {exc}')

def add_service_device_column():
    """Which device types each service is for. Safe to repeat."""
    with app.app_context():
        _try_sql("ALTER TABLE services ADD COLUMN device_types VARCHAR(120) NULL")

def add_paymongo_columns():
    """PayMongo checkout/payment ids on transactions. Safe to run every
    startup: each statement is a no-op once the column exists."""
    with app.app_context():
        _try_sql("ALTER TABLE transactions ADD COLUMN paymongo_checkout_id VARCHAR(64) NULL")
        _try_sql("ALTER TABLE transactions ADD COLUMN paymongo_payment_id VARCHAR(64) NULL")
        _try_sql("ALTER TABLE transactions ADD COLUMN paymongo_paid_at DATETIME NULL")
        _try_sql("CREATE INDEX ix_transactions_paymongo_checkout ON transactions (paymongo_checkout_id)")
        _try_sql("CREATE INDEX ix_transactions_paymongo_payment ON transactions (paymongo_payment_id)")
        _try_sql("ALTER TABLE transactions ADD COLUMN paymongo_intent_id VARCHAR(64) NULL")
        _try_sql("CREATE INDEX ix_transactions_paymongo_intent ON transactions (paymongo_intent_id)")
        
def add_service_category_columns():
    """Same columns as database/migrate_service_categories.sql, for DBs created before it."""
    with app.app_context():
        for name, d in [("slug", "VARCHAR(50) NULL UNIQUE"),
                        ("color", "VARCHAR(20) NOT NULL DEFAULT '#2563eb'"),
                        ("display_order", "INT NOT NULL DEFAULT 100"),
                        ("tagline", "VARCHAR(200) NULL")]:
            _try_sql(f"ALTER TABLE service_categories ADD COLUMN {name} {d}")
 
PRESENCE_ONLINE_WINDOW_SECONDS = 60
 
def format_time_ago(dt):
    if not dt:
        return None
    seconds = max(0, int((datetime.utcnow() - dt).total_seconds()))
    if seconds < 5: return 'just now'
    if seconds < 60: return f"{seconds} second{'s' if seconds != 1 else ''} ago"
    minutes = seconds // 60
    if minutes < 60: return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    if hours < 24: return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = hours // 24
    if days < 7: return f"{days} day{'s' if days != 1 else ''} ago"
    weeks = days // 7
    if weeks < 5: return f"{weeks} week{'s' if weeks != 1 else ''} ago"
    months = days // 30
    if months < 12: return f"{months} month{'s' if months != 1 else ''} ago"
    years = days // 365
    return f"{years} year{'s' if years != 1 else ''} ago"
 
def is_user_online(last_active):
    return bool(last_active) and (datetime.utcnow() - last_active).total_seconds() <= PRESENCE_ONLINE_WINDOW_SECONDS
 
def get_user_presence(user):
    online = is_user_online(user.last_active)
    return {'is_online': online, 'status': 'online' if online else 'offline',
            'last_active': user.last_active.strftime('%Y-%m-%dT%H:%M:%SZ') if user.last_active else None,
            'last_active_display': 'Online now' if online else (
                format_time_ago(user.last_active) if user.last_active else 'Never logged in')}
  
# ==================== AUTH ROUTES ====================
# Hero picker on the home page: common problems per device, each tied to a real
# catalog service by name. A renamed or hidden service drops out; a device with
# no problems left is hidden.
HOME_PICKER = [
    ('smartphone', 'Phone', 'fa-mobile-screen', [
        ('Cracked screen', 'Smartphone LCD / OLED Screen Replacement'),
        ('Battery drains fast', 'Smartphone Battery Replacement'),
        ("Won't charge", 'Smartphone Not Charging Repair'),
        ('Got wet', 'Smartphone Water Damage Cleaning')]),
    ('laptop', 'Laptop', 'fa-laptop', [
        ('Broken screen', 'Laptop LCD / LED Screen Replacement'),
        ('Runs hot, shuts off', 'Laptop Overheating Repair'),
        ('Keys not working', 'Laptop Keyboard Replacement'),
        ('Virus or pop-ups', 'Virus and Malware Removal')]),
    ('desktop', 'Desktop PC', 'fa-desktop', [
        ("Won't power on", 'Desktop No Power Repair'),
        ('Blue screen errors', 'Blue Screen Error Troubleshooting'),
        ('Slow to start', 'Desktop SSD Upgrade'),
        ('Loud and dusty', 'Desktop Full Internal Cleaning')]),
    ('tablet', 'Tablet', 'fa-tablet-screen-button', [
        ('Touch not responding', 'Tablet Touchscreen / Digitizer Replacement'),
        ('Battery drains fast', 'Tablet Battery Replacement'),
        ("Won't charge", 'Tablet Not Charging Repair'),
        ('Apps keep crashing', 'Tablet Software Problem Repair')]),
    ('monitor', 'Monitor', 'fa-tv', [
        ('No display', 'Monitor No Display Repair'),
        ('Screen flickers', 'Monitor Flickering Repair'),
        ('Picture too dark', 'Monitor Backlight Repair'),
        ('HDMI port loose', 'Monitor HDMI Port Replacement')]),
    ('storage', 'Drive', 'fa-hard-drive', [
        ('Files lost on a hard drive', 'HDD Data Recovery'),
        ('Flash drive unreadable', 'USB Flash Drive Data Recovery'),
        ('Memory card corrupted', 'Memory Card Data Recovery'),
        ('Move files to a new drive', 'Data Transfer to New Storage Device')]),
]


def _category_slug(category):
    return (category.slug or f'cat-{category.id}') if category else None


def home_device_picker():
    wanted = [svc for *_, problems in HOME_PICKER for _, svc in problems]
    found = {s.name: s for s in Service.query.filter(Service.is_active.is_(True), Service.name.in_(wanted)).all()}
    picker = {}
    for key, label, icon, problems in HOME_PICKER:
        rows = []
        for problem, name in problems:
            svc = found.get(name)
            if not svc:
                continue
            slug = _category_slug(svc.category)
            rows.append({'problem': problem, 'service': svc.name, 'price': float(svc.price or 0),
                         'fee': float(svc.service_fee or 0),
                         'url': url_for('book_appointment', category_slug=slug, service=svc.id) if slug
                         else url_for('book_appointment')})
        if rows:
            picker[key] = {'label': label, 'icon': icon, 'problems': rows}
    return picker


@app.route('/')
def home():
    from models.technician_models import ServiceRating
    avg, count = db.session.query(func.avg(ServiceRating.stars), func.count(ServiceRating.id)).one()
    # Real figures from the database; the template hides any that are still zero.
    stats = {
        'repairs_done': Booking.query.filter(Booking.status.in_(FINISHED_STATUSES)).count(),
        'avg_rating': round(float(avg), 1) if avg else None,
        'rating_count': count,
        'technicians': Technician.query.filter_by(is_active=True, id_verified=True).count(),
    }
    # Price board: every category that has bookable services, with its count and lowest price.
    categories = []
    for cat in ServiceCategory.query.filter_by(is_active=True)\
            .order_by(ServiceCategory.display_order, ServiceCategory.name).all():
        active = [s for s in cat.services if s.is_active]
        if active:
            priced = [float(s.price) for s in active if s.price and s.price > 0]
            categories.append({'name': cat.name, 'description': cat.description or cat.tagline or '',
                               'icon': cat.icon or 'fa-screwdriver-wrench', 'slug': _category_slug(cat),
                               'count': len(active), 'min_price': min(priced) if priced else None})
    # 16 random priced services for the scrolling strip (shuffled here: MySQL has no random()).
    priced_services = Service.query.filter(Service.is_active.is_(True), Service.price > 0).all()
    ticker = random.sample(priced_services, min(16, len(priced_services)))
    role = session.get('role')
    dashboard_url = url_for(home_endpoint_for(role)) if session.get('user_id') and role else None
    return render_template('home.html', stats=stats, categories=categories, ticker=ticker,
                           picker=home_device_picker(), dashboard_url=dashboard_url)

@app.route('/contact', methods=['POST'])
@limiter.limit('5 per hour')
def contact():
    """Public contact form on the home page. Stored for the admin Support page."""
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    email = (data.get('email') or '').strip().lower()
    subject = (data.get('subject') or '').strip()
    message = (data.get('message') or '').strip()
    if not (name and email and subject and message):
        return jsonify({'success': False, 'message': 'Please fill in all fields.'}), 400
    if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email) or len(email) > 120:
        return jsonify({'success': False, 'message': 'Please enter a valid email address.'}), 400
    if len(name) > 100 or len(subject) > 200 or len(message) > 5000:
        return jsonify({'success': False, 'message': 'Your message is too long.'}), 400
    inquiry = ContactInquiry(name=name, email=email, subject=subject, message=message,
                             ip_address=request.remote_addr)
    db.session.add(inquiry)
    db.session.commit()
    notify_admins('New Website Inquiry', f'{name}: {subject}')
    return jsonify({'success': True, 'message': "Thank you for your message! We'll get back to you soon."})

# ---- sign-in pages: Post/Redirect/Get + lockout (services/login_guard.py) ----
# A sign-in form never answers its POST with a page: every outcome redirects, so the
# browser's Back and Reload never offer to "resubmit the form". What the person typed
# (never the password) rides along in the session for the next GET.

def _back_to_sign_in(endpoint, identifier, message=None, category='danger'):
    if message:
        flash(message, category)
    session['login_prefill'] = (identifier or '')[:120]
    return redirect(url_for(endpoint))

def _sign_in_page_state(portal):
    """(what was typed last time, seconds this sign-in is still locked for)."""
    from services import login_guard
    typed = session.pop('login_prefill', '')
    return typed, login_guard.seconds_left(portal, typed) if typed else 0

def _signed_in_as(role):
    """Already signed in as this role: its sign-in page sends them home instead."""
    return session.get('role') == role and current_account() is not None

@app.route('/login', methods=['GET', 'POST'])
@limiter.limit('20 per minute')
def login():
    """Customer sign-in only. Technician and admin accounts are not looked up
    here at all, so staff credentials get the same "Invalid email or password"
    as anything else and the page never hints that the staff portals exist."""
    from services import login_guard
    if _signed_in_as('customer'):
        return redirect(url_for('user_dashboard'))
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''
        wait = login_guard.seconds_left('customer', email)
        if wait:
            return _back_to_sign_in('login', email, login_guard.locked_message(wait))
        user = Customer.query.filter(func.lower(Customer.email) == email).first()
        if user and user.check_password(password):
            login_guard.clear('customer', email)
            if not user.is_active:
                return _back_to_sign_in('login', email, 'Your account has been deactivated. Please contact support.')
            if needs_email_confirmation(user):
                session['confirm_resend'] = email
                return _back_to_sign_in('login', email, f'Please confirm your email first: open the link we sent to '
                                        f'{email}. No email? Send a new link below.', 'warning')
            # "Remember me" keeps the session for PERMANENT_SESSION_LIFETIME (7 days);
            # otherwise it ends when the browser closes, or after SESSION_IDLE_MINUTES idle.
            login_account(user, remember=request.form.get('remember'))
            log_activity(user.id, 'login', f'Logged in from {request.remote_addr}')
            return redirect(url_for(home_endpoint_for(user.role)))
        left, locked = login_guard.record_failure('customer', email)
        return _back_to_sign_in('login', email, login_guard.failure_message('Invalid email or password.', left, locked))
    typed, lock = _sign_in_page_state('customer')
    return render_template('auth/login.html', prefill_email=typed, lock_seconds=lock,
                           resend_email=session.pop('confirm_resend', None))

# ---- Google / Facebook sign-in (customers only; the setup is near the top of this file) ----
def _social_sign_in(provider, provider_id, email, full_name, email_verified):
    """Sign in (or sign up) the customer behind this Google/Facebook account."""
    label = SOCIAL_PROVIDERS[provider]
    user = Customer.query.filter_by(oauth_provider=provider, oauth_id=provider_id).first()
    is_new = False
    if not user:
        email = (email or '').strip().lower()
        if not email:
            flash(f'{label} did not share your email address. Allow email access and try again, '
                  'or create an account with your email.', 'danger')
            return redirect(url_for('login'))
        existing = find_account_by_email(email)
        if existing and existing.role != 'customer':
            # A technician's or admin's email: same plain failure as a wrong password,
            # no hint that a staff account exists, and no customer account is made.
            flash('Invalid email or password.', 'danger')
            return redirect(url_for('login'))
        if existing:
            # Joining an existing account by email is only safe when the provider vouches
            # for the address. Google says so (email_verified); Facebook doesn't, so a
            # Facebook account is never joined to a password account by email alone.
            if not email_verified:
                return _back_to_sign_in('login', email, 'An account with this email already exists. Sign in with '
                                        'your email and password, or use "Forgot password?" if you no longer '
                                        'have it.', 'info')
            existing.oauth_provider = existing.oauth_provider or provider
            existing.oauth_id = existing.oauth_id or provider_id
            existing.email_confirm_pending = False      # Google confirmed the address
            user = existing
        else:
            user = Customer(username=_unique_customer_username(email), email=email,
                            full_name=(' '.join((full_name or '').split())[:100] or name_from_email(email)),
                            oauth_provider=provider, oauth_id=provider_id)
            # A random password nobody knows: "Forgot password?" sets a real one later.
            user.password_hash = bcrypt.generate_password_hash(secrets.token_urlsafe(32)).decode('utf-8')
            db.session.add(user)
            is_new = True
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception('%s sign-in could not be saved', label)
            flash(f'{label} sign-in did not finish. Please try again.', 'danger')
            return redirect(url_for('login'))
        if is_new:
            create_notification(user.id, 'Welcome to DEVTech!',
                                'Your account is ready. Add your phone number and address in your profile, '
                                'then book your first repair.', 'success', role='customer')
    if not user.is_active:
        flash('Your account has been deactivated. Please contact support.', 'danger')
        return redirect(url_for('login'))
    login_account(user)
    log_activity(user.id, 'login', f'Logged in with {label} from {request.remote_addr}')
    if is_new:
        flash(f'Welcome! Your account was created with {label}. Add your phone number and address '
              'so the shop can reach you about your repairs.', 'success')
        return redirect(url_for('user_profile'))
    flash(f'Signed in with {label}.', 'success')
    return redirect(url_for('user_dashboard'))


@app.route('/login/<provider>')
@limiter.limit('20 per minute')
def social_login(provider):
    if provider not in SOCIAL_PROVIDERS:
        abort(404)
    if _signed_in_as('customer'):
        return redirect(url_for('user_dashboard'))
    if not social_enabled(provider):
        flash(f'{SOCIAL_PROVIDERS[provider]} sign-in is not set up yet. Sign in with your email and password.', 'info')
        return redirect(url_for('login'))
    return oauth.create_client(provider).authorize_redirect(
        url_for('social_callback', provider=provider, _external=True))


@app.route('/login/<provider>/callback')
@limiter.limit('20 per minute')
def social_callback(provider):
    if provider not in SOCIAL_PROVIDERS or not social_enabled(provider):
        abort(404)
    label = SOCIAL_PROVIDERS[provider]
    if request.args.get('error'):                       # the person pressed Cancel
        flash(f'{label} sign-in was cancelled.', 'info')
        return redirect(url_for('login'))
    client = oauth.create_client(provider)
    try:
        token = client.authorize_access_token()         # also checks the state and, for Google, the ID token
        if provider == 'google':
            info = token.get('userinfo') or client.userinfo(token=token)
            provider_id, email, name = info['sub'], info.get('email'), info.get('name')
            verified = info.get('email_verified') is True
        else:
            info = client.get('me', params={'fields': 'id,name,email'}, token=token).json()
            provider_id, email, name = info['id'], info.get('email'), info.get('name')
            verified = False                            # Facebook doesn't say the address was confirmed
    except Exception as e:                              # expired/forged state, network error, bad answer
        app.logger.warning('%s sign-in failed: %s', label, e)
        flash(f'{label} sign-in did not finish. Please try again.', 'danger')
        return redirect(url_for('login'))
    return _social_sign_in(provider, str(provider_id), email, name, verified)

# ==================== PASSWORD RESET BY EMAIL ====================
# The token carries the account (role + id) plus a fingerprint of the current
# password hash, so it stops working once the password changes (single use)
# and after 1 hour.
RESET_TOKEN_MAX_AGE = 3600

def _reset_serializer():
    return URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='password-reset')

def make_reset_token(user):
    return _reset_serializer().dumps({'role': user.role, 'uid': user.id, 'pw': user.password_hash[-16:]})

def user_from_reset_token(token):
    try:
        data = _reset_serializer().loads(token, max_age=RESET_TOKEN_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict):
        return None
    user = get_account(data.get('role'), data.get('uid'))
    if not user or not user.is_active:
        return None
    if not hmac.compare_digest(user.password_hash[-16:], str(data.get('pw', ''))):
        return None
    return user

# ==================== EMAIL CONFIRMATION (new customer sign-ups) ====================
# A new email sign-up opens the link we email before it can sign in (Chapter 3: "the system
# will send a verification message to confirm the address"). Only while email sending is
# set up: without it nobody could ever confirm, so sign-up then works as before.
CONFIRM_TOKEN_MAX_AGE = 3 * 24 * 3600

def _confirm_serializer():
    return URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='email-confirm')

def make_confirm_token(user):
    return _confirm_serializer().dumps({'uid': user.id, 'email': user.email})

def customer_from_confirm_token(token):
    try:
        data = _confirm_serializer().loads(token, max_age=CONFIRM_TOKEN_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict) or not isinstance(data.get('uid'), int):
        return None
    user = db.session.get(Customer, data['uid'])
    if not user or (user.email or '').lower() != str(data.get('email', '')).lower():
        return None                      # the account's email changed since the link was sent
    return user

def needs_email_confirmation(user):
    return bool(getattr(user, 'email_confirm_pending', False)) and email_service.is_enabled(app)

def send_confirmation_email(user):
    """Email the confirmation link. True when the email service took it."""
    site_name = _site_name()
    link = _external_url('confirm_email', token=make_confirm_token(user))
    html_body, text_body = email_service.render(
        'Confirm your email address',
        f'Hi {user.full_name},\n\nThanks for creating a {site_name} account. Open the link below to confirm '
        'that this is your email address; then you can sign in. The link works for 3 days.\n\n'
        'If you did not sign up, you can ignore this email.',
        link, 'Confirm my email', site_name, footer=email_service.SECURITY_FOOTER)
    return email_service.queue_email(user.email, f'Confirm your {site_name} account', html_body, text_body, app)

@app.route('/confirm-email/<token>')
@limiter.limit('20 per hour')
def confirm_email(token):
    user = customer_from_confirm_token(token)
    if not user:
        flash('This confirmation link is invalid or has expired. Sign in to get a new one.', 'danger')
        return redirect(url_for('login'))
    if user.email_confirm_pending:
        user.email_confirm_pending = False
        db.session.commit()
        log_activity(user.id, 'email_confirmed', 'Email address confirmed', role='customer')
        return _back_to_sign_in('login', user.email, 'Email confirmed. You can sign in now.', 'success')
    return _back_to_sign_in('login', user.email, 'Your email is already confirmed. Please sign in.', 'info')

@app.route('/confirm-email/resend', methods=['POST'])
@limiter.limit('5 per hour')
def resend_confirmation():
    email = (request.form.get('email') or '').strip().lower()
    user = Customer.query.filter(func.lower(Customer.email) == email).first() if email else None
    if user and user.is_active and needs_email_confirmation(user):
        send_confirmation_email(user)
    # The same answer either way, so it never reveals whether an account exists.
    return _back_to_sign_in('login', email, 'If that account still needs confirming, a new link is on its way. '
                            'Check your inbox and spam folder.', 'info')

@app.route('/forgot-password', methods=['GET', 'POST'])
@limiter.limit('5 per hour', methods=['POST'])
def forgot_password():
    enabled = email_service.is_enabled(app)
    portal = request.args.get('portal') if request.args.get('portal') in ('technician', 'admin') else None
    back_url = {'technician': url_for('technician.login'), 'admin': url_for('admin_login')}.get(portal, url_for('login'))
    page = dict(email_enabled=enabled, portal=portal, back_url=back_url)
    if request.method == 'POST' and enabled:
        email = (request.form.get('email') or '').strip().lower()
        user = find_account_by_email(email)
        # Same response whether or not the account exists (no account probing).
        if user and user.is_active and email_service.deliverable(user.email):
            link = _external_url('reset_password', token=make_reset_token(user))
            site_name = _site_name()
            html_body, text_body = email_service.render(
                'Reset your password',
                f'Hi {user.full_name},\n\nWe received a request to reset the password for your '
                f'{site_name} account. The link below works once and expires in 1 hour.\n\n'
                'If you did not ask for this, you can ignore this email; your password stays the same.',
                link, 'Choose a new password', site_name, footer=email_service.SECURITY_FOOTER)
            email_service.queue_email(user.email, f'Reset your {site_name} password', html_body, text_body, app)
            log_activity(user.id, 'password_reset_requested', 'Password reset link emailed', role=user.role)
        return render_template('auth/forgot_password.html', sent=True, **page)
    return render_template('auth/forgot_password.html', sent=False, **page)

@app.route('/reset-password/<token>', methods=['GET', 'POST'])
@limiter.limit('10 per hour', methods=['POST'])
def reset_password(token):
    user = user_from_reset_token(token)
    if not user:
        return render_template('auth/reset_password.html', valid=False), 400
    if request.method == 'POST':
        password = request.form.get('password') or ''
        confirm = request.form.get('confirm') or ''
        from services.password_rules import password_problem as strong_password_problem
        error = strong_password_problem(password)       # the same rule as registration
        if not error and password != confirm:
            error = 'The two passwords do not match.'
        if not error and user.check_password(password):
            error = 'Choose a password different from your current one.'
        if error:
            flash(error, 'danger')
            return render_template('auth/reset_password.html', valid=True, email=user.email), 400
        user.set_password(password)          # also invalidates this link
        if getattr(user, 'email_confirm_pending', False):
            user.email_confirm_pending = False   # the reset link reached this inbox
        db.session.commit()
        log_activity(user.id, 'password_reset', 'Password changed with an email reset link', role=user.role)
        create_notification(user.id, 'Your password was changed',
                            'Your password was just reset using a link sent to this email. '
                            'If this was not you, contact us right away.', 'warning', role=user.role)
        if email_service.is_enabled(app) and email_service.deliverable(user.email):
            site_name = _site_name()
            html_body, text_body = email_service.render(
                'Your password was changed',
                f'Hi {user.full_name},\n\nThe password for your {site_name} account was just changed with a '
                'reset link sent to this email.\n\nIf this was you, there is nothing else to do. If it was not, '
                'reset your password again right away and contact us.',
                _external_url('forgot_password'), 'Reset it again', site_name, footer=email_service.SECURITY_FOOTER)
            email_service.queue_email(user.email, f'Your {site_name} password was changed', html_body, text_body, app)
        session.clear()
        flash('Password updated. Sign in with your new password.', 'success')
        if user.role == 'technician':
            return redirect(url_for('technician.login'))
        if user.role == 'admin':
            return redirect(url_for('admin_login'))
        return redirect(url_for('login'))
    return render_template('auth/reset_password.html', valid=True, email=user.email)

def _unique_customer_username(email):
    base = email.split('@')[0][:60] or 'customer'
    username = base
    while Customer.query.filter_by(username=username).first():
        username = f"{base}{secrets.token_hex(3)}"
    return username

def name_from_email(email):
    """'cara.santos@gmail.com' -> 'Cara Santos': a name for an account registered without one."""
    words = re.split(r'[._\-+]+', email.split('@')[0])
    return ' '.join(w.capitalize() for w in words if w)[:100] or 'Customer'

@app.route('/register', methods=['GET', 'POST'])
@limiter.limit('5 per minute')
def register():
    if request.method == 'POST':
        form = request.form
        full_name = ' '.join((form.get('fullName') or '').split())
        email = (form.get('email') or '').strip().lower()
        password = form.get('password')
        re_password = form.get('rePassword')
        from services.ph_phone import check_ph_mobile, stored_forms
        phone, phone_problem = check_ph_mobile(form.get('phone'))   # +639XXXXXXXXX, or why not

        def again(message, keep=True):
            # Back to the form (Post/Redirect/Get: Back or Reload never re-sends it). What was
            # typed comes back, except passwords; never anything when the email is taken.
            flash(message, 'danger')
            if keep:
                session['register_prefill'] = {'fullName': full_name[:100], 'email': email[:120],
                                               'phone': (form.get('phone') or '')[:20]}
            else:
                session.pop('register_prefill', None)
            return redirect(url_for('register'))

        if not email or not password:
            return again('Please enter your email and a password.')
        if phone_problem:
            return again(phone_problem)
        if len(full_name) > 100:
            return again('Please shorten your name (up to 100 characters).')
        from services.password_rules import password_problem as strong_password_problem
        if strong_password_problem(password):
            return again(strong_password_problem(password))
        if password != re_password:
            return again('Passwords do not match.')
        if email_in_use(email):
            # Nothing about the existing account, and nothing typed, is shown back.
            return again('This email is already registered. Sign in, or use another email.', keep=False)
        # One customer account per mobile number (also finds numbers saved as 09... or 639... before).
        if Customer.query.filter(Customer.phone.in_(stored_forms(phone))).first():
            return again('This mobile number is already registered to another account. '
                         'Sign in, or use a different number.')
        full_name = full_name or name_from_email(email)       # optional: change it later in Profile

        user = Customer(username=_unique_customer_username(email), email=email,
                        full_name=full_name, phone=phone,
                        email_confirm_pending=email_service.is_enabled(app) and email_service.deliverable(email))
        user.set_password(password)
        db.session.add(user)
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception('Registration could not be saved for %s', email)
            return again('Your account could not be created right now. Please try again in a moment.')
        create_notification(user.id, 'Welcome to DEVTech!',
                            'Thank you for registering. Start booking your repair services today!',
                            'success', role='customer')
        session.pop('register_prefill', None)
        if user.email_confirm_pending:
            if send_confirmation_email(user):
                return _back_to_sign_in('login', email, f'Account created. We sent a confirmation link to {email}: '
                                        'open it to activate your account, then sign in.', 'success')
            # The email could not be sent: don't lock the person out of a working account.
            user.email_confirm_pending = False
            db.session.commit()
            app.logger.warning('Confirmation email could not be sent to %s; the account was left usable', email)
        flash('Registration successful! Please log in.', 'success')
        return redirect(url_for('login'))
    return render_template('auth/register.html', form=session.pop('register_prefill', None))

@app.route('/logout')
def logout():
    if 'user_id' in session and session.get('role') in ACCOUNT_MODELS:
        log_activity(session['user_id'], 'logout', 'Logged out')
    session.clear()
    flash('You have been logged out.', 'info')
    return redirect(url_for('home'))

@app.route('/admin/login', methods=['GET', 'POST'])
@limiter.limit('20 per minute')
def admin_login():
    from services import login_guard
    if _signed_in_as('admin'):
        return redirect(url_for('admin_dashboard'))
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''
        wait = login_guard.seconds_left('admin', email)
        if wait:
            return _back_to_sign_in('admin_login', email, login_guard.locked_message(wait))
        user = Admin.query.filter(func.lower(Admin.email) == email).first()
        if user and user.check_password(password) and user.is_active:
            login_guard.clear('admin', email)
            login_account(user, remember=request.form.get('remember'))
            log_activity(user.id, 'admin_login', f'Admin logged in from {request.remote_addr}')
            flash('Welcome to Admin Dashboard!', 'success')
            return redirect(url_for('admin_dashboard'))
        left, locked = login_guard.record_failure('admin', email)
        return _back_to_sign_in('admin_login', email, login_guard.failure_message(
            'Invalid admin credentials or unauthorized access.', left, locked))
    typed, lock = _sign_in_page_state('admin')
    return render_template('auth/admin_login.html', prefill_email=typed, lock_seconds=lock)

def _unique_admin_username(email):
    base = email.split('@')[0][:60] or 'admin'
    username = base
    while Admin.query.filter_by(username=username).first():
        username = f'{base}_{secrets.token_hex(3)}'
    return username

# ---- First-admin setup page (only exists while there is no admin) ----
@app.route('/setup/first-admin', methods=['GET', 'POST'])
@limiter.limit('10 per hour')
def setup_first_admin():
    if Admin.query.first():
        abort(404)
    # Disabled unless SETUP_TOKEN is set; a blank token must never mean "open to anyone".
    expected = os.environ.get('SETUP_TOKEN', '')
    if not expected or not hmac.compare_digest(request.values.get('token', ''), expected):
        abort(404)
    errors, email, name = [], '', ''
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        name = request.form.get('name', '').strip()
        pw, confirm = request.form.get('password', ''), request.form.get('confirm', '')
        if '@' not in email: errors.append('Enter a valid email.')
        if not name: errors.append('Enter your full name.')
        if len(pw) < 8: errors.append('Password must be at least 8 characters.')
        if pw != confirm: errors.append('Passwords do not match.')
        if email and email_in_use(email): errors.append('That email is already registered.')
        if not errors:
            u = Admin(username=_unique_admin_username(email), email=email, full_name=name, is_active=True)
            u.set_password(pw)
            db.session.add(u)
            db.session.commit()
            flash('Admin created. Sign in below.', 'success')
            return redirect(url_for('admin_login'))
    return render_template('setup_first_admin.html', errors=errors, email=email, name=name)


# ==================== USER DASHBOARD ROUTES ====================
def _notifications_for(role, user_id):
    return Notification.query.filter_by(user_role=role, user_id=user_id)

def _unread_messages_for(role, user_id):
    return Message.query.filter_by(recipient_role=role, recipient_id=user_id, is_read=False).count()

# ==================== LIVE UPDATES (polled by static/js/live.js) ====================
# Every few seconds each open page asks /api/live for a small summary: unread
# counts, the newest notification/message ids, and a fingerprint ("stamp") of the
# data that account's pages show. The page updates badges and pop-ups from the
# counts and refreshes itself when the stamp changes - no manual reload needed.

def _count_where(cond):
    return func.sum(sa_case((cond, 1), else_=0))

def _live_stamp(account):
    """Fingerprint of what this account's pages display (messages and notifications
    are tracked separately by id). Changes whenever any of it changes."""
    from models.technician_models import (ApprovalRequest, JobLog, ServiceReport, IncidentReport,
                                          ServiceRating, IntakeRecord)
    q = db.session.query
    role, aid = account.role, account.id
    parts = []

    def add(*columns, where=()):
        parts.append(tuple(q(*columns).filter(*where).one()))

    if role == 'customer':
        mine = q(Booking.id).filter(Booking.customer_id == aid)
        add(func.count(Booking.id), func.max(Booking.updated_at), where=[Booking.customer_id == aid])
        add(func.count(Order.id), func.max(Order.updated_at), where=[Order.customer_id == aid])
        add(func.count(Transaction.id), func.max(Transaction.updated_at), where=[Transaction.customer_id == aid])
        add(func.count(SupportTicket.id), func.max(SupportTicket.updated_at), where=[SupportTicket.customer_id == aid])
        add(func.count(ApprovalRequest.id), func.max(ApprovalRequest.responded_at),
            _count_where(ApprovalRequest.status == 'pending'), where=[ApprovalRequest.booking_id.in_(mine)])
        add(func.max(JobLog.id), where=[JobLog.booking_id.in_(mine)])
        add(func.count(ServiceReport.id), func.max(ServiceReport.updated_at), where=[ServiceReport.booking_id.in_(mine)])
        add(func.count(Refund.id), func.max(Refund.processed_at), where=[Refund.customer_id == aid])
        # Profile edits (name, photo, phone...) of the technicians on their repairs, and of the admins.
        techs = q(Booking.technician_id).filter(Booking.customer_id == aid, Booking.technician_id.isnot(None))
        add(func.count(Technician.id), func.max(Technician.updated_at), where=[Technician.id.in_(techs)])
        add(func.max(Admin.updated_at))
        # What the shop shows every customer: products, services and prices, the booking fee.
        add(func.count(Product.id), func.max(Product.updated_at))
        add(func.count(Service.id), func.sum(Service.price), func.sum(Service.service_fee),
            _count_where(Service.is_active.is_(True)))
        add(func.count(ServiceCategory.id), _count_where(ServiceCategory.is_active.is_(True)))
        add(func.max(SystemSetting.updated_at))
    elif role == 'technician':
        jobs = q(Booking.id).filter(Booking.technician_id == aid)
        add(func.count(Booking.id), func.max(Booking.updated_at), func.max(Booking.assigned_at),
            where=[Booking.technician_id == aid])
        add(func.max(JobLog.id), where=[JobLog.booking_id.in_(jobs)])
        add(func.count(ApprovalRequest.id), func.max(ApprovalRequest.responded_at),
            _count_where(ApprovalRequest.status == 'pending'), where=[ApprovalRequest.technician_id == aid])
        add(func.count(ServiceReport.id), func.max(ServiceReport.updated_at), func.max(ServiceReport.reviewed_at),
            where=[ServiceReport.technician_id == aid])
        add(func.count(IncidentReport.id), func.max(IncidentReport.reviewed_at), where=[IncidentReport.technician_id == aid])
        add(func.count(IntakeRecord.id), func.max(IntakeRecord.id), where=[IntakeRecord.booking_id.in_(jobs)])
        add(func.count(ServiceRating.id), where=[ServiceRating.technician_id == aid])
        add(func.count(Technician.id), _count_where(Technician.id_verified.is_(True)),
            func.max(Technician.verification_decided_at), func.max(Technician.photo_notice_at),
            func.max(Technician.avatar_file), where=[Technician.id == aid])
        # Profile edits of the customers on their jobs, and of the admins.
        customers = q(Booking.customer_id).filter(Booking.technician_id == aid)
        add(func.count(Customer.id), func.max(Customer.updated_at), where=[Customer.id.in_(customers)])
        add(func.max(Admin.updated_at))
    else:   # admin sees everything
        add(func.count(Booking.id), func.max(Booking.updated_at), func.max(Booking.assigned_at))
        add(func.count(Order.id), func.max(Order.updated_at))
        add(func.count(Transaction.id), func.max(Transaction.updated_at))
        add(func.count(SupportTicket.id), func.max(SupportTicket.updated_at))
        add(func.count(ContactInquiry.id), _count_where(ContactInquiry.status == 'new'))
        add(func.count(ApprovalRequest.id), func.max(ApprovalRequest.responded_at))
        add(func.max(JobLog.id))
        add(func.count(ServiceReport.id), func.max(ServiceReport.updated_at), func.max(ServiceReport.reviewed_at))
        add(func.count(IncidentReport.id), func.max(IncidentReport.reviewed_at), _count_where(IncidentReport.status == 'open'))
        add(func.count(ServiceRating.id))
        add(func.count(Refund.id), func.max(Refund.processed_at), _count_where(Refund.status == 'pending'))
        # accounts; MAX(updated_at): a profile edit shows on the admin's pages too
        # (presence pings leave updated_at alone, see the before_request presence write)
        for model in (Customer, Technician, Admin):
            add(func.count(model.id), func.max(model.id), _count_where(model.is_active.is_(True)),
                func.max(model.updated_at))
        add(_count_where(Technician.id_verified.is_(True)), _count_where(Technician.verification_status == 'pending'),
            func.max(Technician.verification_submitted_at), func.max(Technician.verification_decided_at))
    # shared catalogue and settings (shop, services, prices)
    add(func.count(Product.id), func.max(Product.updated_at))
    add(func.count(Service.id), func.max(Service.id), func.sum(Service.price), _count_where(Service.is_active.is_(True)))
    add(func.count(ServiceCategory.id), _count_where(ServiceCategory.is_active.is_(True)))
    add(func.max(SystemSetting.updated_at))
    return hashlib.sha1(repr(parts).encode()).hexdigest()[:16]

def live_state(account):
    role, aid = account.role, account.id
    mine = or_(and_(Message.recipient_role == role, Message.recipient_id == aid),
               and_(Message.sender_role == role, Message.sender_id == aid))
    counts = nav_count_values(role, aid)
    return {
        'n': db.session.query(func.max(Notification.id))
               .filter(Notification.user_role == role, Notification.user_id == aid).scalar() or 0,
        'nu': counts['notifications'],
        'm': db.session.query(func.max(Message.id)).filter(mine).scalar() or 0,
        'mu': _unread_messages_for(role, aid),
        's': _live_stamp(account),
        'c': counts,                     # sidebar badges
        'b': _badge_key(counts),         # changes when any badge changes (another tab opened a page)
    }

# ---- Waiting ("long polling") so updates arrive at once -------------------
# With ?wait=1 the request is held open until this account's live state differs
# from what the page already has (or LIVE_WAIT_SECONDS pass). Any database commit
# in this process wakes waiters immediately; changes made by other worker
# processes are caught by re-checking every LIVE_RECHECK_SECONDS. At most
# LIVE_MAX_WAITERS requests wait per process - beyond that the request answers
# straight away and the page simply polls again a few seconds later.
app.config.setdefault('LIVE_WAIT_SECONDS', float(os.environ.get('LIVE_WAIT_SECONDS') or 25))
app.config.setdefault('LIVE_RECHECK_SECONDS', float(os.environ.get('LIVE_RECHECK_SECONDS') or 1.5))
# On Vercel each held request is a running function: pages poll instead (0 waiters).
app.config.setdefault('LIVE_MAX_WAITERS', int(os.environ.get('LIVE_MAX_WAITERS') or (0 if ON_VERCEL else 32)))
_live_changed = threading.Condition()
_live_generation = [0]
_live_waiters = [0]

def _live_bump(_session):
    with _live_changed:
        _live_generation[0] += 1
        _live_changed.notify_all()

sa_event.listen(SASession, 'after_commit', _live_bump)

# Account columns that are bookkeeping, not profile edits: changing only these keeps
# updated_at as it is, because the live updates watch updated_at to refresh other
# people's pages when a profile (name, photo, phone...) is edited.
NOT_PROFILE_EDITS = {'last_active', 'updated_at', 'photo_notice_at', 'photo_notice_count', 'photo_overdue_reported_at'}

def _keep_updated_at_for_bookkeeping(session, _ctx, _instances):
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.orm.attributes import flag_modified
    for obj in list(session.dirty):
        if not isinstance(obj, AccountMixin):
            continue
        state = sa_inspect(obj)
        changed = {a.key for a in state.attrs if a.history.has_changes()}
        if changed and changed <= NOT_PROFILE_EDITS and 'updated_at' not in changed:
            with session.no_autoflush:
                obj.updated_at = obj.updated_at   # loads it if it was expired
            flag_modified(obj, 'updated_at')      # written back unchanged, so onupdate does not bump it

sa_event.listen(SASession, 'before_flush', _keep_updated_at_for_bookkeeping)

def _live_client_state():
    """What the page says it already shows (None for a plain, non-waiting poll)."""
    if request.args.get('wait') != '1':
        return None
    return {'n': request.args.get('n', type=int), 'm': request.args.get('m', type=int),
            'nu': request.args.get('nu', type=int), 'mu': request.args.get('mu', type=int),
            's': request.args.get('s', ''), 'b': request.args.get('b', '')}

def _live_differs(state, client):
    return any(state[k] != client[k] for k in ('n', 'm', 'nu', 'mu', 's', 'b'))

def _live_wait(account, state, client):
    """Block until state differs from client's view or the wait ends. Returns
    (state, waited) - waited is False when no waiting slot was free."""
    with _live_changed:
        if _live_waiters[0] >= app.config['LIVE_MAX_WAITERS']:
            return state, False
        _live_waiters[0] += 1
    try:
        deadline = time.monotonic() + app.config['LIVE_WAIT_SECONDS']
        role, account_id = account.role, account.id
        while not _live_differs(state, client):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # Never sleep inside a transaction: ending it returns the pooled DB
            # connection (waiting pages must not starve normal requests), releases
            # SQLite read locks that would block writers, and starts a fresh
            # snapshot for the next check so new rows are visible.
            with _live_changed:
                seen = _live_generation[0]
            db.session.rollback()
            with _live_changed:
                _live_changed.wait_for(lambda: _live_generation[0] != seen,
                                       timeout=min(app.config['LIVE_RECHECK_SECONDS'], remaining))
            fresh = get_account(role, account_id)
            if not fresh or not fresh.is_active:
                return None, True
            state = live_state(fresh)
        return state, True
    finally:
        with _live_changed:
            _live_waiters[0] -= 1

@app.route('/api/live')
@limiter.exempt
def api_live():
    account = current_account()
    if not account or not account.is_active:
        return jsonify({'ok': False}), 401
    state = live_state(account)
    client = _live_client_state()
    waited = False
    if client is not None and not _live_differs(state, client):
        state, waited = _live_wait(account, state, client)
        if state is None:                          # account removed or deactivated meanwhile
            session.clear()
            return jsonify({'ok': False}), 401
    since_n = request.args.get('n', type=int)
    since_m = request.args.get('m', type=int)
    if since_n is not None and state['n'] > since_n:
        rows = _notifications_for(account.role, account.id).filter(Notification.id > since_n)\
            .order_by(Notification.id.desc()).limit(5).all()
        state['new_notifications'] = [{'id': n.id, 'title': n.title, 'message': n.message, 'type': n.type}
                                      for n in rows]
    if since_m is not None and state['m'] > since_m:
        rows = Message.query.filter(Message.recipient_role == account.role, Message.recipient_id == account.id,
                                    Message.id > since_m).order_by(Message.id.desc()).limit(5).all()
        new_messages = []
        for m in rows:
            sender = m.sender
            new_messages.append({
                'id': m.id,
                'from': ('DEVTech Support' if m.sender_role == 'admin' and account.role != 'admin'
                         else (sender.shown_name if sender else 'Someone')),
                'preview': message_preview(m)[:140],
                'key': f'{m.sender_role}-{m.sender_id}',
            })
        state['new_messages'] = new_messages
    state['ok'] = True
    state['waited'] = waited
    resp = jsonify(state)
    resp.headers['Cache-Control'] = 'no-store'
    return resp

@app.context_processor
def _inject_live_boot():
    """live_boot() -> the starting live state for this page (or None when signed out)."""
    def live_boot():
        try:
            account = current_account()
            if not account or not account.is_active:
                return None
            return live_state(account)
        except Exception:
            db.session.rollback()
            app.logger.exception('live_boot failed')
            return None
    return {'live_boot': live_boot}

@app.route('/user/dashboard')
@login_required
def user_dashboard():
    user_id = session.get('user_id')
    user = current_account()
    # Full list (was limited to 5, which capped every stat card at 5). Template slices [:3].
    bookings = Booking.query.filter_by(customer_id=user_id).order_by(Booking.created_at.desc()).all()
    transactions = Transaction.query.filter_by(customer_id=user_id).order_by(Transaction.transaction_date.desc()).limit(5).all()
    notifications = _notifications_for('customer', user_id).filter_by(is_read=False)\
        .order_by(Notification.created_at.desc()).limit(5).all()
    unread_messages = _unread_messages_for('customer', user_id)
    return render_template('user/user_dashboard.html', user=user, bookings=bookings,
                           transactions=transactions, notifications=notifications,
                           unread_messages=unread_messages)

# ==================== BOOKING STATUS ROUTES ====================
def _unread_notifs(user_id):
    return unseen_notifications('customer', user_id).order_by(Notification.created_at.desc()).limit(5).all()

@app.route('/total-bookings')
@login_required
def total_bookings():
    uid = session.get('user_id')
    bookings = Booking.query.filter_by(customer_id=uid).order_by(Booking.created_at.desc()).all()
    return render_template('user/total_bookings.html', bookings=bookings, notifications=_unread_notifs(uid))

@app.route('/completed-bookings')
@login_required
def completed_bookings():
    uid = session.get('user_id')
    bookings = Booking.query.filter_by(customer_id=uid, status='completed').order_by(Booking.created_at.desc()).all()
    return render_template('user/completed_bookings.html', bookings=bookings, notifications=_unread_notifs(uid))

@app.route('/inprogress-bookings')
@login_required
def inprogress_bookings():
    uid = session.get('user_id')
    bookings = Booking.query.filter(Booking.customer_id == uid,
                                    Booking.status.in_(['pending', 'confirmed', 'diagnosis_pending', 'in_progress', 'on_hold'])
                                    ).order_by(Booking.created_at.desc()).all()
    return render_template('user/inprogress_bookings.html', bookings=bookings, notifications=_unread_notifs(uid))

@app.route('/pending-bookings')
@login_required
def pending_bookings():
    uid = session.get('user_id')
    bookings = Booking.query.filter_by(customer_id=uid, status='pending').order_by(Booking.created_at.desc()).all()
    return render_template('user/pending_bookings.html', bookings=bookings, notifications=_unread_notifs(uid))

@app.route('/rejected-requests')
@login_required
def rejected_requests():
    uid = session.get('user_id')
    bookings = Booking.query.filter_by(customer_id=uid, status='cancelled').order_by(Booking.created_at.desc()).all()
    return render_template('user/rejected_requests.html', bookings=bookings, notifications=_unread_notifs(uid))

def _booking_transactions(booking):
    """The booking's own transaction plus any extra-work charges billed separately
    (those carry the booking number in their transaction number)."""
    return Transaction.query.filter(or_(
        Transaction.booking_id == booking.id,
        Transaction.transaction_number.like(f'{EXTRA_TXN_PREFIX}{booking.booking_number}-%'),
        Transaction.transaction_number.like(f'{FEE_TXN_PREFIX}{booking.booking_number}-%'))).all()

def settle_cancelled_booking(booking):
    """Bring a cancelled booking's payments and approval requests in line with it.
    Unpaid charges are cancelled (so they can no longer be paid or confirmed) and
    pending extra-work requests are withdrawn. Returns the transactions that were
    already confirmed or had payment proof attached - those need a refund check.
    Does not commit."""
    from models.technician_models import ApprovalRequest
    now = datetime.utcnow()
    for a in ApprovalRequest.query.filter_by(booking_id=booking.id, status='pending').all():
        a.status = 'withdrawn'
        a.responded_at = now.strftime('%Y-%m-%d %H:%M:%S')
    needs_refund_check = []
    for txn in _booking_transactions(booking):
        if txn.payment_status == 'confirmed':
            needs_refund_check.append(txn)
        elif txn.payment_status in ('pending', 'rejected'):
            if txn.receipt_image or txn.gcash_reference or txn.reference_number:
                needs_refund_check.append(txn)      # customer may already have paid
            txn.payment_status = 'cancelled'
            txn.updated_at = now
    return needs_refund_check

REFUND_METHODS = ('GCash', 'PayMongo', 'Cash', 'Bank transfer')

def open_refund(txn, reason, created_by='system', booking=None, order=None):
    """Open a refund for a payment unless one is already pending or done.
    Returns (refund, created). Does not commit."""
    existing = Refund.query.filter(Refund.transaction_id == txn.id,
                                   Refund.status.in_(('pending', 'refunded'))).first()
    if existing:
        return existing, False
    booking = booking or txn.booking
    order = order or txn.order
    refund = Refund(transaction_id=txn.id, customer_id=txn.customer_id,
                    booking_id=booking.id if booking else None, order_id=order.id if order else None,
                    amount=txn.amount, reason=reason[:255], created_by=created_by[:120])
    db.session.add(refund)
    return refund, True

def notify_refund_check(booking, transactions):
    """Open refunds for a cancelled booking's paid (or possibly paid) charges and
    tell admins and the customer. Commits."""
    if not transactions:
        return
    opened = []
    for t in transactions:
        why = (f'Booking {booking.booking_number} cancelled after the payment was confirmed.'
               if t.payment_status == 'confirmed' else
               f'Booking {booking.booking_number} cancelled after the customer sent payment proof. '
               f'Check the money arrived before refunding.')
        refund, created = open_refund(t, why, booking=booking)
        if created:
            opened.append(t)
    db.session.commit()
    for t in list(opened):
        refund = Refund.query.filter_by(transaction_id=t.id, status='pending').first()
        if paymongo_auto_refund(refund):
            opened.remove(t)
    if not opened:
        return
    numbers = ', '.join(t.transaction_number for t in opened)
    notify_admins('Refund to process',
                  f'{booking.booking_number} was cancelled with a paid or possibly paid charge ({numbers}). '
                  f'See Refunds.', 'warning')
    create_notification(booking.customer_id, 'Refund requested',
                        f'Booking {booking.booking_number} was cancelled after a payment. A refund has been '
                        f'opened; you can follow it on your Transactions page.', 'info', role='customer')

@app.route('/booking/<int:booking_id>/cancel', methods=['POST'])
@login_required
def cancel_booking(booking_id):
    user_id = session.get('user_id')
    booking = Booking.query.get_or_404(booking_id)
    if booking.customer_id != user_id:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 403
    if booking.status not in ['pending', 'confirmed']:
        return jsonify({'success': False, 'message': 'This booking cannot be cancelled'}), 400
    booking.status = 'cancelled'
    booking.updated_at = datetime.utcnow()
    refund_check = settle_cancelled_booking(booking)
    db.session.commit()
    notify_admins('Booking Cancelled', f'{booking.booking_number} was cancelled by the customer.', 'warning')
    notify_refund_check(booking, refund_check)
    if booking.technician_id:
        create_notification(booking.technician_id, 'Job Cancelled',
                            f'{booking.booking_number} was cancelled by the customer.', 'warning',
                            role='technician')
    create_notification(user_id, 'Booking Cancelled', f'Your booking {booking.booking_number} has been cancelled.',
                        'warning', role='customer')
    return jsonify({'success': True, 'message': 'Booking cancelled successfully'})

# ==================== NOTIFICATION ROUTES ====================
@app.route('/notifications')
@login_required
def notifications():
    user_id = session.get('user_id')
    notifs = _notifications_for('customer', user_id).order_by(Notification.created_at.desc()).all()
    view = list(notifs)                     # render read-state as it was on arrival
    rendered = render_template('user/notification.html', notifications=view)
    for n in notifs:
        if not n.is_read:
            n.is_read = True
    db.session.commit()
    return rendered

@app.route('/api/notifications/unread-count')
@limiter.exempt
@login_required
def api_notification_unread_count():
    count = unseen_notifications('customer', session.get('user_id')).count()
    return jsonify({'count': count})

def _own_customer_notification(notification_id):
    n = Notification.query.get_or_404(notification_id)
    if n.user_role != 'customer' or n.user_id != session.get('user_id'):
        return None
    return n

@app.route('/notification/<int:notification_id>/read', methods=['POST'])
@login_required
def notification_read(notification_id):
    n = _own_customer_notification(notification_id)
    if not n:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 403
    n.is_read = True
    db.session.commit()
    return jsonify({'success': True, 'message': 'Notification marked as read'})

@app.route('/notification/mark-all-read', methods=['POST'])
@login_required
def notification_mark_all_read():
    _notifications_for('customer', session.get('user_id')).filter_by(is_read=False).update({'is_read': True})
    db.session.commit()
    return jsonify({'success': True, 'message': 'All notifications marked as read'})

@app.route('/notification/<int:notification_id>/delete', methods=['DELETE'])
@login_required
def notification_delete(notification_id):
    n = _own_customer_notification(notification_id)
    if not n:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 403
    db.session.delete(n)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Notification deleted'})

NOTIFICATIONS_PAGE = {'customer': 'notifications', 'technician': 'technician.notifications',
                      'admin': 'admin_notifications'}

@app.route('/notifications/delete-all', methods=['POST'])
@account_required
def notifications_delete_all():
    """Delete every notification of the signed-in account (any role). The page
    asks for confirmation first."""
    me = current_account()
    removed = _notifications_for(me.role, me.id).delete(synchronize_session=False)
    db.session.commit()
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True, 'deleted': removed})
    flash(f'Deleted {removed} notification{"" if removed == 1 else "s"}.' if removed
          else 'There were no notifications to delete.', 'success')
    return redirect(url_for(NOTIFICATIONS_PAGE[me.role]))

@app.route('/notifications/<int:notification_id>/remove', methods=['POST'])
@account_required
def notification_remove(notification_id):
    """Delete one of the signed-in account's own notifications (staff pages)."""
    me = current_account()
    n = Notification.query.get_or_404(notification_id)
    if (n.user_role, n.user_id) != (me.role, me.id):
        abort(404)
    db.session.delete(n)
    db.session.commit()
    return redirect(url_for(NOTIFICATIONS_PAGE[me.role]))

# Where a notification is about, by role and title (notifications store no link).
NOTIFICATION_LINKS = {
    'admin': [
        (('Payment Awaiting Confirmation', 'Cash Collected'), 'admin_payments'),
        (('Refund',), 'admin_refunds'),
        (('Technician Awaiting Verification', 'Technician Registration Updated'), 'admin_tech_verification'),
        (('Service Report Submitted', 'Incident Reported'), 'admin_technician_activity'),
        (('New Support Ticket', 'New Website Inquiry'), 'admin_support'),
        (('Booking', 'New Booking'), 'admin_requests'),
        (('New Message',), 'admin_messages'),
    ],
    'technician': [
        (('New Job Assigned', 'Job Assigned to You', 'Job Reassigned', 'Job Cancelled',
          'Approval', 'Customer'), 'technician.my_jobs'),
        (('New Rating', 'Your password', 'Profile'), 'technician.profile'),
        (('Registration', 'Correction Needed', 'Verification'), 'technician.registration_status'),
        (('New Message',), 'technician.messages'),
    ],
}

def notification_link(role, title):
    """URL of the page a notification is about, or None."""
    for prefixes, endpoint in NOTIFICATION_LINKS.get(role, ()):
        if (title or '').startswith(prefixes):
            return url_for(endpoint)
    return None

app.jinja_env.globals['notification_link'] = notification_link


# ==================== MESSAGE ROUTES ====================
# Both sides of a message can be any kind of account, so every conversation is
# identified by the other person's account key ('technician-3', 'admin-1', ...).
MAX_MESSAGE_LENGTH = 5000
MESSAGE_ATTACHMENT_MAX_BYTES = 5 * 1024 * 1024

def check_message_attachment(file_storage):
    """(checked, error) for an optional attachment; (None, None) if none was sent."""
    if not file_storage or not file_storage.filename:
        return None, None
    from services.upload_service import check_file
    ok, result = check_file(file_storage, MESSAGE_ATTACHMENT_MAX_BYTES)
    return (result, None) if ok else (None, result)

def store_message_attachment(message_id, checked):
    """Write a file already validated by check_message_attachment. Does not commit."""
    data, mime, ext, safe_name = checked
    stored = secrets.token_hex(12) + ext
    folder = app.config['MESSAGE_UPLOAD_FOLDER']
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, stored), 'wb') as fh:
        fh.write(data)
    file_store.saved(os.path.join(folder, stored))
    attachment = MessageAttachment(message_id=message_id, filename=stored, original_name=safe_name[:255],
                                   mime_type=mime, size_bytes=len(data))
    db.session.add(attachment)
    return attachment

def sent_message_json(attachment):
    """Answer to a chat page's background send (customer, admin and technician)."""
    return jsonify({'success': True, 'message': 'Message sent',
                    'time': datetime.utcnow().strftime('%I:%M %p'),
                    'sent_at': datetime.utcnow().isoformat() + 'Z',
                    'attachments': [attachment_info(attachment)] if attachment else []})

def wants_json():
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'

def attachment_info(a):
    return {'url': url_for('message_attachment', attachment_id=a.id), 'name': a.original_name,
            'is_image': a.mime_type.startswith('image/')}

def attachments_by_message(message_ids):
    """{message_id: [attachment_info, ...]} for the given messages."""
    out = {}
    message_ids = list(message_ids)
    if message_ids:
        for a in MessageAttachment.query.filter(MessageAttachment.message_id.in_(message_ids)).all():
            out.setdefault(a.message_id, []).append(attachment_info(a))
    return out

def message_preview(message):
    """Short text for conversation lists; attachment-only messages show a clip."""
    if message is None:
        return 'No messages'
    if message.content:
        return message.content
    return '📎 Attachment'

app.jinja_env.globals['message_preview'] = message_preview

def _is_party(message, account):
    return ((message.sender_role, message.sender_id) == (account.role, account.id) or
            (message.recipient_role, message.recipient_id) == (account.role, account.id))

@app.route('/messages/attachments/<int:attachment_id>')
@account_required
def message_attachment(attachment_id):
    """Only the two people in the conversation can open an attachment."""
    a = MessageAttachment.query.get_or_404(attachment_id)
    m = db.session.get(Message, a.message_id)
    if not m or not _is_party(m, current_account()):
        abort(404)
    path = os.path.join(app.config['MESSAGE_UPLOAD_FOLDER'], a.filename)
    if not file_store.exists(path):
        abort(404)
    # Images display inline; anything else (PDF) downloads.
    return send_file(path, mimetype=a.mime_type, download_name=a.original_name,
                     as_attachment=not a.mime_type.startswith('image/'))

def _thread_filter(a, b):
    """Messages between accounts a and b, in either direction."""
    return or_(and_(Message.sender_role == a.role, Message.sender_id == a.id,
                    Message.recipient_role == b.role, Message.recipient_id == b.id),
               and_(Message.sender_role == b.role, Message.sender_id == b.id,
                    Message.recipient_role == a.role, Message.recipient_id == a.id))

def _can_message(me, other):
    """Admins can message anyone; customers and technicians can message each
    other only if the technician has (or had) one of the customer's jobs."""
    if not me or not other or me.key == other.key:
        return False
    if me.role == 'admin' or other.role == 'admin':
        return True
    roles = {me.role, other.role}
    if roles == {'customer', 'technician'}:
        customer = me if me.role == 'customer' else other
        tech = other if customer is me else me
        return Booking.query.filter_by(customer_id=customer.id, technician_id=tech.id).first() is not None
    return False

def send_message(sender, recipient, content, subject=None, checked=None):
    """Store a message (+ optional attachment) and notify the recipient. Commits."""
    message = Message(sender_role=sender.role, sender_id=sender.id,
                      recipient_role=recipient.role, recipient_id=recipient.id,
                      subject=subject, content=content, is_read=False)
    db.session.add(message)
    db.session.flush()
    attachment = store_message_attachment(message.id, checked) if checked else None
    db.session.commit()
    who = 'DEVTech Support' if sender.role == 'admin' else sender.full_name
    create_notification(recipient.id, 'New Message',
                        f'You have a new message from {who}' + (f': {subject}' if subject else ''),
                        'info', role=recipient.role)
    return message, attachment

def _conversation(other, me, latest=None):
    return {'id': other.id, 'key': other.key, 'name': other.full_name, 'role': other.role,
            'email': other.email, 'account': other,
            'last_message': message_preview(latest) if latest else '',
            'last_from_me': bool(latest and (latest.sender_role, latest.sender_id) == (me.role, me.id)),
            'last_time': latest.created_at if latest else datetime.utcnow(),
            'unread_count': Message.query.filter_by(sender_role=other.role, sender_id=other.id,
                                                    recipient_role=me.role, recipient_id=me.id,
                                                    is_read=False).count(),
            'is_active': False, 'is_online': is_user_online(other.last_active)}

def _load_inbox(me, selected=None):
    """Conversations for account `me` (newest first) and, if `selected` (an account)
    is a valid partner, that thread with its unread messages marked read.
    Returns (conversations, selected_conversation, messages)."""
    partners = set()
    for role, uid in db.session.query(Message.recipient_role, Message.recipient_id)\
            .filter_by(sender_role=me.role, sender_id=me.id).distinct():
        partners.add((role, uid))
    for role, uid in db.session.query(Message.sender_role, Message.sender_id)\
            .filter_by(recipient_role=me.role, recipient_id=me.id).distinct():
        partners.add((role, uid))
    conversations = []
    for role, uid in partners:
        other = get_account(role, uid)
        if not other:
            continue
        latest = Message.query.filter(_thread_filter(me, other)).order_by(Message.created_at.desc()).first()
        conversations.append(_conversation(other, me, latest))
    conversations.sort(key=lambda x: x['last_time'], reverse=True)

    selected_conversation, messages_data = None, []
    if selected is not None:
        selected_conversation = next((c for c in conversations if c['key'] == selected.key), None)
        if not selected_conversation and _can_message(me, selected):
            selected_conversation = _conversation(selected, me)
        if selected_conversation:
            selected_conversation['is_active'] = True
            Message.query.filter_by(sender_role=selected.role, sender_id=selected.id,
                                    recipient_role=me.role, recipient_id=me.id, is_read=False)\
                .update({'is_read': True})
            db.session.commit()
            rows = Message.query.filter(_thread_filter(me, selected)).order_by(Message.created_at.asc()).all()
            files = attachments_by_message(m.id for m in rows)
            messages_data = [SimpleNamespace(content=m.content, created_at=m.created_at, subject=m.subject,
                                             is_sent=(m.sender_role, m.sender_id) == (me.role, me.id),
                                             is_read=bool(m.is_read),
                                             attachments=files.get(m.id, [])) for m in rows]
    return conversations, selected_conversation, messages_data

def _account_from_key(key):
    role, account_id = parse_account_key(key)
    return get_account(role, account_id)

@app.route('/messages')
@account_required
def messages():
    # Staff have their own inboxes with their own layout.
    conv = request.args.get('conv')
    if session.get('role') == 'admin':
        return redirect(url_for('admin_messages', conv=conv))
    if session.get('role') == 'technician':
        return redirect(url_for('technician.messages', thread=conv))
    me = current_account()
    try:
        conversations, selected_conversation, messages_data = _load_inbox(me, _account_from_key(conv))
        # ?list=1 shows just the conversation list (phones show one pane at a time).
        if not selected_conversation and conversations and not request.args.get('list'):
            return redirect(url_for('messages', conv=conversations[0]['key']))
        return render_template('user/messages.html', conversations=conversations,
                               selected_conversation=selected_conversation, messages=messages_data)
    except Exception:
        db.session.rollback()
        app.logger.exception('Loading messages failed')
        flash('Messages could not be loaded. Please try again later.', 'info')
        return render_template('user/messages.html', conversations=[], selected_conversation=None, messages=[])

@app.route('/messages/<conv_key>/send', methods=['POST'])
@login_required
def message_send(conv_key):
    me = current_account()
    if request.mimetype == 'multipart/form-data':
        content = (request.form.get('content') or '').strip()
        upload = request.files.get('attachment')
    else:
        content = ((request.get_json(silent=True) or {}).get('content') or '').strip()
        upload = None
    checked, file_error = check_message_attachment(upload)
    if file_error:
        return jsonify({'success': False, 'message': file_error}), 400
    if not content and not checked:
        return jsonify({'success': False, 'message': 'Write a message or attach a file.'}), 400
    if len(content) > MAX_MESSAGE_LENGTH:
        return jsonify({'success': False, 'message': f'Messages can be at most {MAX_MESSAGE_LENGTH} characters.'}), 400
    recipient = _account_from_key(conv_key)
    if not _can_message(me, recipient):
        return jsonify({'success': False, 'message': 'You cannot message this user.'}), 403
    try:
        _, attachment = send_message(me, recipient, content, checked=checked)
        return sent_message_json(attachment)
    except Exception:
        db.session.rollback()
        app.logger.exception('Sending message failed')
        return jsonify({'success': False, 'message': 'Your message could not be sent. Please try again.'}), 500

@app.route('/messages/new', methods=['POST'])
@login_required
def message_new():
    me = current_account()
    data = request.get_json(silent=True) or {}
    recipient = data.get('recipient')
    subject = (data.get('subject') or '').strip()
    content = (data.get('content') or '').strip()
    if not recipient or not subject or not content:
        return jsonify({'success': False, 'message': 'All fields are required'}), 400
    if len(subject) > 200 or len(content) > MAX_MESSAGE_LENGTH:
        return jsonify({'success': False, 'message': f'Subject must be under 200 characters and message under {MAX_MESSAGE_LENGTH}.'}), 400
    try:
        if recipient == 'technician':
            b = Booking.query.filter(Booking.customer_id == me.id, Booking.technician_id.isnot(None))\
                .order_by(Booking.created_at.desc()).first()
            recipient_user = b.technician if b else None
            if not recipient_user:
                return jsonify({'success': False,
                                'message': 'No technician has been assigned to your bookings yet.'}), 404
        elif recipient in ('support', 'admin'):
            recipient_user = Admin.query.filter_by(is_active=True).order_by(Admin.id).first()
            if not recipient_user:
                return jsonify({'success': False, 'message': 'Recipient not found'}), 404
        else:
            return jsonify({'success': False, 'message': 'Invalid recipient.'}), 400
        if not _can_message(me, recipient_user):
            return jsonify({'success': False, 'message': 'You cannot message this user.'}), 403
        send_message(me, recipient_user, content, subject=subject)
        return jsonify({'success': True, 'message': 'Message sent successfully'})
    except Exception:
        db.session.rollback()
        app.logger.exception('Sending message failed')
        return jsonify({'success': False, 'message': 'Your message could not be sent. Please try again.'}), 500

# ==================== PUBLIC-ISH API ====================
@app.route('/api/available-slots')
def api_available_slots():
    date = request.args.get('date')
    if not date:
        return jsonify({'error': 'Date parameter required'}), 400
    try:
        booking_date = datetime.strptime(date, '%Y-%m-%d').date()
        bookings = Booking.query.filter(Booking.booking_date == booking_date,
                                        Booking.status.in_(SLOT_STATUSES)).all()
        slot_counts = {}
        for b in bookings:
            k = b.booking_time.strftime('%H:%M')
            slot_counts[k] = slot_counts.get(k, 0) + 1
        slots = []
        for hour in range(8, 18):
            t = f"{hour:02d}:00"
            disp = hour - 12 if hour > 12 else hour
            count = slot_counts.get(t, 0)
            slots.append({'time': t, 'booked_count': count, 'max_slots': 5,
                          'available': count < 5 and hour != LUNCH_HOUR, 'lunch': hour == LUNCH_HOUR,
                          'display': f"{disp}:00 {'AM' if hour < 12 else 'PM'}"})
        return jsonify({'date': date, 'slots': slots, 'total_bookings': len(bookings)})
    except ValueError:
        return jsonify({'error': 'Invalid date format'}), 400
 
@app.route('/api/service-categories')
def api_service_categories():
    result = []
    for cat in ServiceCategory.query.filter_by(is_active=True).order_by(ServiceCategory.display_order).all():
        services = Service.query.filter_by(category_id=cat.id, is_active=True).all()
        result.append({'id': cat.id, 'name': cat.name, 'icon': cat.icon or 'fa-tools',
                       'services': [{'id': s.id, 'name': s.name, 'description': s.description,
                                     'price': float(s.price), 'service_fee': float(s.service_fee or 0),
                                     'estimated_hours': s.estimated_hours}
                                    for s in services]})
    return jsonify(result)
 
@app.route('/api/service/<int:service_id>')
def api_service_detail(service_id):
    s = Service.query.get_or_404(service_id)
    return jsonify({'id': s.id, 'name': s.name, 'description': s.description, 'price': float(s.price),
                    'service_fee': float(s.service_fee or 0), 'starting_total': s.starting_total,
                    'estimated_hours': s.estimated_hours, 'category': s.category.name if s.category else None})
 
@app.route('/api/check-availability', methods=['POST'])
def api_check_availability():
    data = request.get_json(silent=True) or {}
    date, time_, service_id = data.get('date'), data.get('time'), data.get('service_id')
    if not date or not time_ or not service_id:
        return jsonify({'error': 'Date, time, and service_id required'}), 400
    try:
        count = Booking.query.filter(Booking.booking_date == datetime.strptime(date, '%Y-%m-%d').date(),
                                     Booking.booking_time == datetime.strptime(time_, '%H:%M').time(),
                                     Booking.status.in_(SLOT_STATUSES)).count()
        return jsonify({'available': count < 5, 'booked_count': count, 'max_slots': 5, 'remaining': 5 - count})
    except ValueError:
        return jsonify({'error': 'Invalid date or time format'}), 400
 
@app.route('/api/check-slot')
def api_check_slot():
    date, time_ = request.args.get('date'), request.args.get('time')
    if not date or not time_:
        return jsonify({'error': 'Date and time parameters required'}), 400
    try:
        booking = Booking.query.filter(Booking.booking_date == datetime.strptime(date, '%Y-%m-%d').date(),
                                       Booking.booking_time == datetime.strptime(time_, '%H:%M').time(),
                                       Booking.status.in_(SLOT_STATUSES)).first()
        return jsonify({'date': date, 'time': time_, 'is_booked': booking is not None,
                        'booking_id': booking.id if booking else None})
    except ValueError:
        return jsonify({'error': 'Invalid date or time format'}), 400
 
@app.route('/api/booked-slots')
def api_booked_slots():
    date = request.args.get('date')
    if not date:
        return jsonify({'error': 'Date parameter required'}), 400
    try:
        booking_date = datetime.strptime(date, '%Y-%m-%d').date()
        bookings = Booking.query.filter(Booking.booking_date == booking_date,
                                        Booking.status.in_(SLOT_STATUSES)).all()
        return jsonify({'date': date, 'booked_slots': [b.booking_time.strftime('%H:%M') for b in bookings],
                        'total_bookings': len(bookings)})
    except ValueError:
        return jsonify({'error': 'Invalid date format'}), 400
 
@app.route('/api/services')
def api_services():
    return jsonify([{'id': s.id, 'name': s.name, 'description': s.description, 'price': float(s.price),
                     'service_fee': float(s.service_fee or 0), 'starting_total': s.starting_total,
                     'category': s.category.name if s.category else None, 'estimated_hours': s.estimated_hours}
                    for s in Service.query.filter_by(is_active=True).all()])
 
# ==================== SERVICE REQUEST / CATALOG / BOOKING ====================
# How the repair bill is paid, both after the repair (values of the booking form's radio
# buttons): GCash / online with a screenshot, or C.A.R (Cash After Repair) at the shop.
BOOKING_PAYMENT_METHODS = ('GCash', 'C.A.R')
LEGACY_BOOKING_METHODS = {'QR Ph': 'GCash'}         # older forms still in a browser tab
LUNCH_HOUR = 12                                     # 12:00 noon is the shop's lunch break
BOOKING_SLOT_HOURS = [h for h in range(8, 18) if h != LUNCH_HOUR]   # 08:00 ... 17:00, on the hour
SLOT_CAPACITY = 5
BOOKING_MAX_DAYS_AHEAD = 90

@app.route('/user/service-request', methods=['GET', 'POST'])
@login_required
def request_service():
    if request.method == 'POST':
        user_id = session.get('user_id')
        service_id = request.form.get('service_id')
        device_type = request.form.get('device_type')
        description = request.form.get('problem_description', '')
        address = request.form.get('service_address')
        booking_date = request.form.get('booking_date')
        booking_time = request.form.get('booking_time')
        is_in_shop = request.form.get('in_shop') == 'on'
        payment_method = request.form.get('payment_method', '')
        payment_method = LEGACY_BOOKING_METHODS.get(payment_method, payment_method)

        if request.form.get('accept_terms') != 'on':
            flash('Please read and accept the Terms of Service to book a repair.', 'danger')
            return redirect(url_for('request_service'))
        if payment_method not in BOOKING_PAYMENT_METHODS:
            flash('Please choose a payment method.', 'danger')
            return redirect(url_for('request_service'))
        fee_setting = current_booking_fee()
        # With PayMongo set up, the booking fee is paid by QR Ph right after booking and
        # confirmed by PayMongo itself. Without it: the shop's own QR and a screenshot.
        fee_online = paymongo_service.is_enabled(app)
        fee_proof = request.files.get('fee_receipt')
        fee_reference = ' '.join((request.form.get('fee_reference') or '').split())
        fee_hold = None
        if fee_setting > 0 and fee_online:
            # The fee must already be paid through PayMongo (scanned before submitting).
            fee_hold = db.session.get(Transaction, request.form.get('fee_transaction_id', type=int) or 0)
            if not fee_hold or fee_hold.customer_id != session.get('user_id') or not is_fee_hold(fee_hold) \
                    or fee_hold.payment_status != 'confirmed':
                flash(f'Pay the ₱{fee_setting:,.2f} booking fee first: scan the QR code, then attach a screenshot '
                      'of the payment.', 'danger')
                return redirect(url_for('request_service'))
        if fee_setting > 0 and not (fee_proof and fee_proof.filename):
            flash(f'Attach a screenshot of your ₱{fee_setting:,.2f} booking fee payment as proof.', 'danger')
            return redirect(url_for('request_service'))
        if len(fee_reference) > 50:
            flash('The reference number is too long (50 characters at most).', 'danger')
            return redirect(url_for('request_service'))
 
        chosen = None
        if service_id == 'other':
            custom_service = request.form.get('custom_service', '').strip()
            if not custom_service:
                flash('Please specify your service requirement.', 'danger')
                return redirect(url_for('request_service'))
            obj = Service.query.filter_by(name='Custom Service').first()
            if not obj:
                cat = ServiceCategory.query.first()
                if not cat:
                    cat = ServiceCategory(name='Custom Services', description='Custom service requests',
                                          icon='fa-tools', is_active=False)   # never shown in the catalog
                    db.session.add(cat)
                    db.session.commit()
                # Hidden from the catalogue: only reachable through "Other".
                obj = Service(category_id=cat.id, name='Custom Service',
                              description='Custom service requested by user.', price=0.00,
                              estimated_hours=1, is_active=False)
                db.session.add(obj)
                db.session.commit()
            service_id_for_booking = obj.id
            description = f"{description}\n\n📝 Custom Service: {custom_service}" if description \
                else f"📝 Custom Service: {custom_service}"
        else:
            chosen = db.session.get(Service, int(service_id)) if str(service_id or '').isdigit() else None
            if not chosen or not chosen.is_active:
                flash('That service is not available. Please choose another one.', 'danger')
                return redirect(url_for('request_service'))
            service_id_for_booking = chosen.id
 
        if device_type not in BOOKING_DEVICE_KEYS:
            flash('Please choose your device type.', 'danger')
            return redirect(url_for('request_service'))
        if service_id != 'other' and chosen and not chosen.fits_device(device_type):
            flash(f'{chosen.name} is not offered for a {device_type.lower()}. Please choose a service for your device.',
                  'danger')
            return redirect(url_for('request_service'))
        specific, why = troubleshooter.is_specific(description)
        if not specific:
            flash(why, 'danger')
            return redirect(url_for('request_service'))
        if device_type == 'Other':
            custom_device = request.form.get('custom_device', '').strip()
            if not custom_device:
                flash('Please specify your device type.', 'danger')
                return redirect(url_for('request_service'))
            device_type = custom_device
        device_type = (device_type or '').strip()
        if not device_type or len(device_type) > 50:
            flash('Please select a device type (up to 50 characters).', 'danger')
            return redirect(url_for('request_service'))
        device_brand = ' '.join((request.form.get('device_brand') or '').split())
        device_model = ' '.join((request.form.get('device_model') or '').split())
        if len(device_brand) > 50 or len(device_model) > 80:
            flash('Please shorten the device brand (up to 50 characters) or model (up to 80).', 'danger')
            return redirect(url_for('request_service'))
        if address and len(address) > 255:
            flash('Please shorten the service address (up to 255 characters).', 'danger')
            return redirect(url_for('request_service'))
        if not booking_date or not booking_time:
            flash('Please select a booking date and time.', 'danger')
            return redirect(url_for('request_service'))
        if not is_in_shop and not address:
            flash('Please provide an address for home service or select in-shop repair.', 'danger')
            return redirect(url_for('request_service'))
 
        try:
            booking_date_obj = datetime.strptime(booking_date, '%Y-%m-%d').date()
            booking_time_obj = datetime.strptime(booking_time, '%H:%M').time()
        except ValueError:
            flash('Invalid date or time format.', 'danger')
            return redirect(url_for('request_service'))
 
        # Server-side location check for home service (client check alone is bypassable)
        lat = lng = None
        if not is_in_shop:
            try:
                lat = float(request.form.get('pinned_lat', ''))
                lng = float(request.form.get('pinned_lng', ''))
                if not geo.inside_tacloban(lat, lng):          # the real city outline, not a box
                    raise ValueError
            except ValueError:
                flash('Please pin your location on the map, inside Tacloban City.', 'danger')
                return redirect(url_for('request_service'))
 
        if (booking_time_obj.minute or booking_time_obj.second
                or booking_time_obj.hour not in BOOKING_SLOT_HOURS):
            flash('Please choose one of the listed time slots (8:00 AM to 5:00 PM; 12:00 noon is the '
                  'lunch break).', 'danger')
            return redirect(url_for('request_service'))
        if datetime.combine(booking_date_obj, booking_time_obj) < datetime.now():
            flash('That time has already passed. Please choose a later slot.', 'danger')
            return redirect(url_for('request_service'))
        if booking_date_obj > (datetime.now() + timedelta(days=BOOKING_MAX_DAYS_AHEAD)).date():
            flash(f'Bookings can be made up to {BOOKING_MAX_DAYS_AHEAD} days ahead.', 'danger')
            return redirect(url_for('request_service'))

        # The booking fee screenshot is stored before the slot is locked (storing it can
        # mean an upload), and removed again if the booking can't be made.
        service_obj = db.session.get(Service, service_id_for_booking)
        # Starting price plus the service's own service fee. The booking fee is paid now
        # and deducted from the final bill; it never exceeds a listed price.
        price = Decimal(service_obj.price or 0) + Decimal(service_obj.service_fee or 0)
        fee = min(fee_setting, price) if price > 0 else fee_setting
        if fee_hold:
            fee = Decimal(fee_hold.amount)          # what was actually paid
        receipt_name = None
        if fee > 0:
            receipt_name, problem = save_payment_proof(fee_proof, 'fee')
            if problem:
                flash(problem, 'danger')
                return redirect(url_for('request_service'))

        def drop_receipt():
            if receipt_name:
                file_store.removed(os.path.join(app.config['RECEIPT_UPLOAD_FOLDER'], receipt_name))

        # Lock this slot's bookings so two requests can't both take the last place
        # (MySQL row/gap locks on ix_bookings_slot; a no-op on SQLite).
        in_slot = Booking.query.filter(Booking.booking_date == booking_date_obj,
                                       Booking.booking_time == booking_time_obj,
                                       Booking.status.in_(SLOT_STATUSES)).with_for_update().all()
        mine = next((b for b in in_slot if b.customer_id == user_id), None)
        if mine:
            db.session.rollback()
            drop_receipt()
            flash(f'You already have booking #{mine.booking_number} at that time.', 'info')
            return redirect(url_for('total_bookings'))
        if len(in_slot) >= SLOT_CAPACITY:
            db.session.rollback()
            drop_receipt()
            flash('This time slot is fully booked. Please choose another time.', 'danger')
            return redirect(url_for('request_service'))
 
        booking = Booking(booking_number=placeholder_number(), user_id=user_id, service_id=service_id_for_booking,
                          device_type=device_type, device_brand=device_brand or None,
                          device_model=device_model or None,
                          description=description or 'No description provided',
                          address=address if not is_in_shop else 'In-shop repair',
                          latitude=lat, longitude=lng,
                          booking_date=booking_date_obj, booking_time=booking_time_obj,
                          is_in_shop=is_in_shop, status='pending', terms_accepted_at=datetime.utcnow())
        db.session.add(booking)
        db.session.flush()
        assign_booking_number(booking)
        booking_number = booking.booking_number
        booking.booking_fee = fee or None
        # The booking's own charge is the balance, paid after the repair.
        transaction = Transaction(transaction_number=placeholder_number(), booking_id=booking.id,
                                  user_id=user_id, amount=max(price - fee, Decimal('0')),
                                  payment_method=payment_method, payment_status='pending')
        db.session.add(transaction)
        db.session.flush()
        assign_transaction_number(transaction)
        fee_txn = None
        if fee_hold:
            # Attach the paid fee to this booking, once (two tabs can't both use it).
            claimed = Transaction.query.filter(
                Transaction.id == fee_hold.id, Transaction.payment_status == 'confirmed',
                Transaction.transaction_number.like(f'{FEE_HOLD_PREFIX}%')).update(
                {'transaction_number': f'{FEE_TXN_PREFIX}{booking_number}-{fee_hold.id}',
                 'receipt_image': receipt_name, 'gcash_reference': fee_reference or None,
                 'reference_number': fee_reference or None, 'updated_at': datetime.utcnow()},
                synchronize_session=False)
            if claimed != 1:
                db.session.rollback()
                drop_receipt()
                flash('That booking fee payment was already used for another booking. Please try again.', 'danger')
                return redirect(url_for('request_service'))
        elif fee > 0 and fee_online:
            fee_txn = Transaction(transaction_number=placeholder_number(), user_id=user_id, amount=fee,
                                  payment_method='paymongo', payment_status='pending')
        elif fee > 0:
            fee_txn = Transaction(transaction_number=placeholder_number(), user_id=user_id, amount=fee,
                                  payment_method='GCash', payment_status='pending', receipt_image=receipt_name,
                                  gcash_reference=fee_reference or None, reference_number=fee_reference or None)
        if fee_txn:
            db.session.add(fee_txn)
            db.session.flush()
            fee_txn.transaction_number = f'{FEE_TXN_PREFIX}{booking_number}-{fee_txn.id}'
        db.session.commit()
        later = ('pay the balance by GCash with a screenshot' if payment_method == 'GCash'
                 else 'pay the balance in cash at the shop')
        if fee_hold:
            create_notification(user_id, 'Booking Created',
                                f'Your booking #{booking_number} has been sent with your ₱{fee:,.2f} booking fee '
                                f'paid; it is deducted from your final bill. After the repair, {later}.',
                                'info', role='customer')
            notify_admins('New Booking: Fee Paid',
                          f'{booking_number}: the ₱{fee:,.2f} booking fee was paid through PayMongo (receipt '
                          'screenshot attached). It can be approved.', 'info')
            flash(f'Booking #{booking_number} sent. Your ₱{fee:,.2f} booking fee is paid and will be deducted '
                  f'from your final bill.', 'success')
            return redirect(url_for('total_bookings', booked=booking_number))
        if fee_txn and fee_online:
            create_notification(user_id, 'Booking Created',
                                f'Your booking #{booking_number} has been created. Pay the ₱{fee:,.2f} booking fee '
                                f'by QR to confirm it; it is deducted from your final bill. After the repair, '
                                f'{later}.', 'info', role='customer')
            flash(f'Booking #{booking_number} created. Scan the QR code to pay the ₱{fee:,.2f} booking fee; '
                  f'it is confirmed automatically and deducted from your final bill.', 'success')
            return redirect(url_for('total_bookings', pay=fee_txn.id, booked=booking_number))
        if fee_txn:
            create_notification(user_id, 'Booking Created',
                                f'Your booking #{booking_number} has been sent. We are checking your ₱{fee:,.2f} '
                                f'booking fee payment; it is deducted from your final bill. After the repair, '
                                f'{later}.', 'info', role='customer')
            notify_admins('Booking Fee Awaiting Confirmation',
                          f'{booking_number}: the customer sent a ₱{fee:,.2f} booking fee screenshot. '
                          'Check it under Payments before approving the booking.', 'info')
            flash(f'Booking #{booking_number} sent. We are checking your ₱{fee:,.2f} booking fee payment; '
                  f'it is deducted from your final bill.', 'success')
            return redirect(url_for('total_bookings', booked=booking_number))
        create_notification(user_id, 'Booking Created',
                            f'Your booking #{booking_number} has been sent. After the repair, {later}.', 'info',
                            role='customer')
        flash(f'Booking created successfully! Booking #: {booking_number}', 'success')
        return redirect(url_for('total_bookings', booked=booking_number))
 
    # One booking page for everyone: /user/book (its form posts back here).
    return redirect(url_for('book_appointment'))

@app.route('/api/booking-fee', methods=['POST'])
@login_required
def api_booking_fee():
    """The booking form's fee payment, paid by PayMongo QR before the booking is sent.
    A paid fee not used yet is used first; otherwise the open one is reused (or a new one
    started when the amount changed). Returns {status: paid|pending|none, transaction_id, amount}."""
    if not paymongo_service.is_enabled(app):
        return jsonify({'status': 'unavailable', 'message': 'Paying by QR is not available right now.'}), 400
    fee_setting = current_booking_fee()
    if fee_setting <= 0:
        return jsonify({'status': 'none'})
    uid = session.get('user_id')
    sid = str((request.get_json(silent=True) or {}).get('service_id') or '')
    if sid == 'other':
        price = Decimal(0)
    else:
        svc = db.session.get(Service, int(sid)) if sid.isdigit() else None
        if not svc or not svc.is_active:
            return jsonify({'status': 'error', 'message': 'Choose a service first.'}), 400
        price = Decimal(svc.price or 0) + Decimal(svc.service_fee or 0)
    fee = (min(fee_setting, price) if price > 0 else fee_setting).quantize(Decimal('0.01'))
    holds = Transaction.query.filter(Transaction.customer_id == uid,
                                     Transaction.transaction_number.like(f'{FEE_HOLD_PREFIX}%'))
    paid = holds.filter(Transaction.payment_status == 'confirmed').order_by(Transaction.id).first()
    if paid:
        return jsonify({'status': 'paid', 'transaction_id': paid.id, 'amount': f'{paid.amount:,.2f}'})
    hold = holds.filter(Transaction.payment_status == 'pending').order_by(Transaction.id.desc()).first()
    if hold and Decimal(hold.amount) != fee:
        hold.payment_status = 'cancelled'          # a payment made on it later is refunded automatically
        hold = None
    if not hold:
        hold = Transaction(transaction_number=placeholder_number(), user_id=uid, amount=fee,
                           payment_method='paymongo', payment_status='pending')
        db.session.add(hold)
        db.session.flush()
        hold.transaction_number = f'{FEE_HOLD_PREFIX}{hold.id}'
    db.session.commit()
    return jsonify({'status': 'pending', 'transaction_id': hold.id, 'amount': f'{hold.amount:,.2f}'})

@app.route('/user/services')
@login_required
def service_catalog():
    # Only bookable services, and only categories that have some (a hidden
    # service or an empty category never shows up).
    catalog = []
    for cat in ServiceCategory.query.filter_by(is_active=True)\
            .order_by(ServiceCategory.display_order, ServiceCategory.name).all():
        services = sorted((s for s in cat.services if s.is_active), key=lambda s: s.id)
        if services:
            catalog.append((cat, services))
    return render_template('user/service_catalog.html', catalog=catalog,
                           categories=[cat for cat, _ in catalog],
                           notifications=_unread_notifs(session.get('user_id')))
 
@app.route('/user/book', methods=['GET', 'POST'])
@app.route('/user/book/<category_slug>', methods=['GET', 'POST'])
@login_required
def book_appointment(category_slug=None):
    if request.method == 'POST':
        return request_service()
    category = None
    if category_slug:
        category = ServiceCategory.query.filter_by(slug=category_slug, is_active=True).first()
        if not category and category_slug.startswith('cat-') and category_slug[4:].isdigit():
            category = ServiceCategory.query.get(int(category_slug[4:]))
        if not category:
            abort(404)
    q = Service.query.filter_by(is_active=True)
    if category:
        q = q.filter_by(category_id=category.id)
    return render_template('user/book_appointment.html', services=q.order_by(Service.name).all(),
                           category=category, device_types=list(BOOKING_DEVICE_KEYS),
                           notifications=_unread_notifs(session.get('user_id')))
 
# ==================== DEVICE MONITOR ====================
 
@app.route('/user/monitor-device')
@app.route('/user/monitor-device/<int:booking_id>')
@login_required
def monitor_device(booking_id=None):
    uid = session['user_id']
    if booking_id is None:
        b = Booking.query.filter_by(user_id=uid).filter(
                Booking.status.in_(['confirmed', 'in_progress', 'on_hold'])
            ).order_by(Booking.created_at.desc()).first() \
            or Booking.query.filter_by(user_id=uid).order_by(Booking.created_at.desc()).first()
        if not b:
            flash('You have no bookings to monitor yet.', 'info')
            return redirect(url_for('total_bookings'))
        return redirect(url_for('monitor_device', booking_id=b.id))
    booking = Booking.query.get_or_404(booking_id)
    if booking.user_id != uid:
        abort(403)
    return render_template('user/monitor_device.html', booking=booking, notifications=_unread_notifs(uid))
 
@app.route('/api/booking/<int:booking_id>/monitor')
@limiter.exempt
@login_required
def api_booking_monitor(booking_id):
    from models.technician_models import (JobLog, ServiceRating, ServiceReport, ApprovalRequest,
                                          technician_rating)
    from blueprints.technician_api import approval_dict
    b = Booking.query.get(booking_id)
    if not b or b.user_id != session['user_id']:
        return jsonify({'ok': False, 'reason': 'Not found.'}), 404

    keys = [s[0] for s in STAGES]
    if b.status == 'cancelled':   idx = 0
    elif b.status == 'on_hold':   idx = keys.index('in_progress')
    else:                         idx = keys.index(b.status) if b.status in keys else 0

    rep = ServiceReport.query.filter_by(booking_id=b.id).order_by(ServiceReport.id.desc()).first()
    done = bool(rep and rep.status == 'submitted')
    repair = {'diagnosis': rep.diagnosis,
              'outcome': rep.outcome if done else None,
              'recommendations': rep.recommendations if done else None} \
             if rep and rep.diagnosis else None

    tech = None
    if b.technician:
        t = b.technician
        avg, cnt = technician_rating(t.id)
        tech = {'id': t.id, 'key': t.key, 'name': t.full_name, 'verified': bool(t.id_verified),
                'role': t.headline or 'Technician',
                'initials': ''.join(w[0] for w in (t.full_name or '').split()[:2]).upper() or 'T',
                'avatar': t.avatar_url,
                'rating': avg, 'rating_count': cnt,          # avg is None until someone rates them
                'phone': t.phone, 'email': t.email,
                'credentials': [{'title': c.title, 'issuer': c.issuer,
                                 'issued': c.issued_on.strftime('%b %Y') if c.issued_on else '',
                                 'url': url_for('credential_file', cred_id=c.id), 'isImage': c.is_image}
                                for c in t.credentials]}

    rating = ServiceRating.query.filter_by(booking_id=b.id).first()
    logs = JobLog.query.filter_by(booking_id=b.id).order_by(JobLog.id.desc()).all()
    txn = b.transaction
    fmt = lambda d, f: d.strftime(f) if d else ''
    return jsonify({
        'ok': True,
        'booking': {'number': b.booking_number, 'status': b.status,
                    'statusLabel': STATUS_LABELS.get(b.status, b.status),
                    'service': b.service.name, 'description': b.description,
                    'deviceType': b.device_type, 'isInShop': b.is_in_shop,
                    'deviceBrandModel': ' '.join(x for x in (b.device_brand, b.device_model) if x),
                    # in-shop: where to bring it
                    'address': (f"In-shop at {_setting_values('contact_address').get('contact_address') or geo.DEFAULT_SHOP['address']}"
                                if b.is_in_shop else b.address),
                    'scheduledDate': fmt(b.booking_date, '%b %d, %Y'),
                    'scheduledTime': fmt(b.booking_time, '%I:%M %p'),
                    'createdAt': fmt(b.created_at, '%b %d, %Y %I:%M %p'),
                    'updatedAt': fmt(b.updated_at, '%b %d, %Y %I:%M %p')},
        'stages': [{'key': k, 'label': l, 'icon': i} for k, l, i in STAGES],
        'stageIndex': idx,
        'payment': {'method': txn.payment_method, 'status': txn.payment_status,
                    'amount': float(txn.amount)} if txn else None,
        'technician': tech,
        'repair': repair,
        'approval': approval_dict(ApprovalRequest.query.filter_by(booking_id=b.id, status='pending').first()),
        # Ready for Collection: the customer confirms they have the device before it can be released.
        'receipt': {'canConfirm': b.status == 'completed' and not b.customer_received_at,
                    'confirmedAt': fmt(b.customer_received_at, '%b %d, %Y %I:%M %p'),
                    'released': b.status == 'released'}
                   if b.technician_id and b.status in ('completed', 'released') else None,
        'canRate': bool(b.status in FINISHED_STATUSES and b.technician_id and not rating),
        'rateLater': bool(b.technician_id and not rating and b.status not in FINISHED_STATUSES
                          and b.status != 'cancelled'),
        'rating': {'stars': rating.stars, 'experience': rating.experience,
                   'improvement': rating.improvement,
                   'submittedAt': fmt(rating.submitted_at, '%b %d, %Y')} if rating else None,
        'timeline': [{'action': l.action, 'text': l.text, 'by': l.by_name, 'at': l.at}
                     for l in logs
                     if l.action in ('assign', 'status', 'intake', 'diagnosis', 'approval', 'received', 'release')],
    })

@app.route('/api/booking/<int:booking_id>/received', methods=['POST'])
@login_required
def api_booking_received(booking_id):
    """The customer confirms they have their device back (Ready for Collection).
    Only then can the technician release the job."""
    from models.technician_models import JobLog
    b = db.session.get(Booking, booking_id)
    if not b or b.user_id != session['user_id'] or session.get('role') != 'customer':
        return jsonify({'ok': False, 'reason': 'Not found.'}), 404
    if b.customer_received_at:
        return jsonify({'ok': True, 'already': True})
    if b.status != 'completed':
        return jsonify({'ok': False, 'reason': 'You can confirm this once your device is ready for collection.'}), 400
    now = datetime.utcnow()
    # One UPDATE, so a double click (or two tabs) records it once.
    claimed = Booking.query.filter(Booking.id == b.id, Booking.status == 'completed',
                                   Booking.customer_received_at.is_(None))        .update({'customer_received_at': now, 'updated_at': now}, synchronize_session=False)
    if not claimed:
        db.session.rollback()
        return jsonify({'ok': True, 'already': True})
    name = b.user.full_name if b.user else 'Customer'
    db.session.add(JobLog(booking_id=b.id, at=now.strftime('%Y-%m-%d %H:%M:%S'), by_name=name,
                          action='received', text='Customer confirmed they received the device.'))
    db.session.commit()
    if b.technician_id:
        create_notification(b.technician_id, 'Customer received the device',
                            f'{name} confirmed they received the device for {b.booking_number}. '
                            'You can now mark it as released.', 'success', role='technician')
    log_activity(b.user_id, 'booking_received', f'Confirmed receiving the device for {b.booking_number}')
    return jsonify({'ok': True})
    
@app.route('/api/booking/<int:booking_id>/rate', methods=['POST'])
@login_required
def api_booking_rate(booking_id):
    from models.technician_models import ServiceRating
    b = Booking.query.get(booking_id)
    if not b or b.user_id != session['user_id']:
        return jsonify({'ok': False, 'reason': 'Not found.'}), 404
    if b.status not in FINISHED_STATUSES or not b.technician_id:
        return jsonify({'ok': False, 'reason': 'Only completed jobs can be rated.'}), 400
    if ServiceRating.query.filter_by(booking_id=b.id).first():
        return jsonify({'ok': False, 'reason': 'You already rated this repair.'}), 400
    d = request.get_json(silent=True) or {}
    try:
        stars = int(d.get('stars'))
    except (TypeError, ValueError):
        stars = 0
    exp = (d.get('experience') or '').strip()
    if not 1 <= stars <= 5:
        return jsonify({'ok': False, 'reason': 'Choose 1 to 5 stars.'}), 400
    if len(exp) < 15:
        return jsonify({'ok': False, 'reason': 'Please describe your experience (15+ characters).'}), 400
    db.session.add(ServiceRating(booking_id=b.id, technician_id=b.technician_id, customer_id=b.user_id,
                                 stars=stars, experience=exp[:2000],
                                 improvement=(d.get('improvement') or '').strip()[:2000]))
    try:
        db.session.commit()
    except IntegrityError:                       # rated a moment ago from another tab
        db.session.rollback()
        return jsonify({'ok': False, 'reason': 'You already rated this repair.'}), 400
    create_notification(b.technician_id, 'New Rating', f'{b.booking_number} was rated {stars}/5.', 'info',
                        role='technician')
    return jsonify({'ok': True})

@app.route('/api/booking/<int:booking_id>/approval/<int:approval_id>/respond', methods=['POST'])
@login_required
def api_booking_approval_respond(booking_id, approval_id):
    """Customer approves or declines extra work the technician asked about.
    Either answer takes the job off hold."""
    from decimal import Decimal
    from models.technician_models import ApprovalRequest, JobLog
    from blueprints.technician_api import resume_status, approval_dict
    b = db.session.get(Booking, booking_id)
    a = db.session.get(ApprovalRequest, approval_id)
    if not b or b.user_id != session['user_id'] or not a or a.booking_id != b.id:
        return jsonify({'ok': False, 'reason': 'Not found.'}), 404
    if a.status != 'pending':
        return jsonify({'ok': False, 'reason': 'This request was already answered.'}), 400
    if b.status != 'on_hold':
        return jsonify({'ok': False, 'reason': 'This job is no longer waiting for your answer.'}), 400
    data = request.get_json(silent=True) or {}
    decision = data.get('decision')
    if decision not in ('approve', 'decline'):
        return jsonify({'ok': False, 'reason': 'Choose approve or decline.'}), 400
    note = (data.get('note') or '').strip()[:1000]

    now_str = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    # Claim the request in one UPDATE so a double click (or two tabs) can't
    # answer it twice and bill the extra cost twice.
    claimed = ApprovalRequest.query.filter_by(id=a.id, status='pending').update(
        {'status': 'approved' if decision == 'approve' else 'declined',
         'responded_at': now_str, 'customer_response': note or None}, synchronize_session=False)
    if claimed != 1:
        db.session.rollback()
        return jsonify({'ok': False, 'reason': 'This request was already answered.'}), 400
    db.session.refresh(a)
    if b.status == 'on_hold':
        b.status = resume_status(b)
    b.updated_at = datetime.utcnow()

    extra = Decimal(str(a.additional_cost or 0)).quantize(Decimal('0.01'))
    if decision == 'approve' and extra > 0:
        txn = b.transaction
        if txn and txn.payment_status in ('pending', 'rejected'):
            txn.amount = booking_balance(b)            # still unpaid: bill it together
        else:
            # Already paid: bill the extra separately. The booking number is kept
            # in the (never-edited) transaction number so it stays traceable.
            extra_txn = Transaction(transaction_number=placeholder_number(), user_id=b.user_id,
                                    amount=extra, payment_method='unpaid', payment_status='pending')
            db.session.add(extra_txn)
            db.session.flush()
            extra_txn.transaction_number = f'{EXTRA_TXN_PREFIX}{b.booking_number}-{extra_txn.id}'

    verb = 'approved' if decision == 'approve' else 'declined'
    db.session.add(JobLog(booking_id=b.id, at=now_str, by_name=b.user.full_name, action='approval',
                          text=f'Customer {verb} the proposed work.' + (f' Note: {note}' if note else '')))
    db.session.commit()
    if a.technician_id:
        create_notification(a.technician_id, f'Customer {verb.title()} Request',
                            f'{b.booking_number}: the customer {verb} your request. The job has resumed.',
                            'success' if decision == 'approve' else 'warning', role='technician')
    if decision == 'approve' and extra > 0:
        create_notification(b.user_id, 'Extra Charge Added',
                            f'₱{extra:,.2f} for the approved work on {b.booking_number} was added to your '
                            f'bill. See Transactions for the new total.', 'info', role='customer')
    return jsonify({'ok': True, 'approval': approval_dict(a), 'status': b.status})

# ==================== PAYMENT PROOF AND THE SHOP'S PAYMENT QR ====================
# Customers pay by scanning the shop's own GCash / QR Ph code (uploaded by an admin
# in Settings) and send a screenshot of the payment. An admin (or, at release, the
# technician) checks the screenshot against the shop's account before confirming.
PROOF_TYPES = ('image/jpeg', 'image/png', 'image/webp', 'image/gif')
PROOF_MAX_BYTES = 5 * 1024 * 1024
PAYMENT_QR_SETTING = 'payment_qr_file'
PAYMENT_QR_NAME_RE = re.compile(r'^qr_[0-9a-f]{16}\.(jpg|png|webp)$')
app.config.setdefault('PAYMENT_QR_FOLDER', os.path.join(app.instance_path, 'uploads', 'payment_qr'))


def save_payment_proof(file_storage, label):
    """Store a payment screenshot the customer sent. Returns (stored name, None) or (None, reason)."""
    from services.upload_service import check_file, strip_jpeg_metadata
    if not file_storage or not file_storage.filename:
        return None, 'Attach a screenshot of your payment.'
    if (file_storage.mimetype or '') not in PROOF_TYPES:
        return None, 'The payment screenshot must be a JPG, PNG, WEBP or GIF image.'
    ok, checked = check_file(file_storage, max_bytes=PROOF_MAX_BYTES)
    if not ok:
        return None, ('The screenshot is larger than 5 MB.' if 'larger' in checked else checked)
    data, mime, ext, _ = checked
    if mime == 'image/jpeg':
        data = strip_jpeg_metadata(data)
    folder = app.config['RECEIPT_UPLOAD_FOLDER']
    os.makedirs(folder, exist_ok=True)
    name = secure_filename(f'receipt_{label}_{datetime.utcnow():%Y%m%d_%H%M%S}_{secrets.token_hex(4)}{ext}')
    with open(os.path.join(folder, name), 'wb') as fh:
        fh.write(data)
    file_store.saved(os.path.join(folder, name))
    return name, None


def payment_qr_file(values=None):
    """Stored name of the shop's payment QR image, or ''."""
    if values is None:
        row = SystemSetting.query.filter_by(setting_key=PAYMENT_QR_SETTING).first()
        name = (row.value or '').strip() if row else ''
    else:
        name = (values.get(PAYMENT_QR_SETTING) or '').strip()
    return name if PAYMENT_QR_NAME_RE.match(name) else ''


@app.route('/payment-qr')
@account_required
def payment_qr_image():
    """The shop's payment QR code, for signed-in customers paying a fee or a bill."""
    name = payment_qr_file()
    path = os.path.join(app.config['PAYMENT_QR_FOLDER'], name) if name else ''
    if not path or not file_store.exists(path):
        abort(404)
    resp = send_file(path, max_age=0)
    resp.headers['Cache-Control'] = 'private, no-cache'
    return resp


@app.route('/admin/settings/payment-qr', methods=['POST'])
@admin_required
def admin_payment_qr():
    """Upload (or remove) the QR code customers scan to pay the shop."""
    from services.upload_service import check_file, strip_jpeg_metadata
    row = SystemSetting.query.filter_by(setting_key=PAYMENT_QR_SETTING).first()
    old = payment_qr_file()
    back = url_for('admin_settings') + '#payments'
    if request.form.get('remove'):
        if row:
            row.value = ''
            db.session.commit()
        if old:
            file_store.removed(os.path.join(app.config['PAYMENT_QR_FOLDER'], old))
        log_activity(session.get('user_id'), 'settings_update', 'Removed the payment QR code')
        flash('Payment QR code removed. Customers see the account name and number only.', 'success')
        return redirect(back)
    upload = request.files.get('payment_qr')
    if not upload or not upload.filename or (upload.mimetype or '') not in ('image/jpeg', 'image/png', 'image/webp'):
        flash('Choose the QR code as a JPG, PNG or WEBP image.', 'danger')
        return redirect(back)
    ok, checked = check_file(upload, max_bytes=PROOF_MAX_BYTES)
    if not ok:
        flash(checked, 'danger')
        return redirect(back)
    data, mime, ext, _ = checked
    if mime == 'image/jpeg':
        data = strip_jpeg_metadata(data)
    folder = app.config['PAYMENT_QR_FOLDER']
    os.makedirs(folder, exist_ok=True)
    name = f'qr_{secrets.token_hex(8)}{ext}'
    with open(os.path.join(folder, name), 'wb') as fh:
        fh.write(data)
    file_store.saved(os.path.join(folder, name))
    if row:
        row.value = name
        row.updated_at = datetime.utcnow()
    else:
        db.session.add(SystemSetting(setting_key=PAYMENT_QR_SETTING, value=name,
                                     description="The shop's GCash / QR Ph code customers scan to pay"))
    db.session.commit()
    if old:
        file_store.removed(os.path.join(folder, old))
    log_activity(session.get('user_id'), 'settings_update', 'Uploaded a new payment QR code')
    flash('Payment QR code saved. Customers see it when they pay a booking fee or a bill.', 'success')
    return redirect(back)


def booking_fee_transaction(booking):
    """The booking-fee charge of a booking (the latest one), or None."""
    return Transaction.query.filter(
        Transaction.transaction_number.like(f'{FEE_TXN_PREFIX}{booking.booking_number}-%'))\
        .order_by(Transaction.id.desc()).first()


def booking_balance(booking):
    """What is left to pay for a repair: its charges (price, service fee, approved
    extra work) minus the booking fee paid when booking. Never below zero."""
    total = Decimal(str(booking.charges()['total']))
    return max(total - Decimal(booking.booking_fee or 0), Decimal('0')).quantize(Decimal('0.01'))


def bill_for(transaction):
    """The bill behind a repair's balance transaction, line by line, for the
    customer's Transactions page. None for any other kind of payment."""
    b = transaction.booking
    if not b:
        return None
    return dict(b.charges(), booking_fee=float(b.booking_fee or 0), balance=float(booking_balance(b)))


def booking_of(transaction):
    """The booking a payment belongs to: its balance, its extra work or its booking fee."""
    if transaction.booking:
        return transaction.booking
    number = extra_work_booking(transaction) or booking_fee_booking(transaction)
    return Booking.query.filter_by(booking_number=number).first() if number else None


def pay_after_repair_block(transaction):
    """Why this payment can't be sent yet, or None. A repair's bill (and any extra
    work on it) is paid once the repair is done: Ready for Collection."""
    if transaction.order or booking_fee_booking(transaction):
        return None
    booking = booking_of(transaction)
    if not booking or booking.status in ('completed', 'released'):
        return None
    if booking.status == 'cancelled':
        return 'This booking was cancelled.'
    return 'You can pay once the repair is done and your device is ready for collection.'


app.jinja_env.globals.update(bill_for=bill_for, pay_after_repair_block=pay_after_repair_block,
                             booking_of=booking_of, booking_fee_transaction=booking_fee_transaction)

# ==================== TRANSACTION ROUTES ====================
@app.route('/user/transactions')
@login_required
def user_transactions():
    uid = session.get('user_id')
    transactions = Transaction.query.filter_by(user_id=uid).filter(not_an_unpaid_fee_hold())\
        .order_by(Transaction.transaction_date.desc()).all()
    return render_template('user/transactions.html', transactions=transactions, notifications=_unread_notifs(uid))
 
@app.route('/user/payments/<int:transaction_id>', methods=['POST'])
@login_required
def user_payment(transaction_id):
    user_id = session.get('user_id')
    transaction = Transaction.query.get_or_404(transaction_id)
    if transaction.user_id != user_id:
        flash('Unauthorized access.', 'danger')
        return redirect(url_for('user_transactions'))
    if transaction.payment_status == 'confirmed':
        flash('This payment is already confirmed.', 'info')
        return redirect(url_for('user_transactions'))
    if transaction.payment_status == 'cancelled':
        flash('This payment belongs to a cancelled order.', 'info')
        return redirect(url_for('user_transactions'))

    if nothing_due(transaction):
        flash('Nothing to pay: your booking fee already covers this bill.', 'info')
        return redirect(url_for('user_transactions'))
    blocked = pay_after_repair_block(transaction)
    if blocked:
        flash(blocked, 'info')
        return redirect(url_for('user_transactions'))

    payment_method = request.form.get('payment_method') or ''
    payment_method = LEGACY_BOOKING_METHODS.get(payment_method, payment_method)
    reference = ' '.join((request.form.get('reference_number') or '').split())
    receipt_file = request.files.get('receipt_image')

    # Orders are paid by GCash (or cash on delivery, which needs no submission);
    # bookings by GCash or C.A.R. Anything else is refused.
    allowed = ('GCash',) if transaction.order else BOOKING_PAYMENT_METHODS
    if payment_method and payment_method not in allowed:
        flash('Please choose a valid payment method.', 'danger')
        return redirect(url_for('user_transactions'))
    if len(reference) > 50:
        flash('The reference number is too long (50 characters at most).', 'danger')
        return redirect(url_for('user_transactions'))
    # A GCash / online payment is only checked against a screenshot of it.
    if payment_method == 'GCash' and not (receipt_file and receipt_file.filename):
        flash('Attach a screenshot of your GCash payment so we can check it.', 'danger')
        return redirect(url_for('user_transactions'))
    if payment_method == 'C.A.R' and transaction.order:
        flash('Please choose a valid payment method.', 'danger')
        return redirect(url_for('user_transactions'))

    stored = None
    if receipt_file and receipt_file.filename:
        stored, problem = save_payment_proof(receipt_file, transaction.transaction_number)
        if problem:
            flash(problem, 'danger')
            return redirect(url_for('user_transactions'))

    if payment_method:
        if transaction.order:                    # keep the order and its payment in step
            transaction.payment_method = 'gcash'
            transaction.order.payment_method = 'gcash'
        else:
            transaction.payment_method = payment_method
    if reference:
        if payment_method == 'GCash':
            transaction.gcash_reference = reference
        transaction.reference_number = reference
    if stored:
        transaction.receipt_image = stored
    if payment_method == 'C.A.R':
        # Cash after repair: nothing to check now, the technician collects it at release.
        transaction.payment_status = 'pending'
        transaction.rejection_reason = None
        transaction.updated_at = datetime.utcnow()
        db.session.commit()
        flash('Noted: you will pay in cash at the shop when you collect your device.', 'success')
        return redirect(url_for('user_transactions'))

    transaction.payment_status = 'pending'
    transaction.rejection_reason = None
    transaction.updated_at = datetime.utcnow()
    if transaction.order:
        transaction.order.payment_status = 'pending'
    db.session.commit()
    create_notification(user_id, 'Payment Submitted',
                        f'Your payment for transaction #{transaction.transaction_number} has been submitted for verification.',
                        'info', role='customer')
    notify_admins('Payment Awaiting Confirmation',
                  f'{transaction.transaction_number} (₱{float(transaction.amount):,.2f}) was submitted for '
                  f'verification.', 'info')
    flash('Payment submitted. Please wait for admin confirmation.', 'success')
    return redirect(url_for('user_transactions'))

def needs_receipt(transaction):
    """A repair payment (bill, extra work or booking fee) paid through PayMongo that has
    no receipt screenshot yet. Shop orders don't ask for one."""
    return bool(transaction.payment_method == 'paymongo' and transaction.payment_status == 'confirmed'
                and not transaction.order and not transaction.receipt_image)

app.jinja_env.globals['needs_receipt'] = needs_receipt

@app.route('/user/payments/<int:transaction_id>/receipt', methods=['POST'])
@login_required
def user_payment_receipt(transaction_id):
    """After paying a repair bill by QR through PayMongo: the screenshot of the receipt
    from the customer's GCash, Maya or bank app, kept as their proof with the payment."""
    transaction = Transaction.query.get_or_404(transaction_id)
    if transaction.user_id != session.get('user_id'):
        abort(404)
    if transaction.payment_method != 'paymongo' or transaction.payment_status != 'confirmed' or transaction.order:
        flash('Pay by QR first; the receipt screenshot is added after the payment goes through.', 'info')
        return redirect(url_for('user_transactions'))
    reference = ' '.join((request.form.get('reference_number') or '').split())
    if len(reference) > 50:
        flash('The reference number is too long (50 characters at most).', 'danger')
        return redirect(url_for('user_transactions'))
    stored, problem = save_payment_proof(request.files.get('receipt_image'), transaction.transaction_number)
    if problem:
        flash(problem, 'danger')
        return redirect(url_for('user_transactions'))
    old = transaction.receipt_image
    transaction.receipt_image = stored
    if reference:
        transaction.reference_number = reference
    db.session.commit()
    if old and old != stored:
        file_store.removed(os.path.join(app.config['RECEIPT_UPLOAD_FOLDER'], old))
    flash('Payment received and your receipt screenshot is saved with it. Thank you!', 'success')
    return redirect(url_for('user_transactions'))

LEGACY_RECEIPT_FOLDER = os.path.join('static', 'uploads', 'receipts')
# ==================== PAYMONGO (ONLINE PAYMENT) ====================
# Card, GCash, Maya, GrabPay or QR Ph through PayMongo's hosted checkout page.
# A payment is confirmed only after asking PayMongo itself - from the page the
# customer returns to, or from PayMongo's signed webhook - and only when the
# amount paid is exactly the amount owed.

PAYMONGO_PAYABLE = ('pending', 'rejected')        # payment states that may start a checkout

def _paymongo_absolute(endpoint, **values):
    base = (os.environ.get('APP_BASE_URL') or '').rstrip('/')
    return base + url_for(endpoint, **values) if base else url_for(endpoint, _external=True, **values)

def _paymongo_back_page(transaction, **extra):
    if transaction.order:
        return url_for('user_orders', **extra)
    if is_fee_hold(transaction):
        # a booking fee paid before the booking: back to the form (kept in the tab) to finish it
        return url_for('book_appointment')
    return url_for('user_transactions')

def nothing_due(transaction):
    """An unpaid repair bill of ₱0: the booking fee already covers the whole repair
    (for example a ₱150 fee on a ₱150 job). There is nothing to pay, by QR or
    otherwise; PayMongo can't even make a ₱0 code. The technician's release settles it."""
    return bool(transaction.payment_status in ('pending', 'rejected') and not transaction.order
                and Decimal(str(transaction.amount or 0)) <= 0)

app.jinja_env.globals['nothing_due'] = nothing_due

def can_pay_online(transaction):
    """True when this payment may be paid now through PayMongo."""
    if not paymongo_service.is_enabled(app) or transaction.payment_status not in PAYMONGO_PAYABLE:
        return False
    if nothing_due(transaction):
        return False
    if (transaction.order and transaction.order.status in ('cancelled', 'completed')) or \
            (transaction.booking and transaction.booking.status == 'cancelled'):
        return False
    if pay_after_repair_block(transaction):          # a repair bill waits until the repair is done
        return False
    # A GCash screenshot already waiting for review: paying again would charge twice.
    return not (transaction.payment_status == 'pending' and transaction.receipt_image)

app.jinja_env.globals['can_pay_online'] = can_pay_online

def start_paymongo_checkout(transaction):
    """Open (or reuse) a PayMongo checkout for this payment and return the URL to
    send the customer to. Raises PaymongoError if PayMongo can't be reached. Commits."""
    if transaction.paymongo_checkout_id:
        try:
            attrs = paymongo_service.retrieve_checkout_session(app, transaction.paymongo_checkout_id)
            if attrs.get('status') == 'active' and attrs.get('checkout_url') \
                    and not paymongo_service.paid_payment(attrs):
                return attrs['checkout_url']
        except paymongo_service.PaymongoError:
            pass                                    # stale session: open a new one
    what = payment_label(transaction)
    session_id, url = paymongo_service.create_checkout_session(
        app, amount=transaction.amount, description=f'{what} ({transaction.transaction_number})',
        reference_number=transaction.transaction_number,
        success_url=_paymongo_absolute('paymongo_return', transaction_id=transaction.id),
        cancel_url=_paymongo_absolute('paymongo_cancelled', transaction_id=transaction.id),
        metadata={'transaction_number': transaction.transaction_number,
                  'customer_id': transaction.customer_id},
        # a shop order lists its products on PayMongo's page
        items=[(i.product.name if i.product else 'Item', i.price, i.quantity)
               for i in transaction.order.items] if transaction.order else None)
    transaction.paymongo_checkout_id = session_id
    transaction.payment_method = 'paymongo'
    transaction.payment_status = 'pending'
    transaction.rejection_reason = None
    transaction.updated_at = datetime.utcnow()
    if transaction.order:
        transaction.order.payment_method = 'paymongo'
        transaction.order.payment_status = 'pending'
    db.session.commit()
    return url

def confirm_paymongo_payment(transaction, payment_id, amount_centavos, source):
    """Record a PayMongo payment once. Returns 'confirmed', 'already',
    'amount_mismatch' or 'refunding' (paid for something already cancelled). Commits."""
    if amount_centavos != paymongo_service.to_centavos(transaction.amount):
        app.logger.error('PayMongo amount mismatch on %s: paid %s centavos, owed %s',
                         transaction.transaction_number, amount_centavos, transaction.amount)
        notify_admins('PayMongo amount mismatch',
                      f'{transaction.transaction_number}: PayMongo reports ₱{amount_centavos / 100:,.2f} paid '
                      f'but ₱{float(transaction.amount):,.2f} is owed. Check the PayMongo dashboard.', 'warning')
        return 'amount_mismatch'
    now = datetime.utcnow()
    values = {'payment_status': 'confirmed', 'paymongo_payment_id': payment_id, 'paymongo_paid_at': now,
              'payment_method': 'paymongo', 'reviewed_at': now, 'reviewed_by': f'PayMongo ({source})',
              'updated_at': now, 'rejection_reason': None}
    claimed = Transaction.query.filter(Transaction.id == transaction.id,
                                       Transaction.payment_status.in_(PAYMONGO_PAYABLE)).update(
        values, synchronize_session=False)
    if claimed != 1:
        db.session.rollback()
        db.session.refresh(transaction)
        if transaction.payment_status != 'cancelled' or transaction.paymongo_payment_id:
            return 'already'
        # Paid after the order / booking was cancelled: keep the record and send it straight back.
        claimed = Transaction.query.filter_by(id=transaction.id, payment_status='cancelled',
                                              paymongo_payment_id=None).update(values, synchronize_session=False)
        if claimed != 1:
            db.session.rollback()
            return 'already'
        db.session.refresh(transaction)
        refund, _ = open_refund(transaction, f'{transaction.transaction_number} was paid online after it was '
                                f'cancelled.', created_by='PayMongo', booking=transaction.booking,
                                order=transaction.order)
        db.session.commit()
        paymongo_auto_refund(refund)
        return 'refunding'
    db.session.refresh(transaction)
    if transaction.order:
        transaction.order.payment_status = 'confirmed'
        transaction.order.payment_method = 'paymongo'
    db.session.commit()
    log_activity(transaction.customer_id, 'paymongo_paid', f'{transaction.transaction_number} via {source}',
                 role='customer')
    create_notification(transaction.customer_id, 'Payment Confirmed',
                        f'We received your online payment of ₱{float(transaction.amount):,.2f} for '
                        f'{transaction.transaction_number}. Thank you!', 'success', role='customer')
    notify_admins('Online Payment Received',
                  f'{transaction.transaction_number} (₱{float(transaction.amount):,.2f}) was paid through PayMongo.',
                  'success')
    return 'confirmed'

def sync_paymongo_payment(transaction):
    """Ask PayMongo whether an open online payment (QR Ph or hosted checkout) was
    paid and record it. Returns the confirm result, 'unpaid', or 'unknown' if
    PayMongo can't be reached."""
    if transaction.payment_method != 'paymongo' or transaction.paymongo_payment_id \
            or not paymongo_service.is_enabled(app):
        return 'unpaid'
    try:
        if transaction.paymongo_intent_id:
            paid = paymongo_service.intent_paid_payment(
                paymongo_service.retrieve_payment_intent(app, transaction.paymongo_intent_id))
            if paid:
                return confirm_paymongo_payment(transaction, paid[0], paid[1], 'QR status check')
        if transaction.paymongo_checkout_id:
            paid = paymongo_service.paid_payment(
                paymongo_service.retrieve_checkout_session(app, transaction.paymongo_checkout_id))
            if paid:
                return confirm_paymongo_payment(transaction, paid[0], paid[1], 'status check')
    except paymongo_service.PaymongoError:
        app.logger.warning('Could not check PayMongo payment for %s', transaction.transaction_number)
        return 'unknown'
    return 'unpaid'

def start_qr_payment(transaction):
    """The QR Ph code to pay this transaction: the open one if it is still valid,
    otherwise a new one. Raises PaymongoError if PayMongo can't be reached. Commits."""
    if transaction.paymongo_intent_id:
        try:
            attrs = paymongo_service.retrieve_payment_intent(app, transaction.paymongo_intent_id)
            details = paymongo_service.qr_details(attrs)
            if attrs.get('status') == 'awaiting_next_action' and details['image'] and not _qr_expired(details):
                return details
        except paymongo_service.PaymongoError:
            pass                                       # stale: make a new code
    what = payment_label(transaction)
    customer = transaction.customer
    intent_id, details = paymongo_service.create_qr_payment(
        app, amount=transaction.amount, description=f'{what} ({transaction.transaction_number})',
        billing={'name': customer.full_name if customer else '', 'email': customer.email if customer else '',
                 'phone': customer.phone if customer else ''},
        metadata={'transaction_number': transaction.transaction_number, 'customer_id': transaction.customer_id})
    transaction.paymongo_intent_id = intent_id
    transaction.payment_method = 'paymongo'
    transaction.payment_status = 'pending'
    transaction.rejection_reason = None
    transaction.updated_at = datetime.utcnow()
    if transaction.order:
        transaction.order.payment_method = 'paymongo'
        transaction.order.payment_status = 'pending'
    db.session.commit()
    return details

def _qr_expired(details):
    """True once the QR's expiry (unix seconds or an ISO time) has passed."""
    exp = details.get('expires_at')
    try:
        stamp = float(exp) if not isinstance(exp, str) or exp.replace('.', '', 1).isdigit() \
            else datetime.fromisoformat(exp.replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError):
        return False
    return stamp <= time.time() + 30

def _owned_transaction(transaction_id):
    t = Transaction.query.get_or_404(transaction_id)
    if t.user_id != session.get('user_id'):
        abort(404)
    return t

@app.route('/api/payments/<int:transaction_id>/qr', methods=['POST'])
@login_required
def api_payment_qr(transaction_id):
    """The QR Ph code (a PNG data URL) with the exact amount for this payment."""
    transaction = _owned_transaction(transaction_id)
    if transaction.payment_status == 'confirmed':
        return jsonify({'status': 'paid'})
    if nothing_due(transaction):
        return jsonify({'status': 'unavailable',
                        'message': 'Nothing to pay: your booking fee already covers this bill.'}), 400
    if not can_pay_online(transaction):
        return jsonify({'status': 'unavailable', 'message': 'This payment can no longer be paid online.'}), 400
    try:
        details = start_qr_payment(transaction)
    except paymongo_service.PaymongoError as exc:
        app.logger.warning('PayMongo QR failed for %s: %s %s', transaction.transaction_number, exc.status, exc.body)
        return jsonify({'status': 'error', 'message': 'The QR code could not be created. Please try again.'}), 502
    except Exception:                      # never leave the dialog without an answer
        db.session.rollback()
        app.logger.exception('QR payment could not start for %s', transaction.transaction_number)
        return jsonify({'status': 'error', 'message': 'The QR code could not be created. Please try again.'}), 500
    return jsonify({'status': 'pending', 'qr': details['image'], 'expires_at': details['expires_at'],
                    'amount': f'{float(transaction.amount):,.2f}', 'reference': transaction.transaction_number,
                    'test_url': details['test_url'] if paymongo_service.is_test_mode(app) else '',
                    'card_url': url_for('user_payment_paymongo', transaction_id=transaction.id)})

@app.route('/api/payments/<int:transaction_id>/status')
@limiter.exempt
@login_required
def api_payment_status(transaction_id):
    """Polled by the QR dialog until the payment arrives."""
    transaction = _owned_transaction(transaction_id)
    if transaction.payment_status != 'confirmed':
        sync_paymongo_payment(transaction)
        db.session.refresh(transaction)
    return jsonify({'status': {'confirmed': 'paid', 'refunded': 'refunded', 'cancelled': 'cancelled'}.get(
        transaction.payment_status, 'pending')})

def close_paymongo_checkout(transaction):
    """Expire an unpaid checkout so the link can't be paid after a cancellation."""
    if transaction.paymongo_checkout_id and not transaction.paymongo_payment_id \
            and paymongo_service.is_enabled(app):
        try:
            paymongo_service.expire_checkout_session(app, transaction.paymongo_checkout_id)
        except paymongo_service.PaymongoError:
            app.logger.info('PayMongo session for %s was already closed', transaction.transaction_number)

def paymongo_auto_refund(refund):
    """Send a refund for an online payment straight back to the customer's card
    or e-wallet through PayMongo. If PayMongo refuses, the refund stays pending
    for an admin. Returns True when sent. Commits."""
    txn = refund.transaction if refund else None
    if not txn or refund.status != 'pending' or txn.payment_method != 'paymongo' \
            or not txn.paymongo_payment_id or not paymongo_service.is_enabled(app):
        return False
    try:
        refund_id, state = paymongo_service.create_refund(
            app, payment_id=txn.paymongo_payment_id, amount=refund.amount, notes=refund.reason)
    except paymongo_service.PaymongoError as exc:
        app.logger.warning('PayMongo refund failed for %s: %s %s', txn.transaction_number, exc.status, exc.body)
        refund.note = 'Automatic PayMongo refund failed; send it from the PayMongo dashboard, then mark it here.'
        db.session.commit()
        notify_admins('Refund needs attention', f'PayMongo could not refund {txn.transaction_number} '
                      f'automatically. See Refunds.', 'warning')
        return False
    now = datetime.utcnow()
    claimed = Refund.query.filter_by(id=refund.id, status='pending').update(dict(
        status='refunded', method='PayMongo', reference=refund_id[:80], processed_at=now,
        processed_by='PayMongo (automatic)', note=f'Refunded automatically through PayMongo ({state}).'),
        synchronize_session=False)
    if claimed != 1:
        db.session.rollback()
        return False
    txn.payment_status = 'refunded'
    txn.updated_at = now
    if txn.order:
        txn.order.payment_status = 'refunded'
    db.session.commit()
    create_notification(txn.customer_id, 'Refund Sent',
                        f'₱{float(refund.amount):,.2f} for {txn.transaction_number} was refunded to the card or '
                        f'e-wallet you paid with (PayMongo ref {refund_id}). Banks and e-wallets can take a few '
                        f'days to show it.', 'success', role='customer')
    return True

@app.route('/user/payments/<int:transaction_id>/paymongo', methods=['POST'])
@login_required
def user_payment_paymongo(transaction_id):
    """Send the customer to PayMongo to pay one transaction online."""
    transaction = Transaction.query.get_or_404(transaction_id)
    if transaction.user_id != session.get('user_id'):
        abort(404)
    back = _paymongo_back_page(transaction)
    if not paymongo_service.is_enabled(app):
        flash('Online payment is not available right now.', 'warning')
        return redirect(back)
    if not can_pay_online(transaction):
        flash('This payment can no longer be paid online.', 'info')
        return redirect(back)
    try:
        return redirect(start_paymongo_checkout(transaction))
    except paymongo_service.PaymongoError as exc:
        app.logger.warning('PayMongo checkout failed for %s: %s %s', transaction.transaction_number,
                           exc.status, exc.body)
        flash('We could not open the online payment page. Please try again in a moment.', 'danger')
        return redirect(back)

@app.route('/paymongo/return/<int:transaction_id>')
@login_required
def paymongo_return(transaction_id):
    """Where PayMongo sends the customer after paying. Never trusts the visit
    itself: it asks PayMongo whether the session really has a paid payment."""
    transaction = Transaction.query.get_or_404(transaction_id)
    if transaction.user_id != session.get('user_id'):
        abort(404)
    placed = {'placed': transaction.order.order_number} if transaction.order else {}
    if transaction.payment_status == 'confirmed':
        flash('Your online payment is confirmed. Thank you!', 'success')
        return redirect(_paymongo_back_page(transaction, **placed))
    result = sync_paymongo_payment(transaction)
    if result in ('confirmed', 'already'):
        flash(f'Payment received: ₱{float(transaction.amount):,.2f} for {transaction.transaction_number}. Thank you!',
              'success')
    elif result == 'unknown':
        flash('We could not reach PayMongo to check your payment. It will update here automatically.', 'warning')
    elif result == 'amount_mismatch':
        flash('Your payment amount did not match the amount due. Our team has been alerted and will contact you.',
              'danger')
    elif result == 'refunding':
        flash('This order was already cancelled, so your payment is being refunded in full.', 'info')
    else:
        flash('Your payment has not gone through yet. If you completed it, it will show here in a moment.', 'info')
    return redirect(_paymongo_back_page(transaction, **placed))

@app.route('/paymongo/cancelled/<int:transaction_id>')
@login_required
def paymongo_cancelled(transaction_id):
    transaction = Transaction.query.get_or_404(transaction_id)
    if transaction.user_id != session.get('user_id'):
        abort(404)
    if is_fee_hold(transaction):
        flash('The booking fee payment was not completed. Your form is kept: press Book Now to try again.', 'info')
    else:
        flash('Online payment was not completed. You can pay any time with "Pay online".', 'info')
    placed = {'placed': transaction.order.order_number} if transaction.order else {}
    return redirect(_paymongo_back_page(transaction, **placed))

@app.route('/paymongo/webhook', methods=['POST'])
@csrf.exempt
@limiter.exempt
def paymongo_webhook():
    """PayMongo's server calls this when a checkout is paid. The body is
    verified by its signature; events we don't act on are acknowledged."""
    raw = request.get_data(cache=False)
    try:
        event = paymongo_service.parse_webhook(app, raw, request.headers.get('Paymongo-Signature', ''))
    except paymongo_service.PaymongoError as exc:
        app.logger.warning('PayMongo webhook rejected: %s', exc)
        return jsonify({'ok': False}), 400
    info = paymongo_service.event_summary(event)
    if info['event_type'] not in (paymongo_service.PAID_EVENT, paymongo_service.QR_PAID_EVENT) \
            or not info['payment_id']:
        return jsonify({'ok': True, 'ignored': True})
    if info['livemode'] == paymongo_service.is_test_mode(app):
        return jsonify({'ok': True, 'ignored': 'other mode'})   # live event on a test setup, or the reverse
    transaction = None
    if info['payment_intent_id']:
        transaction = Transaction.query.filter_by(paymongo_intent_id=info['payment_intent_id']).first()
    if transaction is None and info['reference_number']:
        transaction = Transaction.query.filter_by(transaction_number=info['reference_number']).first()
    if not transaction:
        app.logger.warning('PayMongo webhook for unknown transaction %s', info['reference_number'])
        return jsonify({'ok': True, 'unknown_reference': True})
    result = confirm_paymongo_payment(transaction, info['payment_id'], info['amount_centavos'], 'webhook')
    return jsonify({'ok': True, 'result': result})

def receipt_url(transaction):
    """Authenticated URL for a transaction's receipt, or '' if it has none."""
    if not transaction.receipt_image or not transaction.receipt_image.strip():
        return ''
    return url_for('receipt_file', transaction_id=transaction.id,
                   name=os.path.basename(transaction.receipt_image))

app.jinja_env.globals['receipt_url'] = receipt_url
app.jinja_env.globals['extra_work_booking'] = extra_work_booking
app.jinja_env.globals['booking_fee_booking'] = booking_fee_booking

@app.route('/receipts/<int:transaction_id>/<name>')
@account_required
def receipt_file(transaction_id, name):
    """Serves a receipt only to the customer who uploaded it, an admin, or the
    technician releasing that repair (they check the GCash payment by hand)."""
    transaction = Transaction.query.get_or_404(transaction_id)
    viewer = current_account()
    is_owner = viewer.role == 'customer' and transaction.customer_id == viewer.id
    booking = booking_of(transaction) if viewer.role == 'technician' else None
    is_their_job = bool(booking and booking.technician_id == viewer.id)
    if not is_owner and not is_their_job and viewer.role != 'admin':
        abort(404)
    stored = os.path.basename(transaction.receipt_image or '')
    if not stored or stored != name:
        abort(404)
    # Receipts uploaded before this route existed may still sit in the old folder.
    for folder in (app.config['RECEIPT_UPLOAD_FOLDER'], LEGACY_RECEIPT_FOLDER):
        path = os.path.abspath(os.path.join(folder, stored))
        if file_store.exists(path):
            return send_file(path)
    abort(404)

# ==================== SUPPORT ROUTE ====================
SUPPORT_TOPICS = {'booking': 'Repair booking', 'payment': 'Payment or refund', 'order': 'Shop order',
                  'account': 'My account', 'technical': 'Technical question', 'general': 'Something else'}
SUPPORT_MESSAGE_MAX = 2000
SUPPORT_QUICK_REPLIES = [
    'Thanks for reaching out! Let me check that for you.',
    'Could you send your booking or order number so I can look it up?',
    'Your device is ready for pickup at the shop. See you soon!',
    'The refund has been sent. It can take 3 to 5 banking days to show in your account.',
    'Is there anything else I can help you with?',
]

def support_post(ticket, role, sender_id, body, status=None):
    """Add a message to a support conversation and keep its state in step. Commits."""
    now = datetime.utcnow()
    db.session.add(SupportMessage(ticket_id=ticket.id, sender_role=role, sender_id=sender_id, body=body, created_at=now))
    ticket.last_message_at = now
    if role == 'customer':
        ticket.last_customer_message_at = now
        ticket.customer_seen_at = now
        ticket.status = 'open'                      # the customer is waiting for us again
    elif role == 'admin':
        ticket.last_admin_message_at = now
        ticket.admin_seen_at = now
        ticket.status = status or 'waiting'
        if not ticket.assigned_admin_id:
            ticket.assigned_admin_id = sender_id
    ticket.updated_at = now
    db.session.commit()

def _support_time(dt):
    return delivery_eta.to_ph(dt).strftime('%b %d, %I:%M %p').replace(' 0', ' ') if dt else ''

def _support_message_json(m, admins):
    who = 'You'
    if m.sender_role == 'admin':
        a = admins.get(m.sender_id)
        who = (a.shown_name if a else 'DEVTech Support')
    elif m.sender_role == 'system':
        who = ''
    return {'id': m.id, 'role': m.sender_role, 'who': who, 'body': m.body, 'at': _support_time(m.created_at),
            'iso': m.created_at.isoformat() if m.created_at else ''}

def _support_admin_names(messages):
    ids = {m.sender_id for m in messages if m.sender_role == 'admin' and m.sender_id}
    return {a.id: a for a in Admin.query.filter(Admin.id.in_(ids)).all()} if ids else {}

def _support_ticket_json(t, viewer='customer'):
    last = t.messages[-1] if t.messages else None
    return {'id': t.id, 'subject': t.subject, 'topic': SUPPORT_TOPICS.get(t.category, (t.category or 'General').title()),
            'status': t.status if t.status in ('open', 'waiting', 'resolved') else 'open',
            'last_at': _support_time(t.last_message_at or t.created_at),
            'snippet': (last.body[:90] if last else t.message[:90]),
            'unread': t.unread_for_customer if viewer == 'customer' else t.unread_for_admin,
            'assigned': t.assigned_admin.shown_name if t.assigned_admin else ''}

@app.route('/support', methods=['GET', 'POST'])
@login_required
def support():
    user_id = session.get('user_id')
    if request.method == 'POST':                 # plain form (no JavaScript): starts a conversation
        subject, message = request.form.get('subject'), request.form.get('message')
        if not subject or not message:
            flash('Please fill in all required fields.', 'danger')
            return redirect(url_for('support'))
        _start_support_conversation(user_id, request.form.get('category') or 'general', message, subject=subject)
        flash('Your message was sent to our support team.', 'success')
        return redirect(url_for('support'))
    tickets = SupportTicket.query.filter_by(customer_id=user_id)\
        .order_by(db.func.coalesce(SupportTicket.last_message_at, SupportTicket.created_at).desc()).all()
    from services.support_bot import SUGGESTIONS
    me = db.session.get(Customer, user_id)
    return render_template('user/support.html', tickets=tickets, topics=SUPPORT_TOPICS,
                           conversations=[_support_ticket_json(t) for t in tickets],
                           bot_suggestions=SUGGESTIONS + ['Do you offer home service?', 'Can I cancel a booking or order?'],
                           current_user_name=(me.full_name.split()[0] if me and me.full_name else ''),
                           notifications=_unread_notifs(user_id))

def _start_support_conversation(customer_id, category, body, subject=None):
    category = category if category in SUPPORT_TOPICS else 'general'
    body = body.strip()[:SUPPORT_MESSAGE_MAX]
    subject = (subject or '').strip()[:200] or (SUPPORT_TOPICS[category] + ': ' + ' '.join(body.split())[:60])
    t = SupportTicket(customer_id=customer_id, subject=subject, message=body, category=category, status='open')
    db.session.add(t)
    db.session.flush()
    support_post(t, 'customer', customer_id, body)
    customer = db.session.get(Customer, customer_id)
    notify_admins('New support chat', f'{customer.full_name if customer else "A customer"} asked about '
                  f'{SUPPORT_TOPICS[category].lower()}: {" ".join(body.split())[:80]}', 'info')
    return t

def _own_ticket(ticket_id):
    t = SupportTicket.query.get_or_404(ticket_id)
    if t.customer_id != session.get('user_id'):
        abort(404)
    return t

@app.route('/api/support/bot', methods=['POST'])
@login_required
@limiter.limit('40 per minute')
def api_support_bot():
    """The support assistant's answer to a common question (services/support_bot.py)."""
    from services import support_bot
    if session.get('role') != 'customer':
        return jsonify({'success': False, 'message': 'Not available.'}), 403
    data = request.get_json(silent=True) or {}
    question = str(data.get('message') or '')[:500]
    details = _inject_site_details()['site']()
    fees = db.session.query(func.min(Service.service_fee), func.max(Service.service_fee))        .filter(Service.is_active.is_(True), Service.service_fee > 0).one()
    result = support_bot.answer(question, support_bot.shop_details(details, details.get('booking_fee'), fees))
    result['links'] = [{'label': label, 'url': url_for(endpoint)} for label, endpoint in result['links']]
    return jsonify({'success': True, **result})

@app.route('/api/support/conversations', methods=['POST'])
@login_required
@limiter.limit('20 per hour')
def api_support_start():
    data = request.get_json(silent=True) or {}
    body = str(data.get('body') or '').strip()
    if len(body) < 5:
        return jsonify({'success': False, 'message': 'Tell us a little more so we can help (at least a few words).'}), 400
    t = _start_support_conversation(session.get('user_id'), str(data.get('topic') or 'general'), body)
    return jsonify({'success': True, 'id': t.id})

@app.route('/api/support/conversations/<int:ticket_id>')
@limiter.exempt
@login_required
def api_support_thread(ticket_id):
    """The conversation (new messages after ?after=<id>). Marks it seen."""
    t = _own_ticket(ticket_id)
    if support_messages_from_ticket(t):        # an old-style ticket, opened for the first time
        db.session.commit()
    after = request.args.get('after', type=int) or 0
    msgs = [m for m in t.messages if m.id > after]
    if t.unread_for_customer:
        t.customer_seen_at = datetime.utcnow()
        db.session.commit()
    return jsonify({'conversation': _support_ticket_json(t),
                    'messages': [_support_message_json(m, _support_admin_names(msgs)) for m in msgs]})

@app.route('/api/support/conversations/<int:ticket_id>/messages', methods=['POST'])
@login_required
@limiter.limit('60 per hour')
def api_support_reply(ticket_id):
    t = _own_ticket(ticket_id)
    body = str((request.get_json(silent=True) or {}).get('body') or '').strip()[:SUPPORT_MESSAGE_MAX]
    if not body:
        return jsonify({'success': False, 'message': 'Write a message first.'}), 400
    was = t.status
    support_post(t, 'customer', t.customer_id, body)
    if was != 'open':                                # don't notify on every line of a running chat
        notify_admins('Support reply', f'{t.customer.full_name if t.customer else "A customer"} replied in '
                      f'"{t.subject}"' + (' (reopened)' if was == 'resolved' else '') + '.', 'info')
    return jsonify({'success': True})

@app.errorhandler(413)
def upload_too_large(_error):
    """A file bigger than the upload limit: say so instead of showing an error page."""
    message = 'That file is too large to upload. Photos can be up to 3 MB; please choose a smaller one.'
    if request.path.startswith('/api/') or request.accept_mimetypes.best == 'application/json':
        return jsonify({'success': False, 'message': message}), 413
    flash(message, 'danger')
    target = request.referrer if request.referrer and request.referrer.startswith(request.host_url) else url_for('home')
    return redirect(target)

# ==================== PROFILE LOOK (all three account types) ====================
AVATAR_NAME_RE = re.compile(r'^[0-9a-f]{24}\.(jpg|png|webp|gif)$')
PROFILE_ENDPOINT = {'customer': 'user_profile', 'technician': 'technician.profile', 'admin': 'admin_profile'}

def password_problem(password, confirm):
    """Reason the new password is not acceptable, or None."""
    if len(password) < 8 or not re.search(r'[A-Za-z]', password) or not re.search(r'\d', password):
        return 'Use at least 8 characters, including a letter and a number.'
    if password != confirm:
        return 'The two new passwords do not match.'
    return None

def _avatar_path(filename):
    return os.path.join(app.config['AVATAR_UPLOAD_FOLDER'], filename)

def _remove_avatar_file(account):
    if account.avatar_file and AVATAR_NAME_RE.match(account.avatar_file):
        file_store.removed(_avatar_path(account.avatar_file))
    account.avatar_file = None

def _save_avatar(account, file_storage):
    """Validate and store a profile photo. Returns an error message or None."""
    from services.upload_service import check_file
    if (file_storage.mimetype or '') not in profile_presets.AVATAR_MIME:
        return 'Profile photos must be JPG, PNG, WEBP or GIF images.'
    ok, result = check_file(file_storage, profile_presets.AVATAR_MAX_BYTES)
    if not ok:
        return result
    data, _mime, ext, _name = result
    filename = secrets.token_hex(12) + ext
    os.makedirs(app.config['AVATAR_UPLOAD_FOLDER'], exist_ok=True)
    with open(_avatar_path(filename), 'wb') as fh:
        fh.write(data)
    file_store.saved(_avatar_path(filename))
    _remove_avatar_file(account)
    account.avatar_file = filename
    return None

@app.route('/credentials/<int:cred_id>')
@account_required
def credential_file(cred_id):
    """A technician's certificate/achievement: admins, the technician, and
    customers with a job assigned to that technician."""
    from services.technician_service import can_view_credential, credential_path
    cred = TechnicianCredential.query.get_or_404(cred_id)
    path = credential_path(cred)
    if not path or not can_view_credential(current_account(), cred):
        abort(404)
    resp = send_file(path, mimetype=cred.mime, max_age=0,
                     download_name='certificate' + os.path.splitext(path)[1])
    resp.headers['Cache-Control'] = 'private, max-age=300'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp

@app.route('/avatars/<filename>')
@account_required
def account_avatar(filename):
    """Profile photos: visible to any signed-in account (they show up in messages
    and on job pages), never to anonymous visitors."""
    if not AVATAR_NAME_RE.match(filename) or not file_store.exists(_avatar_path(filename)):
        abort(404)
    resp = send_file(_avatar_path(filename), max_age=3600)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp

@app.route('/account/appearance', methods=['POST'])
@account_required
@limiter.limit('30 per hour')
def account_appearance():
    """Save the profile look: display name, headline, avatar (photo / icon /
    initials), avatar colour and frame, and banner."""
    account = current_account()
    back = redirect(url_for(PROFILE_ENDPOINT[account.role]))      # the message shows at the top
    form = request.form

    display_name = (form.get('display_name') or '').strip()
    headline = (form.get('headline') or '').strip()
    if len(display_name) > profile_presets.DISPLAY_NAME_MAX:
        flash(f'Display name can be at most {profile_presets.DISPLAY_NAME_MAX} characters.', 'danger')
        return back
    if len(headline) > profile_presets.HEADLINE_MAX:
        flash(f'Headline can be at most {profile_presets.HEADLINE_MAX} characters.', 'danger')
        return back

    mode = form.get('avatar_mode', 'initials')
    photo = request.files.get('avatar_photo')
    if mode == 'photo' and photo and photo.filename:
        error = _save_avatar(account, photo)
        if error:
            flash(error, 'danger')
            return back
    elif mode == 'photo' and not account.avatar_file:
        flash('Choose a photo to upload, or pick an icon or your initials instead.', 'danger')
        return back
    elif mode in ('icon', 'initials'):
        _remove_avatar_file(account)

    account.display_name = display_name or None
    account.headline = headline or None
    account.avatar_icon = (profile_presets.pick(form.get('avatar_icon'), profile_presets.AVATAR_ICONS, None)
                           if mode == 'icon' else None)
    account.avatar_color = profile_presets.pick(form.get('avatar_color'), profile_presets.AVATAR_COLORS,
                                                account.avatar_color_key)
    account.avatar_frame = profile_presets.pick(form.get('avatar_frame'), profile_presets.AVATAR_FRAMES,
                                                account.avatar_frame_key)
    account.banner = profile_presets.pick(form.get('banner'), profile_presets.BANNERS, account.banner_key)
    db.session.commit()
    if account.role == 'technician':
        from services import profile_photo_rule
        profile_photo_rule.photo_added(account)     # a photo ends the "add your profile photo" notice
    if account.role != 'technician':      # the Tech ID stays the technician's sign-in name
        session['username'] = account.shown_name
    log_activity(account.id, 'profile_update', 'Updated profile look', role=account.role)
    flash('Your profile look was saved.', 'success')
    return back

@app.route('/admin/profile', methods=['GET', 'POST'])
@admin_required
def admin_profile():
    admin = current_account()
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'details':
            full_name = (request.form.get('full_name') or '').strip()
            phone = (request.form.get('phone') or '').strip()
            if not full_name or len(full_name) > 100 or len(phone) > 20:
                flash('Enter your full name (up to 100 characters) and a phone number up to 20 characters.', 'danger')
            else:
                admin.full_name, admin.phone = full_name, phone or None
                db.session.commit()
                session['username'] = admin.shown_name
                log_activity(admin.id, 'profile_update', 'Updated admin profile details')
                flash('Your details were saved.', 'success')
        elif action == 'password':
            current = request.form.get('current_password') or ''
            new = request.form.get('new_password') or ''
            problem = (None if admin.check_password(current) else 'Your current password is incorrect.') \
                or password_problem(new, request.form.get('confirm_password') or '')
            if problem:
                flash(problem, 'danger')
            else:
                admin.set_password(new)
                db.session.commit()
                log_activity(admin.id, 'password_change', 'Changed admin password')
                flash('Password updated.', 'success')
        return redirect(url_for('admin_profile'))
    stats = {
        'messages': Message.query.filter_by(sender_role='admin', sender_id=admin.id).count(),
        'notifications': Notification.query.filter_by(user_role='admin', user_id=admin.id).count(),
        'actions': ActivityLog.query.filter_by(user_role='admin', user_id=admin.id).count(),
    }
    recent = ActivityLog.query.filter_by(user_role='admin', user_id=admin.id)\
        .order_by(ActivityLog.created_at.desc()).limit(6).all()
    return render_template('admin/profile.html', admin=admin, stats=stats, recent=recent)

# ==================== PROFILE ROUTE ====================
@app.route('/user/profile', methods=['GET', 'POST'])
@login_required
def user_profile():
    user_id = session.get('user_id')
    user = current_account()
    if request.method == 'POST':
        full_name = request.form.get('full_name', '').strip()
        birth_date = request.form.get('birth_date', '')
        current_password = request.form.get('current_password', '')
        new_password = request.form.get('new_password', '')
        confirm_password = request.form.get('confirm_password', '')

        if not full_name:
            flash('Full name is required.', 'danger')
            return redirect(url_for('user_profile'))
        user.full_name = full_name
        user.phone = request.form.get('phone', '').strip()
        user.address = request.form.get('address', '').strip()
        user.city = request.form.get('city', '').strip()
        user.province = request.form.get('province', '').strip()
        user.postal_code = request.form.get('postal_code', '').strip()
        if birth_date:
            try:
                user.birth_date = datetime.strptime(birth_date, '%Y-%m-%d').date()
            except ValueError:
                flash('Invalid birth date format.', 'danger')
                return redirect(url_for('user_profile'))

        if new_password or confirm_password or current_password:
            if not current_password:
                flash('Current password is required to change password.', 'danger'); return redirect(url_for('user_profile'))
            if not user.check_password(current_password):
                flash('Current password is incorrect.', 'danger'); return redirect(url_for('user_profile'))
            if not new_password or not confirm_password:
                flash('New password and confirmation are required.', 'danger'); return redirect(url_for('user_profile'))
            problem = password_problem(new_password, confirm_password)
            if problem:
                flash(problem, 'danger'); return redirect(url_for('user_profile'))
            user.set_password(new_password)
            flash('Password updated successfully!', 'success')

        db.session.commit()
        create_notification(user_id, 'Profile Updated', 'Your profile information has been updated successfully.',
                            'success', email=False, role='customer')
        flash('Profile updated successfully!', 'success')
        log_activity(user_id, 'profile_update', 'Updated profile information')
        return redirect(url_for('user_profile'))
    return render_template('user/profile.html', user=user, notifications=_unread_notifs(user_id))

# ==================== API USER ROUTES ====================
@app.route('/api/user/activity-log')
@login_required
def api_user_activity_log():
    logs = ActivityLog.query.filter_by(user_role='customer', user_id=session.get('user_id'))\
        .order_by(ActivityLog.created_at.desc()).limit(50).all()
    return jsonify([{'action': l.action, 'details': l.details, 'ip_address': l.ip_address,
                     'created_at': l.created_at.strftime('%Y-%m-%d %H:%M:%S')} for l in logs])

@app.route('/api/user/download-data')
@login_required
def api_user_download_data():
    user = current_account()
    return jsonify({
        'user': user.to_dict(),
        'bookings': [{'booking_number': b.booking_number, 'service': b.service.name,
                      'device_type': b.device_type, 'status': b.status,
                      'booking_date': b.booking_date.strftime('%Y-%m-%d'),
                      'booking_time': b.booking_time.strftime('%H:%M'),
                      'created_at': b.created_at.strftime('%Y-%m-%d %H:%M:%S')} for b in user.bookings],
        'transactions': [{'transaction_number': t.transaction_number, 'amount': float(t.amount),
                          'payment_method': t.payment_method, 'payment_status': t.payment_status,
                          'transaction_date': t.transaction_date.strftime('%Y-%m-%d %H:%M:%S')}
                         for t in user.transactions]})

def _account_has_history(account):
    """True if business records reference this account, which means the row must
    be kept (anonymized) rather than deleted."""
    from models.technician_models import (ServiceReport, IncidentReport, ServiceRating,
                                          UploadedFile, ApprovalRequest)
    if account.role == 'customer':
        queries = [Booking.query.filter_by(customer_id=account.id),
                   Order.query.filter_by(customer_id=account.id),
                   Transaction.query.filter_by(customer_id=account.id),
                   SupportTicket.query.filter_by(customer_id=account.id),
                   ServiceRating.query.filter_by(customer_id=account.id)]
    elif account.role == 'technician':
        queries = [Booking.query.filter_by(technician_id=account.id),
                   ServiceReport.query.filter_by(technician_id=account.id),
                   IncidentReport.query.filter_by(technician_id=account.id),
                   ServiceRating.query.filter_by(technician_id=account.id),
                   UploadedFile.query.filter_by(technician_id=account.id),
                   ApprovalRequest.query.filter_by(technician_id=account.id)]
    else:
        queries = []
    return any(q.first() is not None for q in queries)

def _delete_account_private_rows(account):
    """Rows that only matter to this account. Does not commit."""
    Notification.query.filter_by(user_role=account.role, user_id=account.id).delete()
    ActivityLog.query.filter_by(user_role=account.role, user_id=account.id).delete()
    if account.role == 'technician' and (account.id_document_file or account.id_back_file):
        from services.technician_service import delete_id_document
        delete_id_document(account.id_document_file)
        delete_id_document(account.id_back_file)
        account.id_document_file = account.id_document_mime = None
        account.id_back_file = account.id_back_mime = None
    if account.role == 'technician':
        TechnicianEmployee.query.filter_by(technician_id=account.id).update(
            {'technician_id': None, 'registered_at': None}, synchronize_session=False)
        from services.technician_service import delete_credential_file
        for cred in TechnicianCredential.query.filter_by(technician_id=account.id).all():
            delete_credential_file(cred.file)
            db.session.delete(cred)
    if account.role == 'customer':
        for cart in ShoppingCart.query.filter_by(customer_id=account.id).all():
            CartItem.query.filter_by(cart_id=cart.id).delete()
            db.session.delete(cart)
        UserPreference.query.filter_by(customer_id=account.id).delete()

def _delete_account_messages(account):
    """Messages to/from this account, with their attachment rows. Does not commit."""
    mine = Message.query.filter(or_(and_(Message.sender_role == account.role, Message.sender_id == account.id),
                                    and_(Message.recipient_role == account.role, Message.recipient_id == account.id)))
    ids = [m.id for m in mine.all()]
    if ids:
        MessageAttachment.query.filter(MessageAttachment.message_id.in_(ids)).delete(synchronize_session=False)
        Message.query.filter(Message.id.in_(ids)).delete(synchronize_session=False)

def _anonymize_account(account):
    """Strip personal data and lock the account, keeping the row so bookings,
    orders and payments that point at it stay intact. Does not commit."""
    _delete_account_private_rows(account)
    if hasattr(account, 'username'):
        account.username = f'deleted-{account.role}-{account.id}'
    account.email = f'deleted-{account.role}-{account.id}@deleted.invalid'
    account.full_name = 'Deleted user'
    columns = account.__table__.columns
    for field in ('phone', 'address', 'city', 'province', 'postal_code', 'latitude',
                  'longitude', 'birth_date', 'oauth_provider', 'oauth_id', 'id_type', 'id_number', 'gender'):
        if field in columns:
            setattr(account, field, None)
    account.password_hash = bcrypt.generate_password_hash(secrets.token_urlsafe(32)).decode('utf-8')
    account.is_active = False

def close_account(account):
    """Delete the account, or anonymize it when the shop must keep its records.
    Returns 'account_deleted' or 'account_anonymized'. Commits."""
    if _account_has_history(account):
        _anonymize_account(account)
        action = 'account_anonymized'
    else:
        _delete_account_private_rows(account)
        _delete_account_messages(account)
        db.session.delete(account)
        action = 'account_deleted'
    db.session.commit()
    return action

@app.route('/api/user/delete-account', methods=['POST'])
@login_required
def api_user_delete_account():
    user = current_account()
    user_id = user.id
    active = Booking.query.filter(Booking.customer_id == user_id,
                                  Booking.status.in_(ACTIVE_STATUSES)).count()
    if active > 0:
        return jsonify({'success': False, 'message': 'Cannot delete account with active bookings. Please cancel all bookings first.'}), 400
    try:
        action = close_account(user)
    except Exception:
        db.session.rollback()
        app.logger.exception('Account deletion failed for customer %s', user_id)
        return jsonify({'success': False, 'message': 'Your account could not be deleted. Please contact support.'}), 500
    log_activity(None, action, f'Customer #{user_id} closed their account')
    session.clear()
    return jsonify({'success': True, 'message': 'Account deleted successfully.'})

@app.route('/api/user/update-preferences', methods=['POST'])
@login_required
def api_user_update_preferences():
    user_id = session.get('user_id')
    data = request.get_json(silent=True) or {}
    p = UserPreference.query.filter_by(user_id=user_id).first()
    if not p:
        p = UserPreference(user_id=user_id)
        db.session.add(p)
    p.language = data.get('language', 'en')
    p.theme = data.get('theme', 'light')
    p.email_notifications = data.get('email_notifications', True)
    p.sms_notifications = data.get('sms_notifications', False)
    p.booking_reminders = data.get('booking_reminders', True)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Preferences updated successfully.'})
 
@app.route('/api/user/email-notifications', methods=['POST'])
@login_required
def api_user_email_notifications():
    """Turn notification emails on/off without touching other preferences.
    (Password-reset emails are always sent.)"""
    enabled = bool((request.get_json(silent=True) or {}).get('enabled'))
    p = UserPreference.query.filter_by(user_id=session['user_id']).first()
    if not p:
        p = UserPreference(user_id=session['user_id'])
        db.session.add(p)
    p.email_notifications = enabled
    db.session.commit()
    return jsonify({'success': True, 'enabled': enabled,
                    'message': 'Email notifications ' + ('on.' if enabled else 'off.')})

@app.route('/api/user/verify-email', methods=['POST'])
@login_required
def api_user_verify_email():
    # TODO: no mail backend is configured, so nothing is actually sent yet.
    return jsonify({'success': False, 'message': 'Email verification is not available yet.'}), 501
 
@app.route('/api/user/theme', methods=['POST'])
@login_required
def api_user_update_theme():
    user_id = session.get('user_id')
    theme = (request.get_json(silent=True) or {}).get('theme', 'light')
    if theme not in ['light', 'dark', 'system']:
        return jsonify({'success': False, 'message': 'Invalid theme'}), 400
    p = UserPreference.query.filter_by(user_id=user_id).first()
    if not p:
        p = UserPreference(user_id=user_id)
        db.session.add(p)
    p.theme = theme
    db.session.commit()
    return jsonify({'success': True, 'message': 'Theme updated successfully', 'theme': theme})
 
@app.route('/api/user/preferences', methods=['GET'])
@login_required
def api_user_get_preferences():
    p = UserPreference.query.filter_by(user_id=session.get('user_id')).first()
    if not p:
        return jsonify({'language': 'en', 'theme': 'light', 'email_notifications': True,
                        'sms_notifications': False, 'booking_reminders': True})
    return jsonify({'language': p.language, 'theme': p.theme, 'email_notifications': p.email_notifications,
                    'sms_notifications': p.sms_notifications, 'booking_reminders': p.booking_reminders})
# ==================== SHOP ROUTES ====================

@cache.cached(timeout=60, key_prefix='active_products')
def get_cached_active_products():
    """Product rows only have plain columns (no relationships), so it's
    safe to cache the ORM objects directly across requests - there's no
    lazy-loaded foreign key that could raise DetachedInstanceError once
    the request that fetched them has ended. Cutting this repeated,
    identical query (every shop page load, by every customer) down to
    once per minute is the single highest-value cache in the app."""
    return Product.query.filter_by(is_active=True).distinct().all()

HOT_DAYS = 30
ACTIVE_ORDER_STATUSES = ('pending', 'processing', 'out_for_delivery')

def _setting_values(*keys):
    rows = SystemSetting.query.filter(SystemSetting.setting_key.in_(keys)).all()
    return {r.setting_key: (r.value or '').strip() for r in rows}

def shop_location():
    """The shop's pin and city / province from Settings; the downtown shop
    (services/geo.py DEFAULT_SHOP) until an admin sets them."""
    v = _setting_values('shop_latitude', 'shop_longitude', 'shop_city', 'shop_province')
    def num(key):
        try:
            return float(v[key]) if v.get(key) else None
        except ValueError:
            return None
    lat, lng = num('shop_latitude'), num('shop_longitude')
    if lat is None or lng is None:
        lat, lng = geo.DEFAULT_SHOP['lat'], geo.DEFAULT_SHOP['lng']
    return {'lat': lat, 'lng': lng,
            'city': v.get('shop_city') or geo.DEFAULT_SHOP['city'],
            'province': v.get('shop_province') or geo.DEFAULT_SHOP['province']}

def _address_point(obj):
    """Pin + city/province of a customer or an order's delivery snapshot."""
    return {'lat': obj.latitude, 'lng': obj.longitude, 'city': obj.city, 'province': obj.province}

def delivery_estimate(dest, order=None):
    """Delivery window for an address (or an existing order), from the distance to
    the shop and the riders on duty against the orders already waiting."""
    km, basis = delivery_eta.road_distance_km(shop_location(), dest)
    riders = DeliveryRider.query.filter_by(is_active=True, on_duty=True).count()
    ahead = Order.query.filter(Order.status.in_(ACTIVE_ORDER_STATUSES))
    if order is not None and order.id:
        ahead = ahead.filter(Order.id != order.id, Order.created_at <= order.created_at)
    dispatched = order.dispatched_at if order is not None and order.status == 'out_for_delivery' else None
    est = delivery_eta.estimate(datetime.utcnow(), km, riders, ahead.count(), dispatched_at=dispatched)
    est.update(distance_km=km, basis=basis, riders_on_duty=riders)
    return est

def _eta_json(est):
    return {'label': est['label'], 'note': est['note'], 'method': est['method'],
            'distance_km': est['distance_km'], 'basis': est['basis'],
            'earliest': est['earliest'].isoformat(), 'latest': est['latest'].isoformat()}

def shop_highlights(products):
    """Per product: units sold in the last 30 days, 'hot' (the top 3 sellers with
    at least 2 sold) and 'low_price' (the cheapest quarter of the shop)."""
    since = datetime.utcnow() - timedelta(days=HOT_DAYS)
    rows = db.session.query(OrderItem.product_id, func.sum(OrderItem.quantity)) \
        .join(Order, Order.id == OrderItem.order_id) \
        .filter(Order.status != 'cancelled', Order.created_at >= since) \
        .group_by(OrderItem.product_id).all()
    sold = {pid: int(n or 0) for pid, n in rows}
    hot = {pid for pid, n in sorted(sold.items(), key=lambda kv: -kv[1])[:3] if n >= 2}
    prices = sorted(p.effective_price for p in products)
    cutoff = prices[(len(prices) - 1) // 4] if len(prices) >= 4 else None
    return {p.id: {'sold': sold.get(p.id, 0), 'hot': p.id in hot,
                   'low_price': cutoff is not None and p.effective_price <= cutoff} for p in products}

@app.route('/user/shop')
@login_required
def user_shop():
    user = current_account()
    products = get_cached_active_products()
    notifications = _unread_notifs(session.get('user_id'))
    highlights = shop_highlights(products)
    on_sale = [p for p in products if p.on_sale and p.stock_quantity > 0]
    banner = {
        'sale_count': len(on_sale),
        'max_discount': max((p.discount_percent for p in on_sale), default=0),
        'hot': [p.name for p in sorted(products, key=lambda p: -highlights[p.id]['sold'])
                if highlights[p.id]['hot']][:2],
        'riders_on_duty': DeliveryRider.query.filter_by(is_active=True, on_duty=True).count(),
    }
    
    cart_count = 0
    try:
        cart = ShoppingCart.query.filter_by(user_id=session.get('user_id'), status='active').first()
        if cart:
            cart_count = CartItem.query.filter_by(cart_id=cart.id).count()
    except:
        pass
    
    return render_template('user/shop.html', products=products, cart_count=cart_count, notifications=notifications,
                           user=user, highlights=highlights, banner=banner)

@app.route('/api/products')
@login_required
def api_products():
    category = request.args.get('category')
    search = request.args.get('search')
    sort = request.args.get('sort')
    
    query = Product.query.filter_by(is_active=True)
    
    if category and category != 'all':
        query = query.filter_by(category=category)
    
    if search:
        query = query.filter(
            or_(
                Product.name.ilike(f'%{search}%'),
                Product.description.ilike(f'%{search}%')
            )
        )
    
    if sort == 'price-low':
        query = query.order_by(Product.price.asc())
    elif sort == 'price-high':
        query = query.order_by(Product.price.desc())
    elif sort == 'newest':
        query = query.order_by(Product.created_at.desc())
    else:
        query = query.order_by(Product.name.asc())
    
    products = query.all()
    return jsonify([{
        'id': p.id,
        'name': p.name,
        'description': p.description,
        'price': float(p.price),
        'category': p.category,
        'stock_quantity': p.stock_quantity,
        'compatibility': p.compatibility,
        'image_url': p.image_url
    } for p in products])

@app.route('/api/product/<int:product_id>')
@login_required
def api_product_detail(product_id):
    product = Product.query.get_or_404(product_id)
    return jsonify({
        'id': product.id,
        'name': product.name,
        'description': product.description,
        'price': float(product.price),
        'category': product.category,
        'stock_quantity': product.stock_quantity,
        'compatibility': product.compatibility,
        'image_url': product.image_url,
        'is_active': product.is_active
    })

@app.route('/api/user/address', methods=['GET'])
@login_required
def api_get_user_address():
    """Return the delivery address currently saved on the user's account."""
    user = current_account()
    address = {
        'full_name': user.full_name or '',
        'phone': user.phone or '',
        'address': user.address or '',
        'city': user.city or '',
        'province': user.province or '',
        'postal_code': user.postal_code or '',
        'latitude': float(user.latitude) if user.latitude is not None else None,
        'longitude': float(user.longitude) if user.longitude is not None else None
    }
    has_address = bool(address['full_name'] and address['phone'] and address['address']
                        and address['city'] and address['province'] and address['postal_code'])
    return jsonify({'address': address, 'has_address': has_address})


@app.route('/api/user/address', methods=['POST'])
@login_required
def api_update_user_address():
    """Save/update the user's delivery address. Used by checkout when the
    account has no address on file yet, or when the user chooses to edit
    their existing address before placing an order."""
    user = current_account()
    data = request.get_json(silent=True) or {}

    full_name = (data.get('full_name') or '').strip()
    phone = (data.get('phone') or '').strip()
    address = (data.get('address') or '').strip()
    city = (data.get('city') or '').strip()
    province = (data.get('province') or '').strip()
    postal_code = (data.get('postal_code') or '').strip()

    # Optional map pin dropped by the user (from the Leaflet location picker).
    latitude = data.get('latitude')
    longitude = data.get('longitude')
    try:
        latitude = float(latitude) if latitude not in (None, '') else None
        longitude = float(longitude) if longitude not in (None, '') else None
    except (TypeError, ValueError):
        latitude = None
        longitude = None

    missing = [label for label, value in [
        ('full name', full_name), ('phone number', phone), ('street address', address),
        ('city', city), ('province', province), ('postal code', postal_code)
    ] if not value]
    if missing:
        return jsonify({'success': False, 'message': f"Please fill in: {', '.join(missing)}."}), 400
    if latitude is not None and longitude is not None and not geo.inside_tacloban(latitude, longitude):
        return jsonify({'success': False, 'message': 'We deliver inside Tacloban City only. '
                                                     'Please move the pin inside the city line.'}), 400

    user.full_name = full_name
    user.phone = phone
    user.address = address
    user.city = city
    user.province = province
    user.postal_code = postal_code
    if latitude is not None and longitude is not None:
        user.latitude = latitude
        user.longitude = longitude
    db.session.commit()

    log_activity(user.id, 'address_update', 'Updated delivery address during checkout')

    return jsonify({
        'success': True,
        'message': 'Delivery address saved.',
        'address': {
            'full_name': user.full_name,
            'phone': user.phone,
            'address': user.address,
            'city': user.city,
            'province': user.province,
            'postal_code': user.postal_code,
            'latitude': float(user.latitude) if user.latitude is not None else None,
            'longitude': float(user.longitude) if user.longitude is not None else None
        }
    })


@app.route('/api/cart', methods=['GET'])
@login_required
def api_get_cart():
    user_id = session.get('user_id')
    cart = ShoppingCart.query.filter_by(user_id=user_id, status='active').first()
    
    if not cart:
        return jsonify({'items': [], 'total': 0, 'count': 0})
    
    items = []
    total = 0
    
    cart_items = CartItem.query.filter_by(cart_id=cart.id).all()
    
    for item in cart_items:
        product = Product.query.get(item.product_id)
        if product and product.is_active:
            price = float(product.effective_price)       # today's price, sale included
            subtotal = price * item.quantity
            total += subtotal
            items.append({
                'id': item.id,
                'product_id': item.product_id,
                'product_name': product.name,
                'quantity': item.quantity,
                'price': price,
                'regular_price': float(product.price),
                'on_sale': product.on_sale,
                'subtotal': subtotal
            })
    
    return jsonify({
        'items': items,
        'total': total,
        'count': len(items)
    })

MAX_CART_QUANTITY = 99

def _parse_quantity(value, minimum=1):
    """Whole number between `minimum` and MAX_CART_QUANTITY, else None.
    Rejects bools, floats, strings like '2.5', and negative numbers."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or not minimum <= value <= MAX_CART_QUANTITY:
        return None
    return value

def _owned_cart_item(item_id):
    """The cart item if it belongs to the signed-in user's cart, else None."""
    cart_item = CartItem.query.get(item_id) if item_id else None
    if not cart_item:
        return None
    cart = ShoppingCart.query.get(cart_item.cart_id)
    if not cart or cart.user_id != session.get('user_id'):
        return None
    return cart_item

# Stock is NOT reserved while items sit in a cart. Adding or updating only
# checks availability; api_cart_checkout() locks the product rows, checks
# again, and deducts stock in the same transaction that creates the order.
@app.route('/api/cart/add', methods=['POST'])
@login_required
def api_cart_add():
    data = request.get_json(silent=True) or {}
    product_id = data.get('product_id')
    quantity = _parse_quantity(data.get('quantity', 1))

    if not product_id:
        return jsonify({'success': False, 'message': 'Product ID required'}), 400
    if quantity is None:
        return jsonify({'success': False, 'message': f'Quantity must be a whole number from 1 to {MAX_CART_QUANTITY}.'}), 400

    product = Product.query.get(product_id)
    if not product or not product.is_active:
        return jsonify({'success': False, 'message': 'Product not found'}), 404

    user_id = session.get('user_id')
    cart = ShoppingCart.query.filter_by(user_id=user_id, status='active').first()
    if not cart:
        cart = ShoppingCart(user_id=user_id, status='active')
        db.session.add(cart)
        db.session.flush()

    cart_item = CartItem.query.filter_by(cart_id=cart.id, product_id=product.id).first()
    in_cart = cart_item.quantity if cart_item else 0
    if in_cart + quantity > product.stock_quantity:
        available = max(product.stock_quantity - in_cart, 0)
        return jsonify({'success': False, 'message': f'Not enough stock. Only {available} more available.'}), 400
    if in_cart + quantity > MAX_CART_QUANTITY:
        return jsonify({'success': False, 'message': f'You can order at most {MAX_CART_QUANTITY} of one item.'}), 400

    if cart_item:
        cart_item.quantity += quantity
        cart_item.price = product.effective_price
    else:
        db.session.add(CartItem(cart_id=cart.id, product_id=product.id,
                                quantity=quantity, price=product.effective_price))
    db.session.commit()

    cart_count = CartItem.query.filter_by(cart_id=cart.id).count()
    return jsonify({
        'success': True,
        'message': f'{product.name} added to cart',
        'cart_count': cart_count
    })

@app.route('/api/cart/update', methods=['POST'])
@login_required
def api_cart_update():
    data = request.get_json(silent=True) or {}
    quantity = _parse_quantity(data.get('quantity'), minimum=0)
    if quantity is None:
        return jsonify({'success': False, 'message': f'Quantity must be a whole number from 0 to {MAX_CART_QUANTITY}.'}), 400

    cart_item = _owned_cart_item(data.get('item_id'))
    if not cart_item:
        return jsonify({'success': False, 'message': 'Item not found'}), 404

    if quantity == 0:
        db.session.delete(cart_item)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Item removed from cart'})

    product = Product.query.get(cart_item.product_id)
    if not product or not product.is_active:
        return jsonify({'success': False, 'message': 'Product not found'}), 404
    if quantity > product.stock_quantity:
        return jsonify({'success': False, 'message': f'Insufficient stock. Only {product.stock_quantity} available.'}), 400

    cart_item.quantity = quantity
    db.session.commit()
    return jsonify({'success': True, 'message': 'Cart updated'})

@app.route('/api/cart/remove/<int:item_id>', methods=['DELETE'])
@login_required
def api_cart_remove(item_id):
    cart_item = _owned_cart_item(item_id)
    if not cart_item:
        return jsonify({'success': False, 'message': 'Item not found'}), 404
    db.session.delete(cart_item)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Item removed from cart'})

@app.route('/api/cart/clear', methods=['POST'])
@login_required
def api_cart_clear():
    cart = ShoppingCart.query.filter_by(user_id=session.get('user_id'), status='active').first()
    if cart:
        CartItem.query.filter_by(cart_id=cart.id).delete()
        db.session.commit()
    return jsonify({'success': True, 'message': 'Cart cleared'})

@app.route('/api/cart/checkout', methods=['POST'])
@login_required
def api_cart_checkout():
    user_id = session.get('user_id')
    user = db.session.get(Customer, user_id)
    data = request.get_json(silent=True) or request.form

    # Cash on delivery, or online through PayMongo, paid right after the order is placed:
    #   paymongo           QR Ph code shown on our own page (scan with GCash, Maya, a bank app)
    #   paymongo_checkout  PayMongo's own payment page: GCash, Maya, card, GrabPay or QR Ph
    # Both online choices are stored as 'paymongo'; PayMongo confirms the payment either way.
    choice = (data.get('payment_method') or '').strip().lower()
    if choice not in ('cod', 'paymongo', 'paymongo_checkout') or \
            (choice != 'cod' and not paymongo_service.is_enabled(app)):
        return jsonify({'success': False, 'message': 'Please select a valid payment method.'}), 400
    payment_method = 'cod' if choice == 'cod' else 'paymongo'

    # The delivery address lives on the user's account (single saved address
    # per user, same as the profile page). It must be complete before an
    # order can be placed - checked here server-side since the client-side
    # checkout state can't be trusted on its own.
    if not (user.full_name and user.phone and user.address and user.city and user.province and user.postal_code):
        return jsonify({
            'success': False,
            'error': 'address_required',
            'message': 'Please add a complete delivery address before placing your order.'
        }), 400

    # Full formatted line, kept for backward compatibility with anything
    # that reads order.shipping_address directly.
    shipping_address = ', '.join(filter(None, [
        user.address, user.city, user.province, user.postal_code
    ]))

    # Lock the cart row: a second checkout sent at the same moment (double click,
    # two tabs) waits here, then finds the cart already completed.
    cart = ShoppingCart.query.filter_by(user_id=user_id, status='active').with_for_update().first()

    if not cart:
        db.session.rollback()
        recent = Order.query.filter(Order.customer_id == user_id,
                                    Order.created_at >= datetime.utcnow() - timedelta(minutes=2))\
            .order_by(Order.id.desc()).first()
        if recent:
            return jsonify({'success': True, 'message': 'Your order was already placed.',
                            'order_number': recent.order_number, 'total': float(recent.total_amount),
                            'duplicate': True})
        return jsonify({'success': False, 'message': 'Cart is empty'}), 400

    cart_items = CartItem.query.filter_by(cart_id=cart.id).all()
    if not cart_items:
        return jsonify({'success': False, 'message': 'Cart is empty'}), 400
    
    # Lock the product rows so two checkouts can't both take the last unit,
    # then check stock and price against the current product, not the cart.
    products = {}
    for item in cart_items:
        product = Product.query.filter_by(id=item.product_id).with_for_update().first()
        if not product or not product.is_active:
            db.session.rollback()
            return jsonify({'success': False,
                            'message': 'An item in your cart is no longer available. Please remove it and try again.'}), 400
        if item.quantity < 1 or product.stock_quantity < item.quantity:
            db.session.rollback()
            return jsonify({'success': False,
                            'message': f'Insufficient stock for {product.name}. Only {max(product.stock_quantity, 0)} available.'}), 400
        products[item.id] = product

    total_amount = sum(item.quantity * products[item.id].effective_price for item in cart_items)
    eta = delivery_estimate(_address_point(user))

    order = Order(
        user_id=user_id,
        # order_number is filled in below, after flush(), using the row's
        # real auto-increment id. Generating it from a COUNT(*) query (the
        # previous approach) is a race condition: two checkouts happening
        # at the same time can read the same count and collide on the
        # unique constraint. The id is guaranteed unique by the database.
        order_number='PENDING',
        total_amount=total_amount,
        status='pending',
        shipping_address=shipping_address or None,
        # Snapshot of the delivery address exactly as it was when this
        # order was placed - independent of any later profile edits.
        recipient_name=user.full_name,
        recipient_phone=user.phone,
        address_line=user.address,
        city=user.city,
        province=user.province,
        postal_code=user.postal_code,
        latitude=user.latitude,
        longitude=user.longitude,
        payment_method=payment_method,
        # COD is only confirmed as paid once the order is delivered; GCash
        # payments sit as pending until an admin checks the payment
        # screenshot, same as the existing booking payment flow.
        payment_status='pending',
        distance_km=eta['distance_km'],
        eta_from=delivery_eta.to_utc_naive(eta['earliest']),
        eta_to=delivery_eta.to_utc_naive(eta['latest'])
    )
    db.session.add(order)
    db.session.flush()
    order.order_number = f"ORD{datetime.utcnow().strftime('%y%m%d')}{order.id:04d}"
    
    for item in cart_items:
        product = products[item.id]
        db.session.add(OrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity=item.quantity,
            price=product.effective_price
        ))
        product.stock_quantity -= item.quantity
        db.session.delete(item)
    
    cart.status = 'completed'

    transaction = Transaction(
        transaction_number=placeholder_number(),
        order_id=order.id,
        user_id=user_id,
        amount=total_amount,
        payment_method=payment_method,
        payment_status='pending'
    )
    db.session.add(transaction)
    db.session.flush()
    assign_transaction_number(transaction)

    db.session.commit()
    cache.delete('active_products')  # stock just changed

    if choice == 'paymongo_checkout':
        notif_message = (
            f"Your order #{order.order_number} (₱{total_amount:,.2f}) has been placed. Pay on PayMongo's page "
            f'with GCash, Maya or a card; we start preparing it as soon as the payment arrives. '
            f'Estimated delivery: {eta["label"]}.'
        )
    elif payment_method == 'paymongo':
        notif_message = (
            f'Your order #{order.order_number} (₱{total_amount:,.2f}) has been placed. Scan the QR code to pay; '
            f'we start preparing it as soon as the payment arrives. Estimated delivery: {eta["label"]}.'
        )
    else:
        notif_message = (
            f'Your order #{order.order_number} (₱{total_amount:,.2f}) has been placed. '
            f'Pay in cash when it arrives. Estimated delivery: {eta["label"]}.'
        )
    create_notification(user_id, 'Order Placed', notif_message, 'success', role='customer')

    return jsonify({
        'success': True,
        'message': 'Order placed successfully!',
        'order_number': order.order_number,
        'total': float(total_amount),
        'eta': eta['label'],
        # QR Ph: the page now shows the QR code for this transaction (see /api/payments/<id>/qr).
        'transaction_id': transaction.id if choice == 'paymongo' else None,
        # PayMongo's page: the shop posts the customer here, which sends them on to PayMongo.
        'pay_url': url_for('user_payment_paymongo', transaction_id=transaction.id)
                   if choice == 'paymongo_checkout' else None
    })

@app.route('/api/checkout/summary')
@login_required
def api_checkout_summary():
    """What the checkout window shows: the amount to pay (worked out here, not
    trusted from the page) and the delivery estimate for the saved address."""
    user = db.session.get(Customer, session.get('user_id'))
    cart = ShoppingCart.query.filter_by(user_id=user.id, status='active').first()
    items = CartItem.query.filter_by(cart_id=cart.id).all() if cart else []
    total = sum((i.product.effective_price * i.quantity for i in items if i.product and i.product.is_active), 0)
    return jsonify({
        'total': float(total),
        'eta': _eta_json(delivery_estimate(_address_point(user))),
    })
# Add this to app.py - Order Cancellation with Stock Restoration

@app.route('/user/orders')
@login_required
def user_orders():
    """View all orders for the current user"""
    user_id = session.get('user_id')
    user = db.session.get(Customer, user_id)
    status_filter = request.args.get('status', 'all')

    base_query = Order.query.filter_by(user_id=user_id)
    all_orders = base_query.order_by(Order.created_at.desc()).all()

    status_counts = {key: sum(1 for o in all_orders if o.status == key) for key in ORDER_STATUS_LABELS}
    status_counts['all'] = len(all_orders)

    if status_filter != 'all':
        orders = [o for o in all_orders if o.status == status_filter]
    else:
        orders = all_orders
    etas = {o.id: delivery_estimate(_address_point(o), o)['label']
            for o in orders if o.status in ACTIVE_ORDER_STATUSES}

    notifications = _unread_notifs(user_id)
    return render_template(
        'user/orders.html',
        orders=orders,
        status_filter=status_filter,
        status_counts=status_counts,
        status_labels=ORDER_STATUS_LABELS,
        etas=etas,
        notifications=notifications,
        user=user
    )

ORDER_STATUS_LABELS = {'pending': 'Pending', 'processing': 'Preparing', 'out_for_delivery': 'Out for delivery',
                       'completed': 'Delivered', 'cancelled': 'Cancelled'}
app.jinja_env.globals['order_status_labels'] = ORDER_STATUS_LABELS

def _order_paid_transactions(order):
    """Payments on the order that were confirmed or that the customer sent proof for."""
    return [t for t in order.transactions
            if t.payment_status == 'confirmed' or
            (t.payment_status in ('pending', 'rejected') and (t.receipt_image or t.gcash_reference or t.reference_number))]

def customer_cancel_block(order):
    """Why the customer may not cancel this order themselves, or None if they may."""
    if order.status in ('completed', 'cancelled'):
        return 'This order cannot be cancelled.'
    if order.status == 'out_for_delivery':
        return 'This order is already on its way. Please contact support if you need to return it.'
    if order.payment_status == 'confirmed' and order.status != 'pending':
        return 'This paid order is already being prepared. Please contact support to cancel it.'
    return None

GCASH_NUMBER_RE = re.compile(r'(09\d{9}|\+639\d{9})')

def _cancel_order(order, cancelled_by='system', payout_account=None):
    """Cancel an order: restore its stock, close unpaid payments, and open a refund
    for any payment that was confirmed or that the customer sent proof for.
    Commits. Returns the refunds it opened. Callers check whether the order may
    be cancelled first."""
    for txn in order.transactions:
        sync_paymongo_payment(txn)          # paid online but not recorded yet? record it first
        close_paymongo_checkout(txn)        # no paying an unpaid link after this
    for item in order.items:
        product = Product.query.get(item.product_id)
        if product:
            product.stock_quantity += item.quantity
    now = datetime.utcnow()
    order.status = 'cancelled'
    order.updated_at = now
    to_refund = []
    for txn in order.transactions:
        if txn.payment_status == 'confirmed':
            to_refund.append(txn)
        elif txn.payment_status in ('pending', 'rejected'):
            if txn.receipt_image or txn.gcash_reference or txn.reference_number:
                to_refund.append(txn)               # customer says they paid
            txn.payment_status = 'cancelled'
            txn.updated_at = now
    if order.payment_status != 'confirmed':
        order.payment_status = 'cancelled'
    opened = []
    for txn in to_refund:
        why = (f'Order {order.order_number} cancelled after the payment was confirmed.'
               if txn.payment_status == 'confirmed' else
               f'Order {order.order_number} cancelled after the customer sent GCash payment proof. '
               f'Check the money arrived before refunding.')
        refund, created = open_refund(txn, why, created_by=cancelled_by, order=order)
        if created:
            refund.payout_account = payout_account
            opened.append(refund)
    db.session.commit()
    cache.delete('active_products')
    # Online payments go straight back through PayMongo; the rest wait for an admin.
    if [r for r in opened if not paymongo_auto_refund(r)]:
        notify_admins('Refund to process',
                      f'Order {order.order_number} was cancelled with a paid or possibly paid charge. See Refunds.',
                      'warning')
    return opened

@app.route('/api/order/<int:order_id>/cancel', methods=['POST'])
@login_required
def api_order_cancel(order_id):
    """Cancel an order and restore stock"""
    user_id = session.get('user_id')
    order = Order.query.get_or_404(order_id)
    
    # Check if order belongs to user
    if order.user_id != user_id:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 403

    # A paid order can be cancelled by the customer only before it is being
    # prepared; the payment then goes to Refunds. Later, they contact support.
    blocked = customer_cancel_block(order)
    if blocked:
        return jsonify({'success': False, 'message': blocked}), 400

    # Money already sent by GCash is returned in full to the number they give.
    data = request.get_json(silent=True) or {}
    paid = _order_paid_transactions(order)
    payout = re.sub(r'[\s-]', '', str(data.get('refund_to') or ''))
    # Online (PayMongo) payments go back to the card / e-wallet automatically.
    manual = [t for t in paid if t.payment_method != 'paymongo']
    if manual and not GCASH_NUMBER_RE.fullmatch(payout):
        return jsonify({'success': False, 'error': 'refund_number_required',
                        'message': 'Enter the GCash number (09XXXXXXXXX) where we should send your refund.'}), 400

    refunds = _cancel_order(order, cancelled_by=f'customer #{user_id}', payout_account=payout or None)
    msg = f'Your order #{order.order_number} has been cancelled.'
    for r in refunds:
        if r.status == 'refunded':
            msg += f' ₱{r.amount:,.2f} was refunded to the card or e-wallet you paid with.'
        else:
            msg += (f' ₱{r.amount:,.2f} will be refunded to GCash {payout or r.payout_account} once our team '
                    f'confirms the payment; you can follow it in My Orders.')
    create_notification(user_id, 'Order Cancelled', msg, 'warning', role='customer')
    return jsonify({'success': True, 'message': msg, 'refund_opened': bool(refunds)})

@app.route('/api/order/<int:order_id>', methods=['GET'])
@login_required
def api_order_detail(order_id):
    """Get order details"""
    user_id = session.get('user_id')
    order = Order.query.get_or_404(order_id)
    
    if order.user_id != user_id:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 403

    has_pin = order.latitude is not None and order.longitude is not None
    paid = _order_paid_transactions(order)
    txn = order.transactions[0] if order.transactions else None
    eta = None
    if order.status in ACTIVE_ORDER_STATUSES:
        eta = _eta_json(delivery_estimate(_address_point(order), order))
    blocked = customer_cancel_block(order)
    customer = db.session.get(Customer, user_id)

    return jsonify({
        'id': order.id,
        'order_number': order.order_number,
        'total_amount': float(order.total_amount),
        'status': order.status,
        'status_label': ORDER_STATUS_LABELS.get(order.status, order.status.title()),
        'can_cancel': blocked is None,
        'cancel_blocked_reason': blocked if order.status not in ('completed', 'cancelled') else None,
        'refund_on_cancel': float(sum(t.amount for t in paid if t.payment_method != 'paymongo')) if paid else 0,
        'refund_online': float(sum(t.amount for t in paid if t.payment_method == 'paymongo')),
        'pay_online_url': (url_for('user_payment_paymongo', transaction_id=txn.id)
                           if txn and order.payment_method in ('paymongo', 'cod') and can_pay_online(txn) else ''),
        'pay_transaction_id': (txn.id if txn and order.payment_method in ('paymongo', 'cod') and can_pay_online(txn)
                               else None),
        'refund_to_suggestion': customer.phone if customer and customer.phone else '',
        'eta': eta,
        'delivered_at': _ph_time(order.delivered_at),
        'tracking': _order_tracking(order, txn),
        'rider': ({'name': order.rider.name, 'phone': order.rider.phone or ''}
                  if order.rider and order.status in ('out_for_delivery', 'completed') else None),
        'payment': {
            'proof_url': receipt_url(txn) if txn else '',
            'reference': (txn.gcash_reference or txn.reference_number or '') if txn else '',
            'rejection_reason': txn.rejection_reason if txn and txn.payment_status == 'rejected' else '',
            'transaction_status': txn.payment_status if txn else '',
        },
        'refunds': [{
            'amount': float(r.amount), 'status': r.status, 'method': r.method or '',
            'reference': r.reference or '', 'payout_account': r.payout_account or '',
            'note': (r.note or '') if r.status == 'declined' else '',
            'created_at': _ph_time(r.created_at), 'processed_at': _ph_time(r.processed_at),
        } for t in order.transactions for r in t.refunds],
        # Legacy single-line string, still returned for compatibility.
        'shipping_address': order.shipping_address,
        # Structured address snapshot captured at checkout time.
        'address': {
            'recipient_name': order.recipient_name,
            'recipient_phone': order.recipient_phone,
            'address_line': order.address_line,
            'city': order.city,
            'province': order.province,
            'postal_code': order.postal_code,
            'latitude': float(order.latitude) if order.latitude is not None else None,
            'longitude': float(order.longitude) if order.longitude is not None else None,
            'has_pin': has_pin,
            'map_url': f'https://www.google.com/maps?q={order.latitude},{order.longitude}' if has_pin else None,
        },
        'payment_method': order.payment_method,
        'payment_status': order.payment_status,
        'created_at': order.created_at.strftime('%Y-%m-%d %H:%M:%S'),
        'items': [{
            'product_name': item.product.name if item.product else 'Removed product',
            'quantity': item.quantity,
            'price': float(item.price),
            'subtotal': float(item.price * item.quantity)
        } for item in order.items]
    })

def _ph_time(dt):
    """'Oct 30, 2026 2:15 PM' in Philippine time, or None."""
    return delivery_eta.to_ph(dt).strftime('%b %d, %Y %I:%M %p').replace(' 0', ' ') if dt else None

def _order_tracking(order, txn):
    """The order's progress, step by step, for the customer's tracking timeline."""
    rank = {'pending': 0, 'processing': 1, 'out_for_delivery': 2, 'completed': 3}.get(order.status, -1)
    steps = [{'key': 'placed', 'label': 'Order placed', 'done': True, 'at': _ph_time(order.created_at)}]
    if order.payment_method == 'paymongo':
        state = txn.payment_status if txn else 'pending'
        steps.append({'key': 'payment', 'done': order.payment_status in ('confirmed', 'refunded'),
                      'label': 'Paid online' if order.payment_status in ('confirmed', 'refunded')
                      else 'Waiting for your online payment',
                      'at': _ph_time(txn.paymongo_paid_at) if txn and txn.paymongo_paid_at else None})
    elif order.payment_method == 'gcash':
        state = txn.payment_status if txn else 'pending'
        steps.append({'key': 'payment', 'done': order.payment_status in ('confirmed', 'refunded'),
                      'problem': state == 'rejected',
                      'label': {'confirmed': 'GCash payment verified', 'refunded': 'GCash payment verified',
                                'rejected': 'Payment screenshot rejected'}.get(state, 'Checking your GCash payment'),
                      'at': _ph_time(txn.reviewed_at) if txn and state in ('confirmed', 'rejected') else None})
    steps += [
        {'key': 'processing', 'label': 'Preparing your order', 'done': rank >= 1, 'at': None},
        {'key': 'out_for_delivery', 'label': 'Out for delivery', 'done': rank >= 2,
         'at': _ph_time(order.dispatched_at)},
        {'key': 'completed', 'label': 'Delivered', 'done': rank >= 3, 'at': _ph_time(order.delivered_at)},
    ]
    if order.status == 'cancelled':
        steps = [st for st in steps if st['done']]
        steps.append({'key': 'cancelled', 'label': 'Order cancelled', 'done': True, 'problem': True,
                      'at': _ph_time(order.updated_at)})
    return steps
# ==================== TROUBLESHOOTING ROUTE ====================

@app.route('/api/troubleshoot', methods=['POST'])
@login_required
def api_troubleshoot():
    """Match the customer's description to the knowledge base (services/troubleshooter.py)
    and attach the service to book, with its starting price and a pre-filled booking link."""
    data = request.get_json(silent=True) or {}
    device = str(data.get('device') or '')
    description = str(data.get('description') or '')[:500]
    result = troubleshooter.diagnose(device, str(data.get('category') or ''), description)
    if result['status'] != 'ok':
        return jsonify(result), 422
    svc = Service.query.filter(func.lower(Service.name) == result['service'].lower(),
                               Service.is_active.is_(True)).first()
    result['service'] = None
    if svc and svc.category:
        label = troubleshooter.DEVICES.get(device, 'Laptop')
        result['service'] = {
            'id': svc.id, 'name': svc.name, 'price': float(svc.price or 0), 'hours': svc.estimated_hours or 1,
            'book_url': url_for('book_appointment', category_slug=svc.category.slug, service=svc.id,
                                device=label, issue=description.strip()),
        }
    result['support_url'] = url_for('support')
    return jsonify(result)

@app.route('/user/troubleshooting')
@login_required
def user_troubleshooting():
    notifications = _unread_notifs(session.get('user_id'))
    return render_template('user/troubleshooting.html', notifications=notifications,
                           devices=troubleshooter.DEVICES, categories=troubleshooter.CATEGORIES)

# ==================== ADMIN ROUTES ====================

@cache.cached(timeout=30, key_prefix='admin_dashboard_stats')
def get_cached_dashboard_stats():
    """Every count and trend below is a plain number - safe to cache, unlike
    the recent_* lists further down which carry SQLAlchemy relationships
    (booking.user, booking.service) that would raise DetachedInstanceError
    if reused across requests. The admin panel's own auto-refresh polls
    this route every 45 seconds from every open tab; without this cache,
    each poll re-runs 7 separate aggregate queries against the database
    for no new information 29 times out of 30."""
    total_users = Customer.query.count()
    total_technicians = Technician.query.count()
    total_bookings = Booking.query.count()
    pending_bookings = Booking.query.filter_by(status='pending').count()
    total_transactions = Transaction.query.count()
    pending_payments = Transaction.query.filter_by(payment_status='pending').filter(not_an_unpaid_fee_hold()).count()
    total_revenue = db.session.query(db.func.sum(Transaction.amount)).filter_by(payment_status='confirmed').scalar() or 0

    users_trend = calculate_trend(Customer, Customer.created_at)
    requests_trend = calculate_trend(Booking, Booking.created_at, Booking.status == 'pending')
    payments_trend = calculate_trend(Transaction, Transaction.transaction_date, Transaction.payment_status == 'pending')
    services_trend = calculate_trend(Booking, Booking.created_at)

    return {
        'total_users': total_users,
        'total_technicians': total_technicians,
        'total_bookings': total_bookings,
        'pending_bookings': pending_bookings,
        'total_transactions': total_transactions,
        'pending_payments': pending_payments,
        'total_revenue': total_revenue,
        'users_trend': users_trend,
        'requests_trend': requests_trend,
        'payments_trend': payments_trend,
        'services_trend': services_trend,
    }

@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    stats = get_cached_dashboard_stats()
    from models.technician_models import IncidentReport
    open_incidents = IncidentReport.query.filter_by(status='open').count()

    recent_bookings = Booking.query.order_by(Booking.created_at.desc()).limit(5).all()
    recent_users = all_accounts()[:5]
    recent_activities = ActivityLog.query.order_by(ActivityLog.created_at.desc()).limit(10).all()
    recent_pending_payments = Transaction.query.filter_by(payment_status='pending').filter(not_an_unpaid_fee_hold())\
        .order_by(Transaction.transaction_date.desc()).limit(3).all()

    return render_template('admin/admin_dashboard.html',
                         total_users=stats['total_users'],
                         total_technicians=stats['total_technicians'],
                         total_bookings=stats['total_bookings'],
                         pending_bookings=stats['pending_bookings'],
                         total_transactions=stats['total_transactions'],
                         pending_payments=stats['pending_payments'],
                         open_incidents=open_incidents,
                         total_revenue=stats['total_revenue'],
                         recent_bookings=recent_bookings,
                         recent_users=recent_users,
                         recent_activities=recent_activities,
                         recent_pending_payments=recent_pending_payments,
                         users_trend=stats['users_trend'],
                         requests_trend=stats['requests_trend'],
                         payments_trend=stats['payments_trend'],
                         services_trend=stats['services_trend'])

def build_admin_user_summary(user):
    """Row-level shape for the User Management table - list view + live polling.
    `key` ('customer-5') identifies the account; `id` alone repeats across tables."""
    presence = get_user_presence(user)
    return {
        'key': user.key,
        'id': user.id,
        'full_name': user.full_name,
        'email': user.email,
        'phone': user.phone,
        'role': user.role,
        'username': getattr(user, 'username', None),
        'is_active': user.is_active,
        'id_verified': user.id_verified if user.role == 'technician' else None,
        'created_at': user.created_at.strftime('%Y-%m-%d') if user.created_at else None,
        **presence
    }

def build_admin_user_detail(user):
    """Full-detail shape for the eye-icon modal: profile + presence + activity stats."""
    presence = get_user_presence(user)
    stats, recent_orders, recent_bookings = {}, [], []
    if user.role == 'customer':
        total_spent = db.session.query(db.func.sum(Transaction.amount)).filter_by(
            customer_id=user.id, payment_status='confirmed').scalar() or 0
        stats = {'orders_count': Order.query.filter_by(customer_id=user.id).count(),
                 'bookings_count': Booking.query.filter_by(customer_id=user.id).count(),
                 'total_spent': float(total_spent)}
        recent_orders = Order.query.filter_by(customer_id=user.id).order_by(Order.created_at.desc()).limit(5).all()
        recent_bookings = Booking.query.filter_by(customer_id=user.id).order_by(Booking.created_at.desc()).limit(5).all()
    elif user.role == 'technician':
        from models.technician_models import technician_rating
        rating, rating_count = technician_rating(user.id)
        stats = {'orders_count': 0,
                 'bookings_count': Booking.query.filter_by(technician_id=user.id).count(),
                 'jobs_finished': Booking.query.filter(Booking.technician_id == user.id,
                                                       Booking.status.in_(FINISHED_STATUSES)).count(),
                 'rating': rating, 'rating_count': rating_count, 'total_spent': 0.0}
        recent_bookings = Booking.query.filter_by(technician_id=user.id).order_by(Booking.created_at.desc()).limit(5).all()
    else:
        stats = {'orders_count': 0, 'bookings_count': 0, 'total_spent': 0.0}

    return {
        'key': user.key,
        'id': user.id,
        'username': getattr(user, 'username', None),
        'full_name': user.full_name,
        'email': user.email,
        'phone': user.phone,
        'address': getattr(user, 'address', None),
        'city': getattr(user, 'city', None),
        'province': getattr(user, 'province', None),
        'postal_code': getattr(user, 'postal_code', None),
        'birth_date': user.birth_date.strftime('%Y-%m-%d') if getattr(user, 'birth_date', None) else None,
        'role': user.role,
        'is_active': user.is_active,
        'id_type': user.id_type if user.role == 'technician' else None,
        'id_verified': user.id_verified if user.role == 'technician' else None,
        'id_verified_at': user.id_verified_at.strftime('%Y-%m-%d %H:%M:%S')
                          if user.role == 'technician' and user.id_verified_at else None,
        'created_at': user.created_at.strftime('%Y-%m-%d %H:%M:%S') if user.created_at else None,
        'updated_at': user.updated_at.strftime('%Y-%m-%d %H:%M:%S') if user.updated_at else None,
        **presence,
        'stats': stats,
        'recent_orders': [{
            'order_number': o.order_number,
            'total_amount': float(o.total_amount),
            'status': o.status,
            'created_at': o.created_at.strftime('%Y-%m-%d %H:%M')
        } for o in recent_orders],
        'recent_bookings': [{
            'booking_number': b.booking_number,
            'device_type': b.device_type,
            'status': b.status,
            'booking_date': b.booking_date.strftime('%Y-%m-%d') if b.booking_date else None
        } for b in recent_bookings]
    }

def _admin_target(role, user_id):
    """The account an admin action targets, or a 404."""
    account = get_account(role, user_id)
    if not account:
        abort(404)
    return account

def _is_me(account):
    return session.get('role') == account.role and session.get('user_id') == account.id

def _next_tech_id():
    """Next free TECH-#### across accounts and the employee roster."""
    taken = [t.username for t in Technician.query.filter(Technician.username.like('TECH-%')).all()]
    taken += [e.tech_id for e in TechnicianEmployee.query.filter(TechnicianEmployee.tech_id.like('TECH-%')).all()]
    nums = [int(x[5:]) for x in taken if x[5:].isdigit()]
    return f"TECH-{(max(nums) + 1 if nums else 1):04d}"

@app.route('/admin/users')
@admin_required
def admin_users():
    users = all_accounts()
    users_json = [build_admin_user_summary(u) for u in users]
    return render_template('admin/users_management.html', users=users, users_json=users_json,
                           current_admin_key=f"admin-{session.get('user_id')}")

@app.route('/api/admin/users')
@limiter.exempt
@admin_required
def api_admin_users():
    """Polled by the User Management page to refresh online status and
    'time ago' text without a page reload."""
    return jsonify({'users': [build_admin_user_summary(u) for u in all_accounts()]})

@app.route('/api/admin/users/<role>/<int:user_id>')
@admin_required
def api_admin_user_detail(role, user_id):
    return jsonify({'user': build_admin_user_detail(_admin_target(role, user_id))})

@app.route('/api/admin/users', methods=['POST'])
@admin_required
def api_admin_create_user():
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    email = (data.get('email') or '').strip().lower()
    password = data.get('password') or ''
    full_name = (data.get('full_name') or '').strip()
    phone = (data.get('phone') or '').strip()
    role = (data.get('role') or 'customer').strip()

    if role not in ACCOUNT_MODELS:
        return jsonify({'success': False, 'message': 'Invalid role.'}), 400
    model = ACCOUNT_MODELS[role]
    if role == 'technician':
        username = _next_tech_id()
    elif not username:
        username = email.split('@')[0] if email else ''

    missing = [label for label, value in [
        ('username', username), ('email', email), ('password', password), ('full name', full_name)
    ] if not value]
    if missing:
        return jsonify({'success': False, 'message': f"Please fill in: {', '.join(missing)}."}), 400

    if len(password) < 6:
        return jsonify({'success': False, 'message': 'Password must be at least 6 characters.'}), 400

    if model.query.filter_by(username=username).first():
        return jsonify({'success': False, 'message': 'That username is already taken.'}), 400

    if email_in_use(email):
        return jsonify({'success': False, 'message': 'That email is already registered.'}), 400

    user = model(username=username, email=email, full_name=full_name, phone=phone or None, is_active=True)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()

    log_activity(session.get('user_id'), 'user_create', f'Created {role} account: {full_name} ({email})')

    return jsonify({'success': True, 'message': f'{full_name} was added.', 'user': build_admin_user_summary(user)})

@app.route('/api/admin/users/<role>/<int:user_id>/verify-id', methods=['POST'])
@admin_required
def api_admin_verify_technician_id(role, user_id):
    """Records identity-verification for a technician account. The ID
    number is stored so the shop has a real audit record on file (the
    same way any employer keeps a copy of a hired worker's ID), but it is
    never returned by any other endpoint in this app - only this route
    accepts it, and no GET endpoint anywhere serializes id_number back
    out. Every other view of a technician only ever sees the boolean
    id_verified flag."""
    user = _admin_target(role, user_id)
    if user.role != 'technician':
        return jsonify({'success': False, 'message': 'Identity verification only applies to technician accounts.'}), 400

    data = request.get_json(silent=True) or {}
    id_type = (data.get('id_type') or '').strip()
    id_number = (data.get('id_number') or '').strip()

    if not id_type or not id_number:
        return jsonify({'success': False, 'message': 'Please provide both an ID type and ID number.'}), 400
    if not re.fullmatch(r'[A-Za-z0-9\- ]{4,50}', id_number):
        return jsonify({'success': False, 'message': 'ID number looks invalid - letters, numbers, spaces, and dashes only.'}), 400

    from services.technician_service import decide_verification
    user.id_type = id_type
    user.id_number = id_number
    # Checked in person, so no uploaded document is needed here.
    ok, message = decide_verification(user, 'approve', current_account(), require_document=False)
    if not ok:
        db.session.rollback()
        return jsonify({'success': False, 'message': message}), 400

    log_activity(session.get('user_id'), 'technician_verify', f'Verified identity for technician: {user.full_name} ({id_type})')
    return jsonify({'success': True, 'message': f"{user.full_name}'s identity has been verified."})

@app.route('/api/admin/users/<role>/<int:user_id>/verify-id', methods=['DELETE'])
@admin_required
def api_admin_revoke_technician_verification(role, user_id):
    """Lets an admin revoke a verification (e.g. an ID turned out to be
    fraudulent, or expired) without deleting the account outright."""
    user = _admin_target(role, user_id)
    if user.role != 'technician':
        return jsonify({'success': False, 'message': 'Only technicians have ID verification.'}), 400
    from services.technician_service import decide_verification
    ok, message = decide_verification(user, 'suspend', current_account(),
                                      'Verification revoked by an administrator in User Management.')
    if not ok:
        return jsonify({'success': False, 'message': message}), 400
    log_activity(session.get('user_id'), 'technician_verify_revoke', f'Revoked identity verification for: {user.full_name}')
    return jsonify({'success': True, 'message': f"{user.full_name}'s verification has been revoked."})

ROLE_CHANGE_MESSAGE = ("Customers, technicians and admins are separate accounts, so an account's type "
                       "can't be changed. Create a new account of the other type instead.")

@app.route('/api/admin/users/<role>/<int:user_id>', methods=['PUT'])
@admin_required
def api_admin_update_user(role, user_id):
    user = _admin_target(role, user_id)
    data = request.get_json(silent=True) or {}

    full_name = (data.get('full_name') or '').strip()
    email = (data.get('email') or '').strip().lower()
    phone = (data.get('phone') or '').strip()
    address = (data.get('address') or '').strip()
    city = (data.get('city') or '').strip()
    province = (data.get('province') or '').strip()
    postal_code = (data.get('postal_code') or '').strip()
    new_role = (data.get('role') or user.role).strip()

    if not full_name or not email:
        return jsonify({'success': False, 'message': 'Full name and email are required.'}), 400
    if new_role != user.role:
        return jsonify({'success': False, 'message': ROLE_CHANGE_MESSAGE}), 400
    if email_in_use(email, exclude=user):
        return jsonify({'success': False, 'message': 'That email is already used by another account.'}), 400

    user.full_name = full_name
    user.email = email
    user.phone = phone or None
    columns = user.__table__.columns
    for field, value in (('address', address), ('city', city), ('province', province), ('postal_code', postal_code)):
        if field in columns:
            setattr(user, field, value or None)
    db.session.commit()

    log_activity(session.get('user_id'), 'user_update', f'Updated {user.role} account: {user.full_name} ({user.key})')

    return jsonify({'success': True, 'message': 'User updated.', 'user': build_admin_user_summary(user)})

@app.route('/api/admin/users/<role>/<int:user_id>/reset-password', methods=['POST'])
@admin_required
def api_admin_reset_password(role, user_id):
    """Give a user a one-time temporary password (shown to the admin once).
    Used when a customer contacts the shop because they forgot theirs."""
    user = _admin_target(role, user_id)
    if _is_me(user):
        return jsonify({'success': False, 'message': 'Change your own password from your profile.'}), 400
    temp = 'Temp-' + secrets.token_urlsafe(8)
    user.set_password(temp)
    db.session.commit()
    log_activity(session.get('user_id'), 'password_reset', f'Reset password for {user.full_name} ({user.key})')
    create_notification(user.id, 'Password Reset',
                        'An administrator reset your password. Sign in with the temporary password '
                        'they gave you, then change it in your profile.', 'warning', role=user.role)
    return jsonify({'success': True, 'temporary_password': temp,
                    'message': f"Temporary password created for {user.full_name}."})

@app.route('/api/admin/users/<role>/<int:user_id>/status', methods=['POST'])
@admin_required
def api_admin_toggle_user_status(role, user_id):
    user = _admin_target(role, user_id)
    if _is_me(user):
        return jsonify({'success': False, 'message': "You can't deactivate your own account while logged in."}), 400

    data = request.get_json(silent=True) or {}

    if user.role == 'admin' and user.is_active and Admin.query.filter_by(is_active=True).count() <= 1:
        return jsonify({'success': False, 'message': 'Cannot deactivate the last active admin account.'}), 400

    if 'is_active' in data:
        user.is_active = bool(data['is_active'])
    else:
        user.is_active = not user.is_active
    db.session.commit()

    log_activity(session.get('user_id'), 'user_status_change',
                 f'{"Activated" if user.is_active else "Deactivated"} {user.role}: {user.full_name} ({user.key})')

    return jsonify({'success': True, 'is_active': user.is_active})

@app.route('/api/admin/users/<role>/<int:user_id>/role', methods=['POST'])
@admin_required
def api_admin_update_role(role, user_id):
    """Account types are separate tables now; a role can't be changed in place."""
    _admin_target(role, user_id)
    return jsonify({'success': False, 'message': ROLE_CHANGE_MESSAGE}), 400

@app.route('/api/admin/users/<role>/<int:user_id>', methods=['DELETE'])
@admin_required
def api_admin_delete_user(role, user_id):
    user = _admin_target(role, user_id)
    if _is_me(user):
        return jsonify({'success': False, 'message': "You can't delete your own account while logged in."}), 400

    if user.role == 'admin' and Admin.query.count() <= 1:
        return jsonify({'success': False, 'message': 'Cannot delete the last remaining admin account.'}), 400

    if _account_has_history(user):
        return jsonify({
            'success': False,
            'message': 'This account has bookings, orders, jobs or payments on record and cannot be deleted. '
                       'Deactivate the account instead to preserve that history.'
        }), 400

    try:
        full_name, key = user.full_name, user.key
        _delete_account_private_rows(user)
        _delete_account_messages(user)
        db.session.delete(user)
        db.session.commit()

        log_activity(session.get('user_id'), 'user_delete', f'Deleted account: {full_name} ({key})')

        return jsonify({'success': True, 'message': f'{full_name} has been deleted.'})
    except Exception:
        db.session.rollback()
        app.logger.exception('Deleting %s-%s failed', role, user_id)
        return jsonify({'success': False, 'message': 'Could not delete user due to a database error.'}), 500

@app.route('/api/booking/<int:booking_id>')
@login_required
def api_booking_detail(booking_id):
    """Customer-facing booking detail - powers the 'View Details' button on
    the various booking-status pages (pending/in-progress/completed/etc).
    Ownership is checked below so one customer can never view another's
    booking just by guessing an ID."""
    booking = Booking.query.get_or_404(booking_id)
    if booking.user_id != session.get('user_id'):
        return jsonify({'success': False, 'message': 'Not authorized to view this booking.'}), 403

    service = booking.service
    txn = booking.transaction
    tech = booking.technician
    status_note = None
    if booking.status == 'cancelled':
        from models.technician_models import JobLog
        last = JobLog.query.filter_by(booking_id=booking.id, action='status')\
            .order_by(JobLog.id.desc()).first()
        status_note = last.text if last else None

    return jsonify({
        'id': booking.id,
        'booking_number': booking.booking_number,
        'status': booking.status,
        'status_note': status_note,
        'device_type': booking.device_type,
        'device_brand': booking.device_brand,
        'device_model': booking.device_model,
        'description': booking.description,
        'address': booking.address,
        'latitude': float(booking.latitude) if booking.latitude is not None else None,
        'longitude': float(booking.longitude) if booking.longitude is not None else None,
        'is_in_shop': booking.is_in_shop,
        'booking_date': booking.booking_date.strftime('%b %d, %Y') if booking.booking_date else None,
        'booking_time': booking.booking_time.strftime('%I:%M %p') if booking.booking_time else None,
        'service': {
            'name': service.name if service else 'N/A',
            'price': float(service.price) if service else 0,
        },
        'technician': {
            'full_name': tech.full_name,
            'phone': tech.phone,
            # Customers see ONLY a verified/unverified badge - never the ID
            # type or the ID number itself. That distinction (shown to
            # admin, hidden from customers) is the actual privacy boundary
            # this feature is built around.
            'id_verified': tech.id_verified,
        } if tech else None,
        'payment': {
            'method': txn.payment_method,
            'status': txn.payment_status,
        } if txn else None,
    })

ADMIN_PAGE_SIZE = 25

def paginate(query, page, per_page=ADMIN_PAGE_SIZE):
    """(items, pager) for one page of an ordered query. Out-of-range pages are
    clamped, so a stale link never shows an empty page."""
    total = query.order_by(None).count()
    pages = max(1, -(-total // per_page))
    page = min(max(page or 1, 1), pages)
    items = query.limit(per_page).offset((page - 1) * per_page).all()
    first = (page - 1) * per_page + 1 if total else 0
    return items, {'page': page, 'pages': pages, 'total': total,
                   'first': first, 'last': first + len(items) - 1 if items else 0}

def _list_filters(allowed_statuses):
    status = request.args.get('status', 'all')
    if status not in allowed_statuses:
        status = 'all'
    q = (request.args.get('q') or '').strip()[:100]
    return status, q, request.args.get('page', 1, type=int)

@app.route('/admin/requests')
@admin_required
def admin_requests():
    status, q, page = _list_filters(STATUS_LABELS)
    query = Booking.query
    if status != 'all':
        query = query.filter(Booking.status == status)
    if q:
        like = f'%{q}%'
        query = query.join(Customer, Booking.customer_id == Customer.id)\
            .join(Service, Booking.service_id == Service.id)\
            .filter(or_(Booking.booking_number.ilike(like), Customer.full_name.ilike(like),
                        Service.name.ilike(like)))
    bookings, pager = paginate(query.order_by(Booking.created_at.desc(), Booking.id.desc()), page)
    counts = dict(db.session.query(Booking.status, func.count(Booking.id)).group_by(Booking.status).all())
    stats = {'total': sum(counts.values()), 'pending': counts.get('pending', 0),
             'cancelled': counts.get('cancelled', 0)}
    stats['approved'] = stats['total'] - stats['pending'] - stats['cancelled']
    technicians = Technician.query.order_by(Technician.full_name).all()
    return render_template('admin/request_management.html', bookings=bookings, technicians=technicians,
                           pager=pager, stats=stats, status=status, q=q)

@app.route('/admin/requests/<int:booking_id>/status', methods=['POST'])
@admin_required
def admin_request_status(booking_id):
    from models.technician_models import JobLog
    booking = Booking.query.get_or_404(booking_id)
    new_status = request.form.get('status')
    reason = request.form.get('reason', '')
    technician_id = request.form.get('technician_id', type=int)
    now = datetime.utcnow()
    stamp = now.strftime('%Y-%m-%d %H:%M:%S')
    admin_name = session.get('username', 'Admin')

    if new_status not in ('confirmed', 'cancelled'):
        flash('Repair progress is updated by the assigned technician.', 'warning')
        return redirect(url_for('admin_requests'))

    if new_status == 'confirmed':
        if booking.status != 'pending':
            flash('Only pending requests can be approved.', 'danger')
            return redirect(url_for('admin_requests'))
        fee_txn = booking_fee_transaction(booking)
        if fee_txn and fee_txn.payment_status != 'confirmed':
            flash(f'Confirm the booking fee of {booking.booking_number} under Payments first '
                  '(check the screenshot against the shop account).', 'danger')
            return redirect(url_for('admin_requests'))
        tech = Technician.query.filter_by(id=technician_id, is_active=True).first() if technician_id else None
        if not tech:
            flash('Please select a technician before approving.', 'danger')
            return redirect(url_for('admin_requests'))
        if not tech.can_take_jobs:
            flash(f'{tech.full_name} cannot take jobs ({tech.verification_label}). '
                  'Only verified technicians can be assigned.', 'danger')
            return redirect(url_for('admin_requests'))
        booking.technician_id = tech.id
        booking.assigned_at = now
        db.session.add(JobLog(booking_id=booking.id, at=stamp, by_name=admin_name,
                              action='assign', text=f'Approved and assigned to {tech.full_name}.'))
        booking.status = 'confirmed'
        booking.updated_at = now
        db.session.commit()
        create_notification(booking.user_id, 'Booking Approved - Technician Assigned',
            f'Your booking #{booking.booking_number} has been approved!\n\n'
            f'Assigned Technician: {tech.full_name} (Verified ✓)\n'
            f'Contact: {tech.phone or "Available through Messages"}', 'success', role='customer')
        create_notification(tech.id, 'New Job Assigned',
            f'{booking.booking_number} - {booking.service.name} on '
            f'{booking.booking_date.strftime("%b %d")} at {booking.booking_time.strftime("%I:%M %p")}.', 'info', role='technician')
        flash('Request approved and technician notified.', 'success')
    else:
        if booking.status in FINISHED_STATUSES or booking.status == 'cancelled':
            flash('This booking can no longer be rejected.', 'danger')
            return redirect(url_for('admin_requests'))
        booking.status = 'cancelled'
        booking.updated_at = now
        db.session.add(JobLog(booking_id=booking.id, at=stamp, by_name=admin_name,
                              action='status', text=f'Rejected by admin. {reason}'.strip()))
        refund_check = settle_cancelled_booking(booking)
        db.session.commit()
        notify_refund_check(booking, refund_check)
        msg = f'Your booking #{booking.booking_number} has been rejected.'
        if reason:
            msg += f'\n\nReason: {reason}'
        create_notification(booking.user_id, 'Booking Rejected', msg, 'error', role='customer')
        if booking.technician_id:
            create_notification(booking.technician_id, 'Job Cancelled',
                                f'{booking.booking_number} was cancelled by an admin.', 'warning', role='technician')
        flash('Request rejected.', 'warning')
    return redirect(url_for('admin_requests'))

REASSIGNABLE_STATUSES = ('confirmed', 'diagnosis_pending', 'in_progress', 'on_hold')

@app.route('/admin/technician-verification')
@admin_required
def admin_tech_verification():
    """Technician registrations by verification status; waiting ones first."""
    status = request.args.get('status', 'pending')
    if status != 'all' and status not in TECH_VERIFICATION_STATUSES:
        status = 'pending'
    q = (request.args.get('q') or '').strip()[:100]
    query = Technician.query
    if status != 'all':
        query = query.filter(Technician.verification_status == status)
    if q:
        like = f'%{q}%'
        query = query.filter(or_(Technician.full_name.ilike(like), Technician.username.ilike(like),
                                 Technician.email.ilike(like)))
    submitted = Technician.verification_submitted_at
    # Waiting registrations: oldest first. Everything else: most recent first.
    order = submitted.asc() if status == 'pending' else submitted.desc()
    techs, pager = paginate(query.order_by(submitted.is_(None), order, Technician.id.desc()),
                            request.args.get('page', 1, type=int))
    counts = dict(db.session.query(Technician.verification_status, func.count(Technician.id))
                  .group_by(Technician.verification_status).all())
    from services import profile_photo_rule
    photo_overdue = profile_photo_rule.overdue_query().order_by(Technician.photo_notice_at).limit(20).all()
    return render_template('admin/technician_verification.html', techs=techs, pager=pager, counts=counts,
                           status=status, q=q, statuses=TECH_VERIFICATION_STATUSES,
                           photo_overdue=photo_overdue, photo_rule=profile_photo_rule)

@app.route('/admin/technician-verification/<int:tech_id>')
@admin_required
def admin_tech_verification_detail(tech_id):
    """One technician's submitted details, ID document, decision buttons and history."""
    from services.technician_service import DECISIONS, id_document_path
    tech = Technician.query.get_or_404(tech_id)
    has_document = bool(id_document_path(tech))
    actions = [a for a, d in DECISIONS.items() if tech.verification_status in d[1]
               and (a != 'approve' or has_document)]
    age = None
    if tech.birth_date:
        today = datetime.utcnow().date()
        age = today.year - tech.birth_date.year - ((today.month, today.day) < (tech.birth_date.month, tech.birth_date.day))
    open_jobs = Booking.query.filter(Booking.technician_id == tech.id,
                                     Booking.status.in_(REASSIGNABLE_STATUSES)).count()
    from services import profile_photo_rule
    return render_template('admin/technician_verification_detail.html', tech=tech, actions=actions,
                           has_document=has_document, age=age, open_jobs=open_jobs,
                           statuses=TECH_VERIFICATION_STATUSES, photo_rule=profile_photo_rule)

@app.route('/admin/technician-verification/<int:tech_id>/document')
@admin_required
def admin_tech_verification_document(tech_id):
    """The technician's ID document (?side=back for the back). Admins only; every view is logged."""
    from services.technician_service import send_id_document
    tech = Technician.query.get_or_404(tech_id)
    side = 'back' if request.args.get('side') == 'back' else 'front'
    resp = send_id_document(tech, side)
    log_activity(session.get('user_id'), 'id_document_view', f'Viewed the ID document ({side}) of {tech.username}')
    return resp

@app.route('/admin/technician-roster/<int:record_id>/id/<side>')
@admin_required
def admin_tech_roster_id_photo(record_id, side):
    """A photo of the valid ID the admin recorded when hiring. Admins only; every view is logged."""
    from services.technician_service import send_id_file
    record = TechnicianEmployee.query.get_or_404(record_id)
    if side not in ('front', 'back'):
        abort(404)
    resp = send_id_file(getattr(record, f'id_{side}_file'), getattr(record, f'id_{side}_mime'), f'id-{side}')
    log_activity(session.get('user_id'), 'id_document_view', f'Viewed the roster ID photo ({side}) of {record.tech_id}')
    return resp

def _roster_page(form=None, errors=None, edit=None, status_code=200):
    from services.technician_service import ID_TYPES, IDS_WITH_BACK
    status = request.args.get('status', 'all')
    if status not in ('all', 'waiting', 'registered'):
        status = 'all'
    q = (request.args.get('q') or '').strip()[:100]
    query = TechnicianEmployee.query
    if status == 'waiting':
        query = query.filter(TechnicianEmployee.technician_id.is_(None))
    elif status == 'registered':
        query = query.filter(TechnicianEmployee.technician_id.isnot(None))
    if q:
        like = f'%{q}%'
        query = query.filter(or_(TechnicianEmployee.tech_id.ilike(like), TechnicianEmployee.full_name.ilike(like)))
    records, pager = paginate(query.order_by(TechnicianEmployee.tech_id), request.args.get('page', 1, type=int))
    total = TechnicianEmployee.query.count()
    registered = TechnicianEmployee.query.filter(TechnicianEmployee.technician_id.isnot(None)).count()
    return render_template('admin/technician_roster.html', records=records, pager=pager, q=q, status=status,
                           id_types=ID_TYPES, ids_with_back=IDS_WITH_BACK, next_id=_next_tech_id(), edit=edit, form=form or {},
                           errors=errors or {}, stats={'total': total, 'registered': registered,
                                                       'waiting': total - registered}), status_code

@app.route('/admin/technician-roster')
@admin_required
def admin_tech_roster():
    """Hired technicians, recorded by an admin. Only these Tech IDs can register,
    and only with an ID whose details match the record."""
    edit = db.session.get(TechnicianEmployee, request.args.get('edit', type=int)) if request.args.get('edit') else None
    return _roster_page(edit=edit)

@app.route('/admin/technician-roster', methods=['POST'])
@app.route('/admin/technician-roster/<int:record_id>', methods=['POST'])
@admin_required
def admin_tech_roster_save(record_id=None):
    from services.technician_service import save_employee
    record = TechnicianEmployee.query.get_or_404(record_id) if record_id else None
    ok, result = save_employee(request.form, current_account().full_name, record, request.files)
    if not ok:
        return _roster_page(form=request.form, errors=result, edit=record, status_code=400)
    log_activity(session.get('user_id'), 'technician_roster_save',
                 f'{"Updated" if record else "Added"} employee record {result.tech_id}')
    flash(f'{result.tech_id} {"updated" if record else "added"}. '
          + ('' if result.technician_id else 'Give this Tech ID to the technician so they can register.'), 'success')
    return redirect(url_for('admin_tech_roster'))

@app.route('/admin/technician-roster/read-id', methods=['POST'])
@admin_required
@limiter.limit('30 per minute')
def admin_tech_roster_read_id():
    """Roster: pick the name, birth date, ID type and number out of the text the admin's
    browser read off a valid ID (services/id_card_reader.py). Only text arrives here, never the photo."""
    from services import id_card_reader
    data = request.get_json(silent=True) or {}
    text = str(data.get('text') or '')[:6000]
    if not text.strip():
        return jsonify({'success': False, 'message': 'No text was read from the ID.'}), 422
    confident = str(data['confident_text'])[:6000] if data.get('confident_text') else None
    return jsonify({'success': True, 'fields': id_card_reader.read(text, data.get('id_type') or None, confident)})

@app.route('/admin/technician-roster/<int:record_id>/delete', methods=['POST'])
@admin_required
def admin_tech_roster_delete(record_id):
    record = TechnicianEmployee.query.get_or_404(record_id)
    if record.technician_id:
        flash(f'{record.tech_id} has already registered, so its record stays. '
              'Deactivate the account in User Management instead.', 'danger')
        return redirect(url_for('admin_tech_roster'))
    tech_id = record.tech_id
    db.session.delete(record)
    db.session.commit()
    log_activity(session.get('user_id'), 'technician_roster_delete', f'Removed employee record {tech_id}')
    flash(f'{tech_id} removed.', 'success')
    return redirect(url_for('admin_tech_roster'))

TECH_DECISION_LOG = {'approve': 'Approved', 'reject': 'Rejected', 'correction': 'Requested a correction from',
                     'suspend': 'Suspended'}

@app.route('/admin/technician-verification/<int:tech_id>/decide', methods=['POST'])
@admin_required
def admin_tech_verification_decide(tech_id):
    """Approve / reject / request a correction / suspend. Reason required except to approve."""
    from services.technician_service import decide_verification
    tech = Technician.query.get_or_404(tech_id)
    action = request.form.get('action', '')
    ok, message = decide_verification(tech, action, current_account(), request.form.get('reason', ''),
                                      expected=request.form.get('expected') or None)
    if ok:
        log_activity(session.get('user_id'), f'technician_verification_{action}',
                     f'{TECH_DECISION_LOG[action]} technician {tech.username}')
        from services import profile_photo_rule
        if action == 'approve' and profile_photo_rule.applies(tech):
            profile_photo_rule.send_notice(tech)     # verified without a photo: 2 days to add one
            message += (' They have been told to add a profile photo of themselves within '
                        f'{profile_photo_rule.DAYS} days.')
    flash(message, 'success' if ok else 'danger')
    return redirect(url_for('admin_tech_verification_detail', tech_id=tech.id))

@app.route('/admin/technician-verification/<int:tech_id>/photo-notice', methods=['POST'])
@admin_required
def admin_tech_photo_notice(tech_id):
    """Send a verified technician another 2-day notice to add a profile photo of themselves."""
    from services import profile_photo_rule
    tech = Technician.query.get_or_404(tech_id)
    if not profile_photo_rule.applies(tech):
        flash(f'{tech.full_name} already has a profile photo.' if tech.avatar_file
              else 'Only verified technicians are sent this notice.', 'danger')
        return redirect(url_for('admin_tech_verification_detail', tech_id=tech.id))
    profile_photo_rule.send_notice(tech, reminder=True)
    log_activity(session.get('user_id'), 'technician_photo_notice',
                 f'Sent profile photo notice #{tech.photo_notice_count} to {tech.username}')
    flash(f'Another notice was sent. {tech.full_name} has until {profile_photo_rule.due_text(tech)} '
          'to add a profile photo.', 'success')
    return redirect(url_for('admin_tech_verification_detail', tech_id=tech.id))

@app.route('/admin/requests/<int:booking_id>/assign', methods=['POST'])
@admin_required
def admin_request_reassign(booking_id):
    """Move an approved, unfinished job to another verified technician."""
    from models.technician_models import JobLog, ApprovalRequest
    booking = Booking.query.get_or_404(booking_id)
    if booking.status not in REASSIGNABLE_STATUSES:
        flash('Only approved jobs that are not finished or cancelled can be reassigned.', 'danger')
        return redirect(url_for('admin_requests'))
    tech = Technician.query.filter_by(id=request.form.get('technician_id', type=int), is_active=True).first()
    if not tech:
        flash('Please choose an active technician.', 'danger')
        return redirect(url_for('admin_requests'))
    if not tech.can_take_jobs:
        flash(f'{tech.full_name} cannot take jobs ({tech.verification_label}). '
              'Only verified technicians can be assigned.', 'danger')
        return redirect(url_for('admin_requests'))
    if tech.id == booking.technician_id:
        flash(f'{booking.booking_number} is already assigned to {tech.full_name}.', 'info')
        return redirect(url_for('admin_requests'))

    previous = booking.technician
    reason = (request.form.get('reason') or '').strip()[:300]
    now = datetime.utcnow()
    booking.technician_id = tech.id
    booking.assigned_at = now
    booking.updated_at = now
    # Answers to open extra-work requests should reach the technician now doing the job.
    ApprovalRequest.query.filter_by(booking_id=booking.id, status='pending').update(
        {'technician_id': tech.id}, synchronize_session=False)
    db.session.add(JobLog(booking_id=booking.id, at=now.strftime('%Y-%m-%d %H:%M:%S'),
                          by_name=session.get('username', 'Admin'), action='assign',
                          text=(f'Reassigned from {previous.full_name} to {tech.full_name}.' if previous
                                else f'Assigned to {tech.full_name}.') + (f' Reason: {reason}' if reason else '')))
    db.session.commit()

    create_notification(tech.id, 'Job Assigned to You',
                        f'{booking.booking_number} - {booking.service.name} is now yours '
                        f'(status: {STATUS_LABELS.get(booking.status, booking.status)}).', 'info', role='technician')
    if previous:
        create_notification(previous.id, 'Job Reassigned',
                            f'{booking.booking_number} was reassigned to another technician.', 'warning',
                            role='technician')
    create_notification(booking.customer_id, 'New Technician Assigned',
                        f'{tech.full_name} (verified) is now handling booking {booking.booking_number}.', 'info',
                        role='customer')
    log_activity(session.get('user_id'), 'booking_reassign',
                 f'{booking.booking_number}: {previous.full_name if previous else "-"} -> {tech.full_name}')
    flash(f'{booking.booking_number} reassigned to {tech.full_name}.', 'success')
    return redirect(url_for('admin_requests'))

@app.route('/api/admin/booking/<int:booking_id>')
@admin_required
def api_admin_booking_detail(booking_id):
    booking = Booking.query.get_or_404(booking_id)
    user = booking.user
    service = booking.service
    txn = booking.transaction
    tech = booking.technician

    return jsonify({
        'id': booking.id,
        'booking_number': booking.booking_number,
        'status': booking.status,
        'device_type': booking.device_type,
        'device_brand': booking.device_brand,
        'device_model': booking.device_model,
        'description': booking.description,
        'address': booking.address,
        'latitude': float(booking.latitude) if booking.latitude is not None else None,
        'longitude': float(booking.longitude) if booking.longitude is not None else None,
        'is_in_shop': booking.is_in_shop,
        'booking_date': booking.booking_date.strftime('%b %d, %Y') if booking.booking_date else None,
        'booking_time': booking.booking_time.strftime('%I:%M %p') if booking.booking_time else None,
        'created_at': booking.created_at.strftime('%b %d, %Y at %I:%M %p') if booking.created_at else None,
        'customer': {
            'full_name': user.full_name if user else 'Unknown',
            'email': user.email if user else None,
            'phone': user.phone if user else None,
            'address': user.address if user else None,
        },
        'service': {
            'name': service.name if service else 'N/A',
            'price': float(service.price) if service else 0,
            'service_fee': float(service.service_fee or 0) if service else 0,
            'estimated_hours': service.estimated_hours if service else None,
            'description': service.description if service else None,
        },
        'customer_received_at': booking.customer_received_at.strftime('%b %d, %Y at %I:%M %p')
                                if booking.customer_received_at else None,
        'intake': _admin_intake(booking),
        'technician': {
            'full_name': tech.full_name,
            'phone': tech.phone,
            'id_type': tech.id_type,
            'id_verified': tech.id_verified,
            # Deliberately no id_number here - even in this admin-only view,
            # the raw document number stays out of general API responses.
            # An admin who needs to audit the actual number uses the
            # dedicated verification action in User Management, which is
            # logged separately, rather than it showing up incidentally
            # every time someone opens a booking's details.
            'assigned_at': booking.assigned_at.strftime('%b %d, %Y at %I:%M %p') if booking.assigned_at else None,
        } if tech else None,
        'transaction': {
            'transaction_number': txn.transaction_number,
            'amount': float(txn.amount),
            'payment_method': txn.payment_method,
            'payment_status': txn.payment_status,
            'gcash_reference': txn.gcash_reference,
        } if txn else None
    })

def _admin_intake(booking):
    """The device intake record and its photo record, for the admin's booking details."""
    from models.technician_models import IntakeRecord
    from blueprints.technician_api import intake_files
    r = IntakeRecord.query.filter_by(booking_id=booking.id).first()
    if not r:
        return None
    return {'recorded_at': r.recorded_at, 'device_type': r.device_type, 'device_model': r.device_model,
            'condition': (r.condition or '').title(), 'condition_notes': r.condition_notes,
            'photos_note': r.photos_note,
            'photos': [{'url': url_for('admin_upload_file', upload_id=f.id), 'caption': f.caption,
                        'name': f.original_name} for f in intake_files(booking.id) if f.owner_id == r.id]}

ORDER_TRANSITIONS = {  # current status -> statuses an admin may move it to
    'pending': ('processing', 'cancelled'),
    'processing': ('out_for_delivery', 'completed', 'cancelled'),
    'out_for_delivery': ('completed', 'cancelled'),
}

@app.route('/admin/orders')
@admin_required
def admin_orders():
    status_filter = request.args.get('status', 'all')
    q = Order.query
    if status_filter != 'all':
        q = q.filter_by(status=status_filter)
    orders = q.order_by(Order.created_at.desc()).all()
    counts = dict(db.session.query(Order.status, func.count(Order.id)).group_by(Order.status).all())
    riders = DeliveryRider.query.order_by(DeliveryRider.is_active.desc(), DeliveryRider.name).all()
    etas = {o.id: delivery_estimate(_address_point(o), o) for o in orders if o.status in ACTIVE_ORDER_STATUSES}
    return render_template('admin/orders.html', orders=orders, counts=counts,
                           status_filter=status_filter, transitions=ORDER_TRANSITIONS,
                           riders=riders, etas=etas, shop=shop_location())

@app.route('/admin/orders/<int:order_id>/status', methods=['POST'])
@admin_required
def admin_order_status(order_id):
    order = Order.query.get_or_404(order_id)
    new_status = request.form.get('status')
    if new_status not in ORDER_TRANSITIONS.get(order.status, ()):
        flash(f'An order that is {order.status} cannot be moved to {new_status}.', 'danger')
        return redirect(url_for('admin_orders'))

    rider = None
    if new_status == 'out_for_delivery':
        if order.payment_method in ('gcash', 'paymongo') and order.payment_status != 'confirmed':
            flash(f'{order.order_number} is not paid yet. Wait for the payment (or confirm it under Payments) '
                  f'before sending it out.', 'danger')
            return redirect(url_for('admin_orders', status=request.args.get('filter', 'all')))
        rider = DeliveryRider.query.filter_by(id=request.form.get('rider_id', type=int),
                                              is_active=True, on_duty=True).first()
        if not rider:
            flash('Choose a rider who is on duty to send this order out.', 'danger')
            return redirect(url_for('admin_orders', status=request.args.get('filter', 'all')))

    if new_status == 'cancelled':
        refunds = _cancel_order(order, cancelled_by=_reviewer_label())
        msg = f'Your order #{order.order_number} was cancelled by our team.'
        if refunds:
            msg += ' A refund has been opened; you can follow it in My Orders and on your Transactions page.'
    else:
        order.status = new_status
        order.updated_at = datetime.utcnow()
        if rider:
            order.rider_id = rider.id
            order.dispatched_at = datetime.utcnow()
            eta = delivery_estimate(_address_point(order), order)
            order.eta_from = delivery_eta.to_utc_naive(eta['earliest'])
            order.eta_to = delivery_eta.to_utc_naive(eta['latest'])
        if new_status == 'completed':
            order.delivered_at = datetime.utcnow()
        # Cash on delivery is paid when the order is handed over.
        if new_status == 'completed' and order.payment_method == 'cod':
            order.payment_status = 'confirmed'
            for txn in order.transactions:
                if txn.payment_status == 'pending':
                    txn.payment_status = 'confirmed'
                    txn.updated_at = datetime.utcnow()
        db.session.commit()
        msg = {'processing': f'Your order #{order.order_number} is being prepared.',
               'out_for_delivery': (f'Your order #{order.order_number} is out for delivery with '
                                    f'{rider.name if rider else "our rider"}. Estimated arrival: '
                                    f'{delivery_eta.label_for(order.eta_from, order.eta_to)}.'),
               'completed': f'Your order #{order.order_number} has been delivered.'}[new_status]
    create_notification(order.user_id, 'Order Update', msg, 'warning' if new_status == 'cancelled' else 'info',
                        role='customer')
    log_activity(session.get('user_id'), 'order_status', f'Order {order.order_number} -> {new_status}')
    flash(f'Order {order.order_number} marked {new_status}.', 'success')
    return redirect(url_for('admin_orders', status=request.args.get('filter', 'all')))


@app.route('/admin/riders', methods=['POST'])
@admin_required
def admin_rider_create():
    name = (request.form.get('name') or '').strip()
    phone = (request.form.get('phone') or '').strip()
    if not name or len(name) > 100:
        flash('Rider name is required (100 characters at most).', 'danger')
    elif phone and not re.fullmatch(r'[0-9+()\- ]{7,20}', phone):
        flash('Enter a valid phone number for the rider.', 'danger')
    else:
        db.session.add(DeliveryRider(name=name, phone=phone or None, is_active=True, on_duty=True))
        db.session.commit()
        log_activity(session.get('user_id'), 'rider_create', f'Added delivery rider {name}')
        flash(f'{name} added and on duty.', 'success')
    return redirect(url_for('admin_orders'))

@app.route('/admin/riders/<int:rider_id>/<action>', methods=['POST'])
@admin_required
def admin_rider_update(rider_id, action):
    rider = DeliveryRider.query.get_or_404(rider_id)
    if action == 'duty' and rider.is_active:
        rider.on_duty = not rider.on_duty
        done = 'is on duty' if rider.on_duty else 'is off duty'
    elif action == 'active':
        rider.is_active = not rider.is_active
        rider.on_duty = rider.on_duty and rider.is_active
        done = 'is active again' if rider.is_active else 'was removed from the rider list'
    else:
        abort(404)
    db.session.commit()
    flash(f'{rider.name} {done}.', 'success')
    return redirect(url_for('admin_orders'))

# ==================== ADMIN: PRODUCTS ====================

def _slugify(text):
    return re.sub(r'[^a-z0-9]+', '-', (text or '').lower()).strip('-')[:50]

def _decimal_field(raw, label, minimum=0, maximum=10_000_000):
    """Parse a money field. Returns (value, error)."""
    from decimal import Decimal, InvalidOperation
    try:
        value = Decimal(str(raw).strip()).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return None, f'{label} must be a number.'
    if not minimum <= value <= maximum:
        return None, f'{label} must be between {minimum} and {maximum:,}.'
    return value, None

def _int_field(raw, label, minimum=0, maximum=1_000_000):
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None, f'{label} must be a whole number.'
    if not minimum <= value <= maximum:
        return None, f'{label} must be between {minimum} and {maximum:,}.'
    return value, None

# ---- product photos (Admin > Products), shown in the shop. Stored like the payment QR:
# random name on disk (copied to Supabase Storage when it is set up) and served by the app.
PRODUCT_IMAGE_PREFIX = '/product-images/'
PRODUCT_IMAGE_NAME_RE = re.compile(r'^prod_[0-9a-f]{16}\.(jpg|png|webp)$')
PRODUCT_IMAGE_TYPES = ('image/jpeg', 'image/png', 'image/webp')
app.config.setdefault('PRODUCT_IMAGE_FOLDER', os.path.join(app.instance_path, 'uploads', 'product_images'))

def uploaded_product_image(image_url):
    """The stored file name when this picture was uploaded here (not a link), else ''."""
    url = image_url or ''
    name = url[len(PRODUCT_IMAGE_PREFIX):] if url.startswith(PRODUCT_IMAGE_PREFIX) else ''
    return name if PRODUCT_IMAGE_NAME_RE.match(name) else ''

def save_product_image(upload):
    """Save an uploaded product photo. Returns (image_url, None) or (None, problem)."""
    from services.upload_service import check_file, strip_jpeg_metadata
    if (upload.mimetype or '') not in PRODUCT_IMAGE_TYPES:
        return None, 'The product photo must be a JPG, PNG or WEBP image.'
    ok, checked = check_file(upload, max_bytes=PROOF_MAX_BYTES)
    if not ok:
        return None, checked
    data, mime, ext, _ = checked
    if mime == 'image/jpeg':
        data = strip_jpeg_metadata(data)
    folder = app.config['PRODUCT_IMAGE_FOLDER']
    os.makedirs(folder, exist_ok=True)
    name = f'prod_{secrets.token_hex(8)}{ext}'
    with open(os.path.join(folder, name), 'wb') as fh:
        fh.write(data)
    file_store.saved(os.path.join(folder, name))
    return PRODUCT_IMAGE_PREFIX + name, None

def drop_product_image(image_url):
    """Delete an uploaded product photo that is no longer used (links are left alone)."""
    name = uploaded_product_image(image_url)
    if name:
        file_store.removed(os.path.join(app.config['PRODUCT_IMAGE_FOLDER'], name))

@app.route('/product-images/<name>')
def product_image(name):
    """A product photo. Not private (it is shown in the shop); each upload gets a new
    random name, so browsers may keep it for a day."""
    if not PRODUCT_IMAGE_NAME_RE.match(name):
        abort(404)
    path = os.path.join(app.config['PRODUCT_IMAGE_FOLDER'], name)
    if not file_store.exists(path):
        abort(404)
    resp = send_file(path, max_age=86400)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp

def _product_photo_from_request(data, current=None):
    """Apply the photo part of the product form to `data`: a new upload wins, then
    "Remove the current photo", then a typed image link; with none of these the product
    keeps the picture it has. Returns a problem message or None."""
    upload = request.files.get('image_file')
    if upload and upload.filename:
        url, problem = save_product_image(upload)
        if problem:
            return problem
        data['image_url'] = url
    elif request.form.get('remove_image'):
        data['image_url'] = None
    elif not data.get('image_url'):
        data['image_url'] = current
    return None

app.jinja_env.globals['uploaded_product_image'] = uploaded_product_image

def _product_from_form(form):
    """Validated product fields from a submitted form. Returns (data, error)."""
    name = (form.get('name') or '').strip()
    if not name or len(name) > 100:
        return None, 'Product name is required (max 100 characters).'
    price, err = _decimal_field(form.get('price'), 'Price')
    if err:
        return None, err
    stock, err = _int_field(form.get('stock_quantity'), 'Stock')
    if err:
        return None, err
    image_url = (form.get('image_url') or '').strip()
    if image_url and not (image_url.startswith('https://') or image_url.startswith('/static/')
                          or uploaded_product_image(image_url)):
        return None, 'An image link must start with https:// (or upload a photo instead).'
    sale_price = None
    if (form.get('sale_price') or '').strip():
        sale_price, err = _decimal_field(form.get('sale_price'), 'Sale price', minimum=0.01)
        if err:
            return None, err
        if sale_price >= price:
            return None, 'The sale price must be lower than the regular price (leave it empty for no sale).'
    return {
        'sale_price': sale_price,
        'name': name,
        'description': (form.get('description') or '').strip()[:2000] or None,
        'price': price,
        'category': (form.get('category') or '').strip().lower()[:50] or None,
        'stock_quantity': stock,
        'compatibility': (form.get('compatibility') or '').strip()[:100] or None,
        'image_url': image_url[:255] or None,
    }, None

@app.route('/admin/products')
@admin_required
def admin_products():
    products = Product.query.order_by(Product.is_active.desc(), Product.name).all()
    categories = sorted({p.category for p in products if p.category})
    return render_template('admin/products.html', products=products, categories=categories,
                           low_stock=5)

@app.route('/admin/products', methods=['POST'])
@admin_required
def admin_product_create():
    data, err = _product_from_form(request.form)
    err = err or _product_photo_from_request(data)
    if err:
        flash(err, 'danger')
        return redirect(url_for('admin_products'))
    product = Product(is_active=True, **data)
    db.session.add(product)
    db.session.commit()
    cache.delete('active_products')
    log_activity(session.get('user_id'), 'product_create', f'Added product: {product.name}')
    flash(f'{product.name} added.', 'success')
    return redirect(url_for('admin_products'))

@app.route('/admin/products/<int:product_id>', methods=['POST'])
@admin_required
def admin_product_update(product_id):
    product = Product.query.get_or_404(product_id)
    data, err = _product_from_form(request.form)
    err = err or _product_photo_from_request(data, current=product.image_url)
    if err:
        flash(err, 'danger')
        return redirect(url_for('admin_products'))
    old_image = product.image_url
    for key, value in data.items():
        setattr(product, key, value)
    db.session.commit()
    if old_image != product.image_url:
        drop_product_image(old_image)          # the replaced or removed upload
    cache.delete('active_products')
    log_activity(session.get('user_id'), 'product_update', f'Updated product: {product.name}')
    flash(f'{product.name} updated.', 'success')
    return redirect(url_for('admin_products'))

@app.route('/admin/products/<int:product_id>/toggle', methods=['POST'])
@admin_required
def admin_product_toggle(product_id):
    product = Product.query.get_or_404(product_id)
    product.is_active = not product.is_active
    db.session.commit()
    cache.delete('active_products')
    state = 'listed in the shop' if product.is_active else 'hidden from the shop'
    log_activity(session.get('user_id'), 'product_toggle', f'{product.name} {state}')
    flash(f'{product.name} is now {state}.', 'success')
    return redirect(url_for('admin_products'))

# ==================== ADMIN: SERVICES & CATEGORIES ====================

@app.route('/admin/services')
@admin_required
def admin_services():
    categories = ServiceCategory.query.order_by(ServiceCategory.display_order, ServiceCategory.name).all()
    return render_template('admin/services.html', categories=categories, fee_limit=SERVICE_FEE_LIMIT,
                           fee_min=SERVICE_FEE_MIN, fee_max=SERVICE_FEE_MAX,
                           editing=request.args.get('edit', type=int), booking_fee=int(current_booking_fee()),
                           booking_fee_max=BOOKING_FEE_MAX)

BOOKING_FEE_MAX = 5000      # whole pesos; the same limit as Admin > Settings

@app.route('/admin/services/booking-fee', methods=['POST'])
@admin_required
def admin_booking_fee():
    """Change the booking fee customers pay when they book (whole pesos, 0 turns it off).
    It is the same setting as in Admin > Settings. New bookings use it; bookings already
    made keep the fee they paid."""
    raw = (request.form.get('booking_fee') or '').strip()
    if not raw.isdigit() or int(raw) > BOOKING_FEE_MAX:
        flash(f'Enter the booking fee in whole pesos, from 0 to {BOOKING_FEE_MAX:,}. Use 0 for no booking fee.', 'danger')
        return redirect(url_for('admin_services') + '#bookingFee')
    value = str(int(raw))
    row = SystemSetting.query.filter_by(setting_key='booking_fee').first()
    old = row.value if row else str(DEFAULT_BOOKING_FEE)
    if row:
        row.value = value
        row.updated_at = datetime.utcnow()
    else:
        db.session.add(SystemSetting(setting_key='booking_fee', value=value,
                                     description='Booking fee in pesos, deducted from the final bill'))
    db.session.commit()
    log_activity(session.get('user_id'), 'settings_update', f'Booking fee changed from PHP {old} to PHP {value}')
    flash(f'Booking fee set to ₱{int(value):,}. New bookings pay it; existing bookings keep what they paid.'
          if int(value) else 'Booking fee turned off. New bookings are sent without one.', 'success')
    return redirect(url_for('admin_services') + '#bookingFee')

def _service_from_form(form):
    name = (form.get('name') or '').strip()
    if not name or len(name) > 100:
        return None, 'Service name is required (max 100 characters).'
    category = db.session.get(ServiceCategory, form.get('category_id', type=int) or 0)
    if not category:
        return None, 'Choose a category.'
    price, err = _decimal_field(form.get('price'), 'Starting price', minimum=1)
    if err:
        return None, err
    fee_text = (form.get('service_fee') or '').strip()
    if fee_text == '':
        fee = Decimal(str(suggested_service_fee(price)))     # left blank: the suggested fee
    else:
        fee, err = _decimal_field(fee_text, 'Service fee', minimum=0)
        if err or fee > SERVICE_FEE_LIMIT:
            return None, f'Service fee must be a number from 0 to {SERVICE_FEE_LIMIT:,}. Use 0 for no fee.'
    hours, err = _int_field(form.get('estimated_hours') or 1, 'Estimated hours', 1, 200)
    if err:
        return None, err
    devices = [d for d in form.getlist('device_types') if d in BOOKING_DEVICE_KEYS.values() and d]
    return {'name': name, 'category_id': category.id, 'price': price, 'service_fee': fee, 'estimated_hours': hours,
            'description': (form.get('description') or '').strip()[:2000] or None,
            'device_types': ','.join(devices) or None}, None

@app.route('/admin/services', methods=['POST'])
@admin_required
def admin_service_create():
    data, err = _service_from_form(request.form)
    if err:
        flash(err, 'danger')
        return redirect(url_for('admin_services'))
    service = Service(is_active=True, **data)
    db.session.add(service)
    db.session.commit()
    log_activity(session.get('user_id'), 'service_create', f'Added service: {service.name}')
    flash(f'{service.name} added.', 'success')
    return redirect(url_for('admin_services'))

@app.route('/admin/services/<int:service_id>', methods=['POST'])
@admin_required
def admin_service_update(service_id):
    service = Service.query.get_or_404(service_id)
    data, err = _service_from_form(request.form)
    if err:
        flash(err, 'danger')
        return redirect(url_for('admin_services'))
    for key, value in data.items():
        setattr(service, key, value)
    db.session.commit()
    log_activity(session.get('user_id'), 'service_update', f'Updated service: {service.name}')
    flash(f'{service.name} updated. New bookings use the new price.', 'success')
    return redirect(url_for('admin_services'))

@app.route('/admin/services/fees', methods=['POST'])
@admin_required
def admin_service_fees():
    """Set the service fee on many services at once: every service or one category's,
    either to an amount the admin chooses or to the suggested fee for each price."""
    scope = request.form.get('scope', 'all')
    category = None if scope == 'all' else db.session.get(ServiceCategory, int(scope) if scope.isdigit() else 0)
    if scope != 'all' and not category:
        flash('Choose which services to update.', 'danger')
        return redirect(url_for('admin_services'))
    mode = 'suggested' if request.form.get('mode') == 'suggested' else 'fixed'
    amount = None
    if mode == 'fixed':
        amount, err = _decimal_field((request.form.get('amount') or '').strip(), 'Service fee', minimum=0)
        if err or amount > SERVICE_FEE_LIMIT:
            flash(f'Enter a service fee from 0 to {SERVICE_FEE_LIMIT:,}. Use 0 for no fee.', 'danger')
            return redirect(url_for('admin_services'))
    services = Service.query.filter_by(category_id=category.id).all() if category else Service.query.all()
    for svc in services:
        svc.service_fee = amount if mode == 'fixed' else Decimal(str(suggested_service_fee(svc.price)))
    db.session.commit()
    where = f'in {category.name}' if category else 'in every category'
    what = f'set to ₱{amount:,.2f}' if mode == 'fixed' else 'set to the suggested fee for each price'
    n = len(services)
    log_activity(session.get('user_id'), 'service_fees', f'Service fee {what} on {n} services {where}')
    flash(f'Service fee {what} on {n} {"service" if n == 1 else "services"} {where}.', 'success')
    return redirect(url_for('admin_services'))

@app.route('/admin/services/<int:service_id>/toggle', methods=['POST'])
@admin_required
def admin_service_toggle(service_id):
    service = Service.query.get_or_404(service_id)
    service.is_active = not service.is_active
    db.session.commit()
    flash(f'{service.name} is now {"bookable" if service.is_active else "hidden from customers"}.', 'success')
    return redirect(url_for('admin_services'))

@app.route('/admin/categories', methods=['POST'])
@admin_required
def admin_category_create():
    name = (request.form.get('name') or '').strip()
    if not name or len(name) > 50:
        flash('Category name is required (max 50 characters).', 'danger')
        return redirect(url_for('admin_services'))
    slug = _slugify(name)
    if ServiceCategory.query.filter(or_(ServiceCategory.name == name, ServiceCategory.slug == slug)).first():
        flash('A category with that name already exists.', 'danger')
        return redirect(url_for('admin_services'))
    icon = (request.form.get('icon') or 'fa-tools').strip()
    if not re.fullmatch(r'fa-[a-z0-9-]{1,40}', icon):
        icon = 'fa-tools'
    db.session.add(ServiceCategory(name=name, slug=slug, icon=icon, is_active=True,
                                   description=(request.form.get('description') or '').strip()[:500] or None))
    db.session.commit()
    flash(f'Category {name} added.', 'success')
    return redirect(url_for('admin_services'))

@app.route('/admin/categories/<int:category_id>', methods=['POST'])
@admin_required
def admin_category_update(category_id):
    """Edit one category at once: its name, icon and description, and the name,
    starting price, service fee and hours of every service in it. Nothing is
    saved unless every row is valid."""
    category = ServiceCategory.query.get_or_404(category_id)
    form = request.form
    name = ' '.join((form.get('name') or '').split())
    if not name or len(name) > 50:
        flash('Category name is required (max 50 characters).', 'danger')
        return redirect(url_for('admin_services', edit=category.id) + f'#cat-{category.id}')
    clash = ServiceCategory.query.filter(ServiceCategory.id != category.id,
                                         func.lower(ServiceCategory.name) == name.lower()).first()
    if clash:
        flash(f'Another category is already called {clash.name}.', 'danger')
        return redirect(url_for('admin_services', edit=category.id) + f'#cat-{category.id}')
    icon = (form.get('icon') or category.icon or 'fa-tools').strip()
    if not re.fullmatch(r'fa-[a-z0-9-]{1,40}', icon):
        icon = category.icon or 'fa-tools'

    updates, problems = [], []
    for svc in category.services:
        sid = svc.id
        if f'price_{sid}' not in form:          # a service added since the page was opened
            continue
        label = (form.get(f'name_{sid}') or '').strip() or svc.name
        svc_name = ' '.join((form.get(f'name_{sid}') or '').split())
        if not svc_name or len(svc_name) > 100:
            problems.append(f'{label}: the name is required (max 100 characters).')
            continue
        price, err = _decimal_field(form.get(f'price_{sid}'), 'Starting price', minimum=0)
        if err:
            problems.append(f'{label}: {err}')
            continue
        fee, err = _decimal_field(form.get(f'fee_{sid}') or '0', 'Service fee', minimum=0, maximum=SERVICE_FEE_LIMIT)
        if err:
            problems.append(f'{label}: {err}')
            continue
        hours, err = _int_field(form.get(f'hours_{sid}') or svc.estimated_hours or 1, 'Estimated hours', 1, 200)
        if err:
            problems.append(f'{label}: {err}')
            continue
        updates.append((svc, svc_name, price, fee, hours))
    if problems:
        flash('Nothing was saved. ' + ' '.join(problems[:4]) + (' …' if len(problems) > 4 else ''), 'danger')
        return redirect(url_for('admin_services', edit=category.id) + f'#cat-{category.id}')

    changed = 0
    for svc, svc_name, price, fee, hours in updates:
        before = (svc.name, Decimal(svc.price or 0), Decimal(svc.service_fee or 0), svc.estimated_hours)
        svc.name, svc.price, svc.service_fee, svc.estimated_hours = svc_name, price, fee, hours
        changed += before != (svc_name, price, fee, hours)
    category.name, category.icon = name, icon
    category.description = (form.get('description') or '').strip()[:500] or None
    db.session.commit()
    log_activity(session.get('user_id'), 'service_update',
                 f'Edited category {category.name}: {changed} of {len(updates)} services changed')
    flash(f'{category.name} saved: {changed} {"service" if changed == 1 else "services"} changed. '
          'New bookings use the new prices.', 'success')
    return redirect(url_for('admin_services') + f'#cat-{category.id}')

@app.route('/admin/categories/<int:category_id>/toggle', methods=['POST'])
@admin_required
def admin_category_toggle(category_id):
    category = ServiceCategory.query.get_or_404(category_id)
    category.is_active = not category.is_active
    db.session.commit()
    flash(f'{category.name} is now {"visible" if category.is_active else "hidden from customers"}.', 'success')
    return redirect(url_for('admin_services'))

# ==================== ADMIN: SUPPORT ====================

@app.route('/admin/support')
@admin_required
def admin_support():
    inquiries = ContactInquiry.query.order_by(
        (ContactInquiry.status == 'new').desc(), ContactInquiry.created_at.desc()).limit(200).all()
    counts = dict(db.session.query(SupportTicket.status, func.count(SupportTicket.id)).group_by(SupportTicket.status).all())
    return render_template('admin/support.html', inquiries=inquiries, counts=counts,
                           quick_replies=SUPPORT_QUICK_REPLIES, me=current_account())

@app.route('/api/admin/support/conversations')
@limiter.exempt
@admin_required
def api_admin_support_list():
    view = request.args.get('view', 'open')
    q = SupportTicket.query
    if view in ('open', 'waiting', 'resolved'):
        q = q.filter(SupportTicket.status == view)
    elif view == 'mine':
        q = q.filter(SupportTicket.assigned_admin_id == session.get('user_id'), SupportTicket.status != 'resolved')
    term = (request.args.get('q') or '').strip()
    if term:
        like = f'%{term}%'
        q = q.join(Customer, Customer.id == SupportTicket.customer_id).filter(or_(
            SupportTicket.subject.ilike(like), Customer.full_name.ilike(like), Customer.email.ilike(like)))
    tickets = q.order_by(db.func.coalesce(SupportTicket.last_message_at, SupportTicket.created_at).desc()).limit(200).all()
    counts = dict(db.session.query(SupportTicket.status, func.count(SupportTicket.id)).group_by(SupportTicket.status).all())
    items = []
    for t in tickets:
        d = _support_ticket_json(t, viewer='admin')
        d.update(customer=t.customer.full_name if t.customer else 'Customer', customer_id=t.customer_id)
        items.append(d)
    return jsonify({'items': items, 'counts': {k: counts.get(k, 0) for k in ('open', 'waiting', 'resolved')}})

@app.route('/api/admin/support/conversations/<int:ticket_id>')
@limiter.exempt
@admin_required
def api_admin_support_thread(ticket_id):
    """A conversation for the desk: new messages after ?after=<id>, plus who the customer is."""
    t = SupportTicket.query.get_or_404(ticket_id)
    if support_messages_from_ticket(t):        # an old-style ticket, opened for the first time
        db.session.commit()
    after = request.args.get('after', type=int) or 0
    msgs = [m for m in t.messages if m.id > after]
    if t.unread_for_admin:
        t.admin_seen_at = datetime.utcnow()
        db.session.commit()
    names = _support_admin_names(msgs)
    out = {'conversation': _support_ticket_json(t, viewer='admin'),
           'messages': [dict(_support_message_json(m, names), who=(
               (names[m.sender_id].shown_name if m.sender_id in names else 'Support') if m.sender_role == 'admin'
               else (t.customer.full_name if m.sender_role == 'customer' and t.customer else ''))) for m in msgs]}
    if not after:
        c = t.customer
        bookings = Booking.query.filter_by(customer_id=t.customer_id).order_by(Booking.created_at.desc()).limit(3).all()
        orders = Order.query.filter_by(customer_id=t.customer_id).order_by(Order.created_at.desc()).limit(3).all()
        out['customer'] = {
            'name': c.full_name if c else 'Customer', 'email': c.email if c else '', 'phone': c.phone if c else '',
            'city': c.city if c else '', 'joined': c.created_at.strftime('%b %Y') if c and c.created_at else '',
            'bookings': [{'number': b.booking_number, 'status': b.status.replace('_', ' '),
                          'service': b.service.name if b.service else ''} for b in bookings],
            'orders': [{'number': o.order_number, 'status': ORDER_STATUS_LABELS.get(o.status, o.status),
                        'total': f'{float(o.total_amount):,.2f}'} for o in orders],
            'conversations': SupportTicket.query.filter_by(customer_id=t.customer_id).count(),
        }
    return jsonify(out)

@app.route('/api/admin/support/conversations/<int:ticket_id>/messages', methods=['POST'])
@admin_required
def api_admin_support_reply(ticket_id):
    t = SupportTicket.query.get_or_404(ticket_id)
    data = request.get_json(silent=True) or {}
    body = str(data.get('body') or '').strip()[:SUPPORT_MESSAGE_MAX]
    if not body:
        return jsonify({'success': False, 'message': 'Write a reply first.'}), 400
    admin = current_account()
    support_post(t, 'admin', admin.id, body, status='resolved' if data.get('resolve') else 'waiting')
    create_notification(t.customer_id, 'Support replied',
                        f'{admin.shown_name} replied to "{t.subject}": {" ".join(body.split())[:120]}', 'info',
                        role='customer')
    return jsonify({'success': True})

@app.route('/api/admin/support/conversations/<int:ticket_id>/status', methods=['POST'])
@admin_required
def api_admin_support_status(ticket_id):
    t = SupportTicket.query.get_or_404(ticket_id)
    data = request.get_json(silent=True) or {}
    admin = current_account()
    if 'assign' in data:
        t.assigned_admin_id = admin.id if data['assign'] == 'me' else None
        note = f'{admin.shown_name} took this conversation.' if data['assign'] == 'me' else 'Conversation unassigned.'
    else:
        status = data.get('status')
        if status not in ('open', 'waiting', 'resolved') or status == t.status:
            return jsonify({'success': False, 'message': 'Nothing to change.'}), 400
        t.status = status
        note = {'resolved': f'{admin.shown_name} marked this conversation as resolved.',
                'open': f'{admin.shown_name} reopened this conversation.',
                'waiting': f'{admin.shown_name} is waiting for your reply.'}[status]
        if status == 'resolved':
            create_notification(t.customer_id, 'Support conversation resolved',
                                f'"{t.subject}" was marked as resolved. Reply any time if you need more help.',
                                'success', role='customer')
    now = datetime.utcnow()
    db.session.add(SupportMessage(ticket_id=t.id, sender_role='system', body=note, created_at=now))
    t.last_message_at = now
    t.updated_at = now
    db.session.commit()
    return jsonify({'success': True})

@app.route('/admin/support/<int:ticket_id>/respond', methods=['POST'])
@admin_required
def admin_ticket_respond(ticket_id):
    """Plain-form reply (no JavaScript): same as replying in the desk."""
    ticket = SupportTicket.query.get_or_404(ticket_id)
    response = (request.form.get('admin_response') or '').strip()
    status = request.form.get('status', 'waiting')
    status = {'in_progress': 'waiting'}.get(status, status)
    if status not in ('open', 'waiting', 'resolved'):
        status = 'waiting'
    if not response and status == ticket.status:
        flash('Write a reply or change the status.', 'danger')
        return redirect(url_for('admin_support'))
    if response:
        ticket.admin_response = response[:5000]
        support_post(ticket, 'admin', session.get('user_id'), response[:SUPPORT_MESSAGE_MAX], status=status)
    else:
        ticket.status = status
        db.session.commit()
    create_notification(ticket.user_id, 'Support replied',
                        f'We replied to "{ticket.subject}". Open Support to read it.', 'info', role='customer')
    log_activity(session.get('user_id'), 'ticket_respond', f'Ticket #{ticket.id} -> {status}')
    flash('Reply sent.', 'success')
    return redirect(url_for('admin_support'))

@app.route('/admin/inquiries/<int:inquiry_id>/status', methods=['POST'])
@admin_required
def admin_inquiry_status(inquiry_id):
    inquiry = ContactInquiry.query.get_or_404(inquiry_id)
    inquiry.status = 'handled' if inquiry.status == 'new' else 'new'
    db.session.commit()
    flash('Inquiry updated.', 'success')
    return redirect(url_for('admin_support') + '#inquiries')

# ==================== ADMIN: MESSAGES ====================

@app.route('/admin/messages')
@admin_required
def admin_messages():
    conv = request.args.get('conv')
    conversations, selected, thread = _load_inbox(current_account(), _account_from_key(conv))
    # ?list=1: just the list (narrow screens show one pane at a time).
    if not selected and conversations and not conv and not request.args.get('list'):
        return redirect(url_for('admin_messages', conv=conversations[0]['key']))
    return render_template('admin/messages.html', conversations=conversations,
                           selected_conversation=selected, messages=thread)

@app.route('/admin/messages/send', methods=['POST'])
@admin_required
def admin_message_send():
    """Form post (new conversation by email) or a background send from the chat
    (X-Requested-With: XMLHttpRequest -> JSON, like the customer chat)."""
    me = current_account()
    content = (request.form.get('content') or '').strip()
    recipient = None
    if request.form.get('recipient_key'):
        recipient = _account_from_key(request.form['recipient_key'])
    elif request.form.get('recipient_email'):
        recipient = find_account_by_email(request.form['recipient_email'])

    def fail(msg, code=400):
        if wants_json():
            return jsonify({'success': False, 'message': msg}), code
        flash(msg, 'danger')
        return redirect(url_for('admin_messages', conv=recipient.key) if recipient else url_for('admin_messages'))

    if not recipient or recipient.key == me.key:
        recipient = None
        return fail('Recipient not found.', 404)
    checked, file_error = check_message_attachment(request.files.get('attachment'))
    if file_error:
        return fail(file_error)
    if (not content and not checked) or len(content) > MAX_MESSAGE_LENGTH:
        return fail(f'Write a message (up to {MAX_MESSAGE_LENGTH} characters) or attach a file.')
    _, attachment = send_message(me, recipient, content, checked=checked)
    if wants_json():
        return sent_message_json(attachment)
    return redirect(url_for('admin_messages', conv=recipient.key))

@app.route('/admin/notifications')
@admin_required
def admin_notifications():
    uid = session['user_id']
    rows = _notifications_for('admin', uid).order_by(Notification.created_at.desc()).limit(100).all()
    unread_ids = {n.id for n in rows if not n.is_read}
    _notifications_for('admin', uid).filter_by(is_read=False).update({'is_read': True})
    db.session.commit()
    return render_template('admin/notifications.html', rows=rows, unread_ids=unread_ids,
                           total=_notifications_for('admin', uid).count())

@app.route('/admin/notifications/clear', methods=['POST'])
@admin_required
def admin_notifications_clear():
    _notifications_for('admin', session['user_id']).filter_by(is_read=True).delete()
    db.session.commit()
    flash('Read notifications cleared.', 'success')
    return redirect(url_for('admin_notifications'))

@app.route('/admin/payments')
@admin_required
def admin_payments():
    status, q, page = _list_filters(PAYMENT_STATUSES)
    query = Transaction.query.filter(not_an_unpaid_fee_hold())
    if status != 'all':
        query = query.filter(Transaction.payment_status == status)
    if q:
        like = f'%{q}%'
        query = query.join(Customer, Transaction.customer_id == Customer.id)\
            .filter(or_(Transaction.transaction_number.ilike(like), Transaction.gcash_reference.ilike(like),
                        Transaction.reference_number.ilike(like), Customer.full_name.ilike(like)))
    transactions, pager = paginate(query.order_by(Transaction.transaction_date.desc(), Transaction.id.desc()), page)
    counts = dict(db.session.query(Transaction.payment_status, func.count(Transaction.id))
                  .filter(not_an_unpaid_fee_hold()).group_by(Transaction.payment_status).all())
    stats = {'total': sum(counts.values()), **{s: counts.get(s, 0) for s in PAYMENT_STATUSES}}
    return render_template('admin/payment_confirmation.html', transactions=transactions,
                           pager=pager, stats=stats, status=status, q=q)

def _reviewer_label():
    admin = current_account()
    return f'{admin.full_name} (admin #{admin.id})'[:120] if admin else 'admin'

PAYMENT_STATUSES = ('pending', 'confirmed', 'rejected', 'cancelled', 'refunded')

def payment_method_label(method):
    """Display name for a stored payment method (bookings use 'GCash' / 'C.A.R',
    shop orders 'gcash' / 'cod', unpaid extra charges 'unpaid')."""
    return {'gcash': 'GCash', 'cod': 'Cash on delivery', 'c.a.r': 'C.A.R (Cash After Repair)',
            'paymongo': 'QR Ph / online (PayMongo)',
            'unpaid': 'Not yet chosen', '': 'Not yet chosen'}.get((method or '').lower(), method)

app.jinja_env.globals['payment_method_label'] = payment_method_label

@app.route('/admin/payments/<int:transaction_id>/confirm', methods=['POST'])
@admin_required
def admin_payment_confirm(transaction_id):
    transaction = Transaction.query.get_or_404(transaction_id)
    if transaction.payment_status == 'confirmed':
        flash('This payment is already confirmed.', 'info')
        return redirect(url_for('admin_payments'))
    if transaction.payment_status == 'cancelled':
        flash('This payment was cancelled and cannot be confirmed.', 'danger')
        return redirect(url_for('admin_payments'))
    if (transaction.booking and transaction.booking.status == 'cancelled') or \
            (transaction.order and transaction.order.status == 'cancelled'):
        flash('This payment belongs to a cancelled booking or order and cannot be confirmed.', 'danger')
        return redirect(url_for('admin_payments'))
    now = datetime.utcnow()
    # One UPDATE that only succeeds while the payment is still open, so a
    # double click can't confirm (and notify) twice.
    claimed = Transaction.query.filter(Transaction.id == transaction.id,
                                       Transaction.payment_status.in_(('pending', 'rejected'))).update(
        {'payment_status': 'confirmed', 'updated_at': now, 'reviewed_at': now,
         'reviewed_by': _reviewer_label()}, synchronize_session=False)
    if claimed != 1:
        db.session.rollback()
        flash('This payment was already handled.', 'info')
        return redirect(url_for('admin_payments'))
    db.session.refresh(transaction)
    if transaction.order:
        transaction.order.payment_status = 'confirmed'
    db.session.commit()
    log_activity(session.get('user_id'), 'payment_confirm', f'Confirmed payment {transaction.transaction_number}')
    
    create_notification(
        transaction.user_id,
        'Payment Confirmed',
        f'Your payment for transaction #{transaction.transaction_number} has been confirmed.',
        'success', role='customer'
    )
    
    flash('Payment confirmed successfully.', 'success')
    return redirect(url_for('admin_payments'))

@app.route('/admin/payments/<int:transaction_id>/reject', methods=['POST'])
@admin_required
def admin_payment_reject(transaction_id):
    transaction = Transaction.query.get_or_404(transaction_id)
    if transaction.payment_status in ('confirmed', 'cancelled'):
        flash(f'A {transaction.payment_status} payment cannot be rejected.', 'danger')
        return redirect(url_for('admin_payments'))
    reason = (request.form.get('reason') or '').strip()[:1000] or 'Payment rejected by admin.'
    now = datetime.utcnow()
    claimed = Transaction.query.filter(Transaction.id == transaction.id,
                                       Transaction.payment_status == 'pending').update(
        {'payment_status': 'rejected', 'rejection_reason': reason, 'updated_at': now,
         'reviewed_at': now, 'reviewed_by': _reviewer_label()}, synchronize_session=False)
    if claimed != 1:
        db.session.rollback()
        flash('This payment was already handled.', 'info')
        return redirect(url_for('admin_payments'))
    db.session.refresh(transaction)
    if transaction.order:
        transaction.order.payment_status = 'rejected'
    db.session.commit()
    log_activity(session.get('user_id'), 'payment_reject', f'Rejected payment {transaction.transaction_number}')
    
    create_notification(
        transaction.user_id,
        'Payment Rejected',
        f'Your payment for transaction #{transaction.transaction_number} was rejected. Reason: {reason}',
        'error', role='customer'
    )
    
    flash('Payment rejected.', 'warning')
    return redirect(url_for('admin_payments'))

# ==================== ADMIN: REFUNDS ====================
REFUND_STATUSES = ('pending', 'refunded', 'declined')

@app.route('/admin/refunds')
@admin_required
def admin_refunds():
    status, q, page = _list_filters(REFUND_STATUSES)
    query = Refund.query
    if status != 'all':
        query = query.filter(Refund.status == status)
    if q:
        like = f'%{q}%'
        query = query.join(Transaction, Refund.transaction_id == Transaction.id)\
            .join(Customer, Refund.customer_id == Customer.id)\
            .filter(or_(Transaction.transaction_number.ilike(like), Customer.full_name.ilike(like),
                        Refund.reference.ilike(like), Refund.reason.ilike(like)))
    # open refunds first, then newest
    refunds, pager = paginate(query.order_by((Refund.status == 'pending').desc(), Refund.created_at.desc(),
                                             Refund.id.desc()), page)
    counts = dict(db.session.query(Refund.status, func.count(Refund.id)).group_by(Refund.status).all())
    owed = db.session.query(func.coalesce(func.sum(Refund.amount), 0)).filter(Refund.status == 'pending').scalar()
    stats = {'total': sum(counts.values()), 'owed': float(owed or 0),
             **{st: counts.get(st, 0) for st in REFUND_STATUSES}}
    return render_template('admin/refunds.html', refunds=refunds, pager=pager, stats=stats, status=status, q=q,
                           methods=REFUND_METHODS)

def _claim_refund(refund_id, new_status, **values):
    """Move a refund out of 'pending' in one UPDATE, so two admins (or a double
    click) can't process it twice. Returns the refund, or None if it was already handled."""
    refund = Refund.query.get_or_404(refund_id)
    claimed = Refund.query.filter_by(id=refund.id, status='pending').update(
        dict(status=new_status, processed_at=datetime.utcnow(), processed_by=_reviewer_label(), **values),
        synchronize_session=False)
    if claimed != 1:
        db.session.rollback()
        return None
    db.session.refresh(refund)
    return refund

@app.route('/admin/refunds/<int:refund_id>/complete', methods=['POST'])
@admin_required
def admin_refund_complete(refund_id):
    from decimal import Decimal, InvalidOperation
    refund = Refund.query.get_or_404(refund_id)
    method = request.form.get('method') or ''
    reference = (request.form.get('reference') or '').strip()
    note = (request.form.get('note') or '').strip()[:1000]
    if method not in REFUND_METHODS:
        flash('Choose how the money was returned.', 'danger')
        return redirect(url_for('admin_refunds'))
    if method != 'Cash' and not reference:
        flash(f'Enter the {method} reference number of the refund.', 'danger')
        return redirect(url_for('admin_refunds'))
    if len(reference) > 80:
        flash('The reference is too long (80 characters at most).', 'danger')
        return redirect(url_for('admin_refunds'))
    try:
        amount = Decimal(str(request.form.get('amount') or refund.amount)).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        amount = None
    paid = Decimal(str(refund.transaction.amount))
    if amount is None or amount <= 0 or amount > paid:
        flash(f'The refunded amount must be more than ₱0 and at most ₱{paid:,.2f}.', 'danger')
        return redirect(url_for('admin_refunds'))
    if refund.order_id and amount != paid:
        flash(f'A cancelled shop order is refunded in full: ₱{paid:,.2f}.', 'danger')
        return redirect(url_for('admin_refunds'))

    refund = _claim_refund(refund.id, 'refunded', amount=amount, method=method,
                           reference=reference or None, note=note or None)
    if not refund:
        flash('This refund was already handled.', 'info')
        return redirect(url_for('admin_refunds'))
    txn = refund.transaction
    txn.payment_status = 'refunded'
    txn.updated_at = datetime.utcnow()
    if txn.order:
        txn.order.payment_status = 'refunded'
    db.session.commit()
    log_activity(session.get('user_id'), 'refund_complete',
                 f'Refunded ₱{amount:,.2f} for {txn.transaction_number} via {method}')
    create_notification(refund.customer_id, 'Refund Sent',
                        f'We refunded ₱{amount:,.2f} for transaction {txn.transaction_number} via {method}'
                        + (f' (reference {reference})' if reference else '') + '.', 'success', role='customer')
    flash(f'Refund for {txn.transaction_number} marked as sent.', 'success')
    return redirect(url_for('admin_refunds'))

@app.route('/admin/refunds/<int:refund_id>/decline', methods=['POST'])
@admin_required
def admin_refund_decline(refund_id):
    note = (request.form.get('note') or '').strip()[:1000]
    if len(note) < 5:
        flash('Explain why no refund is due (the customer will see this).', 'danger')
        return redirect(url_for('admin_refunds'))
    refund = _claim_refund(refund_id, 'declined', note=note)
    if not refund:
        flash('This refund was already handled.', 'info')
        return redirect(url_for('admin_refunds'))
    db.session.commit()
    txn = refund.transaction
    log_activity(session.get('user_id'), 'refund_decline', f'Declined refund for {txn.transaction_number}: {note}')
    create_notification(refund.customer_id, 'About your refund',
                        f'No refund was issued for transaction {txn.transaction_number}. Reason: {note}',
                        'warning', role='customer')
    flash(f'Refund for {txn.transaction_number} declined.', 'warning')
    return redirect(url_for('admin_refunds'))

@app.route('/admin/payments/<int:transaction_id>/refund', methods=['POST'])
@admin_required
def admin_payment_refund(transaction_id):
    """Open a refund by hand for a confirmed payment (e.g. goodwill or a partial refund)."""
    txn = Transaction.query.get_or_404(transaction_id)
    if txn.payment_status != 'confirmed':
        flash('Only confirmed payments can be refunded.', 'danger')
        return redirect(url_for('admin_payments'))
    reason = (request.form.get('reason') or '').strip()
    if len(reason) < 5:
        flash('Give a reason for the refund.', 'danger')
        return redirect(url_for('admin_payments'))
    refund, created = open_refund(txn, reason, created_by=_reviewer_label())
    db.session.commit()
    if not created:
        flash(f'{txn.transaction_number} already has a refund ({refund.status}).', 'info')
        return redirect(url_for('admin_refunds'))
    create_notification(txn.customer_id, 'Refund requested',
                        f'A refund was opened for transaction {txn.transaction_number}. '
                        f'You can follow it on your Transactions page.', 'info', role='customer')
    flash(f'Refund opened for {txn.transaction_number}.', 'success')
    return redirect(url_for('admin_refunds'))

MONTH_NAMES = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

def _last_n_months(now, n):
    """[(year, month), ...] for the n calendar months ending with now's month, oldest first."""
    year, month = now.year, now.month
    months = []
    for _ in range(n):
        months.append((year, month))
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return months[::-1]

def _monthly_series(date_col, value_expr, now, n, *filters):
    """Labels and values for the last n calendar months (zero-filled).
    Uses extract() so it runs on MySQL and SQLite alike."""
    from sqlalchemy import extract
    months = _last_n_months(now, n)
    since = datetime(months[0][0], months[0][1], 1)
    rows = db.session.query(extract('year', date_col), extract('month', date_col), value_expr)\
        .filter(date_col >= since, *filters)\
        .group_by(extract('year', date_col), extract('month', date_col)).all()
    totals = {(int(y), int(m)): v for y, m, v in rows}
    labels = [f"{MONTH_NAMES[m - 1]} {y}" for y, m in months]
    values = [float(totals.get((y, m)) or 0) for y, m in months]
    return labels, values

def _day_label(d):
    """func.date() gives a date on MySQL but a 'YYYY-MM-DD' string on SQLite."""
    if isinstance(d, str):
        d = datetime.strptime(d[:10], '%Y-%m-%d')
    return d.strftime('%b %d')

# Not page-cached: the rendered page embeds the viewer's CSRF token.
@app.route('/admin/analytics')
@admin_required
def admin_analytics():
    from sqlalchemy import func, extract
    
    # Get date range filter from query params
    date_range = request.args.get('range', '30d')
    
    # Calculate date ranges
    now = datetime.utcnow()
    if date_range == '7d':
        start_date = now - timedelta(days=7)
    elif date_range == '90d':
        start_date = now - timedelta(days=90)
    elif date_range == '1y':
        start_date = now - timedelta(days=365)
    else:  # 30d default
        start_date = now - timedelta(days=30)
    
    # ============================================
    # KEY METRICS
    # ============================================
    
    # Each KPI shows its all-time total plus how much was added in the selected
    # period, compared with the period of the same length just before it.
    period = now - start_date
    prev_start = start_date - period

    def period_change(current, previous):
        """% change vs the previous period, or None when there is nothing to compare."""
        if not previous:
            return None
        return round((float(current) - float(previous)) / float(previous) * 100)

    # Customers
    total_users = Customer.query.count()
    new_users = Customer.query.filter(Customer.created_at >= start_date).count()
    prev_users = Customer.query.filter(Customer.created_at >= prev_start,
                                       Customer.created_at < start_date).count()
    user_change = period_change(new_users, prev_users)

    # Bookings
    total_bookings = Booking.query.count()
    new_bookings = Booking.query.filter(Booking.created_at >= start_date).count()
    prev_bookings = Booking.query.filter(Booking.created_at >= prev_start, Booking.created_at < start_date).count()
    bookings_change = period_change(new_bookings, prev_bookings)

    # Revenue (confirmed payments only)
    confirmed = Transaction.payment_status == 'confirmed'
    total_revenue = db.session.query(func.sum(Transaction.amount)).filter(confirmed).scalar() or 0
    revenue_this_period = db.session.query(func.sum(Transaction.amount)).filter(
        confirmed, Transaction.transaction_date >= start_date).scalar() or 0
    revenue_prev_period = db.session.query(func.sum(Transaction.amount)).filter(
        confirmed, Transaction.transaction_date >= prev_start,
        Transaction.transaction_date < start_date).scalar() or 0
    revenue_change = period_change(revenue_this_period, revenue_prev_period)

    # Completion rate: finished jobs out of every booking that wasn't cancelled.
    finished_bookings = Booking.query.filter(Booking.status.in_(FINISHED_STATUSES)).count()
    open_or_done = Booking.query.filter(Booking.status != 'cancelled').count()
    completion_rate = round(finished_bookings / open_or_done * 100) if open_or_done else 0
    period_label = {'7d': 'last 7 days', '90d': 'last 90 days', '1y': 'last year'}.get(date_range, 'last 30 days')
    
    # ============================================
    # MONTHLY REVENUE (Last 12 months)
    # ============================================
    
    revenue_labels, revenue_data = _monthly_series(
        Transaction.transaction_date, func.sum(Transaction.amount), now, 12,
        Transaction.payment_status == 'confirmed')

    # ============================================
    # SERVICE DISTRIBUTION
    # ============================================
    
    service_distribution = db.session.query(
        Service.name,
        func.count(Booking.id).label('count')
    ).join(Booking, Booking.service_id == Service.id)\
     .group_by(Service.id)\
     .order_by(func.count(Booking.id).desc())\
     .all()
    
    service_labels = [s[0] for s in service_distribution]
    service_data = [s[1] for s in service_distribution]
    
    # Service colors
    service_colors = ['#00ff88', '#3b82f6', '#22c55e', '#f59e0b', '#8b5cf6', '#ef4444', '#ec4899', '#06b6d4']
    
    # ============================================
    # USER GROWTH (Last 6 months)
    # ============================================
    
    growth_labels, growth_data = _monthly_series(Customer.created_at, func.count(Customer.id), now, 6)
    growth_data = [int(v) for v in growth_data]

    # ============================================
    # PAYMENT METHODS
    # ============================================
    
    payment_methods = db.session.query(
        Transaction.payment_method,
        func.count(Transaction.id).label('count')
    ).group_by(Transaction.payment_method).all()
    
    payment_labels = []
    payment_data = []
    payment_colors = ['#0073e6', '#22c55e', '#8b5cf6', '#f59e0b']
    
    for item in payment_methods:
        if item.payment_method:
            label = item.payment_method.upper()
            if label == 'GCASH':
                label = 'GCash'
            elif label == 'COD':
                label = 'Cash on Delivery'
            elif label == 'C.A.R':
                label = 'Cash After Repair'
            payment_labels.append(label)
            payment_data.append(item.count)
    
    # ============================================
    # STATUS DISTRIBUTION
    # ============================================
    
    status_distribution = db.session.query(
        Booking.status,
        func.count(Booking.id).label('count')
    ).group_by(Booking.status).all()
    
    status_labels = [s[0].replace('_', ' ').title() for s in status_distribution]
    status_data = [s[1] for s in status_distribution]
    status_colors = {
        'pending': '#f59e0b',
        'confirmed': '#3b82f6',
        'in_progress': '#8b5cf6',
        'completed': '#22c55e',
        'cancelled': '#ef4444'
    }
    status_color_list = [status_colors.get(s[0], '#94a3b8') for s in status_distribution]
    
    # ============================================
    # RECENT TRANSACTIONS (for activity feed)
    # ============================================
    
    recent_transactions = Transaction.query.order_by(
        Transaction.transaction_date.desc()
    ).limit(10).all()
    
    # ============================================
    # BOOKINGS BY DAY (for chart)
    # ============================================
    
    bookings_by_day = db.session.query(
        func.date(Booking.created_at).label('date'),
        func.count(Booking.id).label('count')
    ).filter(Booking.created_at >= start_date)\
     .group_by('date')\
     .order_by('date')\
     .all()
    
    day_labels = [_day_label(b.date) for b in bookings_by_day]
    day_data = [b.count for b in bookings_by_day]
    
    # ============================================
    # REVENUE BY DAY (for chart)
    # ============================================
    
    revenue_by_day = db.session.query(
        func.date(Transaction.transaction_date).label('date'),
        func.sum(Transaction.amount).label('total')
    ).filter(
        Transaction.payment_status == 'confirmed',
        Transaction.transaction_date >= start_date
    ).group_by('date')\
     .order_by('date')\
     .all()
    
    revenue_day_labels = [_day_label(r.date) for r in revenue_by_day]
    revenue_day_data = [float(r.total) if r.total else 0 for r in revenue_by_day]

    # ============================================
    # SHOP PERFORMANCE (real e-commerce data - this
    # entire feature had zero analytics coverage before)
    # ============================================

    # Confirmed payments only, same as Total Revenue: shop = order payments,
    # repairs = everything else (bookings and approved extra work).
    shop_revenue = db.session.query(func.sum(Transaction.amount)).filter(
        Transaction.payment_status == 'confirmed',
        Transaction.order_id.isnot(None)
    ).scalar() or 0
    booking_revenue_confirmed = db.session.query(func.sum(Transaction.amount)).filter(
        Transaction.payment_status == 'confirmed',
        Transaction.order_id.is_(None)
    ).scalar() or 0
    monthly_booking_labels, monthly_booking_data = _monthly_series(
        Booking.created_at, func.count(Booking.id), now, 12)
    monthly_booking_data = [int(v) for v in monthly_booking_data]

    top_products = db.session.query(
        Product.name,
        func.sum(OrderItem.quantity).label('units_sold'),
        func.sum(OrderItem.quantity * OrderItem.price).label('revenue')
    ).join(OrderItem, OrderItem.product_id == Product.id)\
     .join(Order, Order.id == OrderItem.order_id)\
     .filter(Order.status != 'cancelled')\
     .group_by(Product.id)\
     .order_by(func.sum(OrderItem.quantity).desc())\
     .limit(8).all()

    top_product_labels = [p.name for p in top_products]
    top_product_data = [int(p.units_sold) for p in top_products]

    # Low-stock alert - the kind of thing a real shop owner actually
    # needs to see at a glance, not just a decorative chart.
    LOW_STOCK_THRESHOLD = 5
    low_stock_products = Product.query.filter(
        Product.is_active == True,
        Product.stock_quantity <= LOW_STOCK_THRESHOLD
    ).order_by(Product.stock_quantity.asc()).limit(10).all()

    # ============================================
    # TECHNICIAN PERFORMANCE (the other feature with
    # zero analytics coverage before - who's actually
    # doing the work, and how much of it)
    # ============================================

    technician_stats = db.session.query(
        Technician.full_name,
        Technician.id_verified,
        func.count(Booking.id).label('assigned_count'),
        func.sum(db.case((Booking.status == 'completed', 1), else_=0)).label('completed_count')
    ).join(Booking, Booking.technician_id == Technician.id)\
     .group_by(Technician.id)\
     .order_by(func.count(Booking.id).desc())\
     .all()

    technician_labels = [t.full_name for t in technician_stats]
    technician_assigned_data = [int(t.assigned_count) for t in technician_stats]
    technician_completed_data = [int(t.completed_count or 0) for t in technician_stats]

    total_technicians_all = Technician.query.count()
    verified_technicians = Technician.query.filter_by(id_verified=True).count()
    unassigned_bookings = Booking.query.filter(
        Booking.status.in_(['confirmed', 'in_progress']),
        Booking.technician_id.is_(None)
    ).count()

    # ============================================
    # CUSTOMER INSIGHTS (new vs. returning, and who
    # actually drives the most revenue - both useful
    # for real retention/loyalty decisions)
    # ============================================

    # A "returning" customer here means 2+ confirmed bookings OR orders -
    # i.e. they've come back for a second transaction, not just browsed.
    customer_txn_counts = db.session.query(
        Transaction.user_id,
        func.count(Transaction.id).label('txn_count')
    ).filter(Transaction.payment_status == 'confirmed')\
     .group_by(Transaction.user_id).subquery()

    returning_customers = db.session.query(func.count()).select_from(customer_txn_counts).filter(
        customer_txn_counts.c.txn_count >= 2
    ).scalar() or 0
    new_customers_count = db.session.query(func.count()).select_from(customer_txn_counts).filter(
        customer_txn_counts.c.txn_count == 1
    ).scalar() or 0

    top_customers = db.session.query(
        Customer.full_name,
        func.sum(Transaction.amount).label('total_spent'),
        func.count(Transaction.id).label('txn_count')
    ).join(Transaction, Transaction.customer_id == Customer.id)\
     .filter(Transaction.payment_status == 'confirmed')\
     .group_by(Customer.id)\
     .order_by(func.sum(Transaction.amount).desc())\
     .limit(5).all()

    return render_template('admin/analytics.html',
                         total_users=total_users,
                         new_users=new_users,
                         user_change=user_change,
                         total_bookings=total_bookings,
                         new_bookings=new_bookings,
                         bookings_change=bookings_change,
                         total_revenue=float(total_revenue),
                         revenue_this_period=float(revenue_this_period),
                         revenue_change=revenue_change,
                         completion_rate=completion_rate,
                         finished_bookings=finished_bookings,
                         period_label=period_label,
                         monthly_booking_data=monthly_booking_data,
                         revenue_labels=revenue_labels,
                         revenue_data=revenue_data,
                         service_labels=service_labels,
                         service_data=service_data,
                         service_colors=service_colors[:len(service_labels)],
                         growth_labels=growth_labels,
                         growth_data=growth_data,
                         payment_labels=payment_labels,
                         payment_data=payment_data,
                         payment_colors=payment_colors[:len(payment_labels)],
                         status_labels=status_labels,
                         status_data=status_data,
                         status_color_list=status_color_list,
                         recent_transactions=recent_transactions,
                         day_labels=day_labels,
                         day_data=day_data,
                         revenue_day_labels=revenue_day_labels,
                         revenue_day_data=revenue_day_data,
                         date_range=date_range,
                         shop_revenue=float(shop_revenue),
                         booking_revenue_confirmed=float(booking_revenue_confirmed),
                         top_product_labels=top_product_labels,
                         top_product_data=top_product_data,
                         low_stock_products=low_stock_products,
                         low_stock_threshold=LOW_STOCK_THRESHOLD,
                         technician_labels=technician_labels,
                         technician_assigned_data=technician_assigned_data,
                         technician_completed_data=technician_completed_data,
                         total_technicians_all=total_technicians_all,
                         verified_technicians=verified_technicians,
                         unassigned_bookings=unassigned_bookings,
                         new_customers_count=new_customers_count,
                         returning_customers=returning_customers,
                         top_customers=top_customers)
    
# Groups for one technician's jobs on the Technician Activity page.
TECH_JOB_GROUPS = [
    ('working', 'Working on now', ('diagnosis_pending', 'in_progress')),
    ('not_started', 'Assigned, not started', ('confirmed',)),
    ('on_hold', 'On hold (waiting for the customer)', ('on_hold',)),
    ('ready', 'Ready for collection', ('completed',)),
    ('released', 'Released (latest 20)', ('released',)),
]

@app.route('/admin/technician-activity')
@admin_required
def admin_technician_activity():
    """Every technician's workload at a glance; ?tech=<id> narrows the page to
    one technician: their jobs by stage, reports, incidents, requests, ratings."""
    from models.technician_models import IncidentReport, ServiceReport, ServiceRating, ApprovalRequest
    from blueprints.technician import incident_files
    from blueprints.technician_api import report_files

    selected = Technician.query.get_or_404(request.args.get('tech', type=int)) \
        if request.args.get('tech') else None

    # ---- roster: job counts per technician and stage ----
    counts = {}
    for tid, status, n in db.session.query(Booking.technician_id, Booking.status, func.count(Booking.id))\
            .filter(Booking.technician_id.isnot(None)).group_by(Booking.technician_id, Booking.status):
        counts.setdefault(tid, {})[status] = n
    rated = {tid: (round(float(avg), 1), n) for tid, avg, n in
             db.session.query(ServiceRating.technician_id, func.avg(ServiceRating.stars), func.count(ServiceRating.id))
             .group_by(ServiceRating.technician_id)}
    open_incidents = dict(db.session.query(IncidentReport.technician_id, func.count(IncidentReport.id))
                          .filter(IncidentReport.status != 'resolved').group_by(IncidentReport.technician_id).all())
    roster = []
    for t in Technician.query.filter(~Technician.username.like('deleted-%'))\
            .order_by(Technician.is_active.desc(), Technician.full_name).all():
        c = counts.get(t.id, {})
        row = {'tech': t, 'rating': rated.get(t.id, (None, 0)), 'open_incidents': open_incidents.get(t.id, 0)}
        for key, _, statuses in TECH_JOB_GROUPS:
            row[key] = sum(c.get(st, 0) for st in statuses)
        row['assigned'] = row['working'] + row['not_started'] + row['on_hold'] + row['ready']
        roster.append(row)
    roster.sort(key=lambda r: (not r['tech'].is_active, -r['assigned'], r['tech'].full_name))

    # ---- activity sections (all technicians, or the selected one) ----
    def scoped(query, model):
        return query.filter(model.technician_id == selected.id) if selected else query
    incidents = scoped(IncidentReport.query, IncidentReport).order_by(IncidentReport.reported_at.desc()).limit(100).all()
    approvals = scoped(ApprovalRequest.query, ApprovalRequest).order_by((ApprovalRequest.status == 'pending').desc(),
                                                                          ApprovalRequest.id.desc()).limit(50).all()
    report_q = scoped(ServiceReport.query, ServiceReport)
    if not selected:
        report_q = report_q.filter_by(status='submitted')        # one technician: drafts too
    reports = report_q.order_by(ServiceReport.id.desc()).limit(50).all()
    ratings = scoped(ServiceRating.query, ServiceRating).order_by(ServiceRating.submitted_at.desc()).limit(50).all()

    job_groups = []
    if selected:
        for key, label, statuses in TECH_JOB_GROUPS:
            jobs = Booking.query.filter(Booking.technician_id == selected.id, Booking.status.in_(statuses))\
                .order_by(Booking.updated_at.desc()).limit(20 if key == 'released' else 200).all()
            job_groups.append((key, label, jobs))

    tech_ids, customer_ids, bids = set(), set(), set()
    for item in incidents + reports + ratings + approvals:
        tech_ids.add(item.technician_id)
        if item.booking_id:
            bids.add(item.booking_id)
    customer_ids.update(r.customer_id for r in ratings)

    technicians = {t.id: t for t in Technician.query.filter(Technician.id.in_(tech_ids)).all()} if tech_ids else {}
    customers = {c.id: c for c in Customer.query.filter(Customer.id.in_(customer_ids)).all()} if customer_ids else {}
    bookings = {b.id: b for b in Booking.query.filter(Booking.id.in_(bids)).all()} if bids else {}

    return render_template(
        'admin/technician_activity.html',
        roster=roster, selected=selected, job_groups=job_groups,
        selected_row=next((r for r in roster if selected and r['tech'].id == selected.id), None),
        incidents=incidents, reports=reports, ratings=ratings, approvals=approvals,
        technicians=technicians, customers=customers, bookings=bookings,
        incident_files=incident_files([i.id for i in incidents]),
        report_photos={r.id: report_files(r.booking_id, r) for r in reports},
    )

@app.route('/admin/uploads/<int:upload_id>')
@admin_required
def admin_upload_file(upload_id):
    """Technician uploads (incident evidence and the like) for administrators.
    Images open in the browser; anything else downloads."""
    from models.technician_models import UploadedFile
    from services.upload_service import path_for
    f = UploadedFile.query.get_or_404(upload_id)
    path = path_for(f)
    if not file_store.exists(path):
        abort(404)
    resp = send_file(path, mimetype=f.mime_type, download_name=f.original_name,
                     as_attachment=not f.mime_type.startswith('image/'))
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp

@app.route('/admin/service-reports/<int:report_id>/pdf')
@admin_required
def admin_report_pdf(report_id):
    """A technician's service report as the PDF they submitted (rebuilt if the
    stored copy is missing)."""
    import io
    from models.technician_models import ServiceReport
    from blueprints.technician_api import report_pdf_row, render_report_pdf
    from services.upload_service import path_for
    r = ServiceReport.query.get_or_404(report_id)
    b = db.session.get(Booking, r.booking_id)
    name = f'service-report-{b.booking_number if b else r.id}.pdf'
    row = report_pdf_row(r)
    if row and file_store.exists(path_for(row)):
        resp = send_file(path_for(row), mimetype='application/pdf', download_name=name)
    else:
        resp = send_file(io.BytesIO(render_report_pdf(r)), mimetype='application/pdf', download_name=name)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp

@app.route('/admin/incidents/<int:incident_id>/review', methods=['POST'])
@admin_required
def admin_incident_review(incident_id):
    from models.technician_models import IncidentReport

    r = IncidentReport.query.get_or_404(incident_id)
    status = request.form.get('status')
    if status not in ('reviewing', 'resolved'):
        flash('Invalid status.', 'danger')
        return redirect(url_for('admin_technician_activity'))

    r.status = status
    r.reviewed_by = session.get('username')
    r.reviewed_at = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    db.session.commit()
    create_notification(
        r.technician_id, 'Incident Report Updated',
        f'Your incident report #{r.id} is now: {status}.', 'info', role='technician'
    )
    flash('Incident updated.', 'success')
    return redirect(url_for('admin_technician_activity'))

def _float_between(value, low, high):
    try:
        return low <= float(value) <= high
    except ValueError:
        return False

# Settings the admin Settings page may write, with their validators.
# Anything else in the request (including csrf_token) is ignored.
def default_system_settings():
    """(key, value, description) for every setting a new install starts with.
    init_db adds any that are missing; Settings > Reset All Settings restores them."""
    return [
        ('system_name', 'DEVTech Computer Services', 'System name displayed throughout'),
        ('system_email', 'admin@devtech.com', 'Primary system email'),
        ('default_currency', 'PHP', 'Default currency for transactions'),
        ('timezone', 'Asia/Manila', 'System timezone'),
        ('booking_fee', str(DEFAULT_BOOKING_FEE), 'Booking fee in pesos, deducted from the final bill'),
        ('enable_cod', 'true', 'Enable Cash on Delivery'),
        # the downtown shop (services/geo.py); change it in Admin > Settings
        ('contact_address', geo.DEFAULT_SHOP['address'], 'Shop address shown to customers'),
        ('business_hours', geo.DEFAULT_SHOP['hours'], 'Opening hours shown to customers'),
        ('shop_latitude', str(geo.DEFAULT_SHOP['lat']), 'Shop pin: in-shop directions and delivery distance'),
        ('shop_longitude', str(geo.DEFAULT_SHOP['lng']), 'Shop pin: in-shop directions and delivery distance'),
        ('shop_city', geo.DEFAULT_SHOP['city'], 'Shop city'),
        ('shop_province', geo.DEFAULT_SHOP['province'], 'Shop province'),
    ]


EDITABLE_SETTINGS = {
    'system_name':      lambda v: 0 < len(v) <= 100,
    'system_email':     lambda v: len(v) <= 120 and re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', v),
    'default_currency': lambda v: v in ('PHP', 'USD', 'EUR'),
    'timezone':         lambda v: v in ('Asia/Manila', 'Asia/Singapore', 'America/New_York'),
    # Paid by QR when booking, deducted from the final service bill (whole pesos, 0 = none).
    'booking_fee':      lambda v: re.fullmatch(r'\d{1,4}', v) and int(v) <= 5000,
    'enable_cod':       lambda v: v in ('true', 'false'),
    # The account behind the shop's payment QR, shown next to it (blank = not shown).
    'payment_account_name':   lambda v: len(v) <= 80,
    'payment_account_number': lambda v: len(v) <= 30 and re.fullmatch(r'[0-9+()\- ]*', v),
    # Public business details shown on the home, support and payment pages.
    # Blank means "don't show it" - no placeholder numbers are ever displayed.
    'contact_phone':    lambda v: len(v) <= 40 and re.fullmatch(r'[0-9+()\- ]*', v),
    'contact_email':    lambda v: v == '' or (len(v) <= 120 and re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', v)),
    'contact_address':  lambda v: len(v) <= 200,
    'business_hours':   lambda v: len(v) <= 100,
    # Where deliveries start from: used for distance and delivery estimates.
    'shop_latitude':    lambda v: v == '' or _float_between(v, -90, 90),
    'shop_longitude':   lambda v: v == '' or _float_between(v, -180, 180),
    'shop_city':        lambda v: len(v) <= 50,
    'shop_province':    lambda v: len(v) <= 50,
}

@app.route('/admin/settings')
@admin_required
def admin_settings():
    values = {row.setting_key: row.value for row in SystemSetting.query.all()}
    paymongo = {'enabled': paymongo_service.is_enabled(app), 'test_mode': paymongo_service.is_test_mode(app),
                'webhook': bool(app.config.get('PAYMONGO_WEBHOOK_SECRET'))}
    return render_template('admin/settings.html', settings=values, paymongo=paymongo,
                           deactivated=values.get(SYSTEM_DEACTIVATED) == '1')

@app.route('/admin/settings/update', methods=['POST'])
@admin_required
def admin_settings_update():
    data = request.get_json(silent=True) or {}
    updates = {}
    for key, valid in EDITABLE_SETTINGS.items():
        if key not in data:
            continue
        value = str(data[key]).strip()
        if not valid(value):
            return jsonify({'success': False, 'message': f'Invalid value for {key.replace("_", " ")}.'}), 400
        updates[key] = value
    for key, value in updates.items():
        setting = SystemSetting.query.filter_by(setting_key=key).first()
        if setting:
            setting.value = value
            setting.updated_at = datetime.utcnow()
        else:
            db.session.add(SystemSetting(setting_key=key, value=value))
    db.session.commit()
    log_activity(session.get('user_id'), 'settings_update', f'Updated settings: {", ".join(sorted(updates)) or "none"}')
    return jsonify({'success': True, 'message': 'Settings saved.'})

# ==================== SETTINGS: DANGER ZONE ====================
# Every action is confirmed three times in the browser, and the server checks the
# last step again: the action's name typed exactly, and the admin's own password.

DANGER_PHRASES = {
    'reset': 'RESET ALL SETTINGS',
    'clear': 'CLEAR ALL DATA',
    'deactivate': 'DEACTIVATE SYSTEM',
    'reactivate': 'REACTIVATE SYSTEM',
}
SYSTEM_DEACTIVATED, SYSTEM_DEACTIVATED_AT, SYSTEM_DEACTIVATED_BY = (
    'system_deactivated', 'system_deactivated_at', 'system_deactivated_by')

# "Clear All Data" empties these, children before parents. Accounts, services,
# products, the technician roster, settings and the activity log are kept.
ACTIVITY_TABLES = ('refunds', 'transactions', 'tech_uploaded_files', 'tech_job_logs', 'tech_approval_requests',
                   'tech_service_reports', 'tech_intake_records', 'tech_incident_reports', 'service_ratings',
                   'support_messages', 'support_tickets', 'message_attachments', 'messages', 'notifications',
                   'order_items', 'orders', 'contact_inquiries', 'bookings')


def system_deactivated():
    """True while Settings > Deactivate System (maintenance mode) is on."""
    try:
        row = SystemSetting.query.filter_by(setting_key=SYSTEM_DEACTIVATED).first()
        return bool(row and row.value == '1')
    except Exception:
        db.session.rollback()
        return False          # no database yet (fresh install): not deactivated


def _put_setting(key, value, description=None):
    row = SystemSetting.query.filter_by(setting_key=key).first()
    if row:
        row.value, row.updated_at = value, datetime.utcnow()
    else:
        db.session.add(SystemSetting(setting_key=key, value=value, description=description))


def _danger_refused(action):
    """The final check, repeated on the server. None when it passes."""
    data = request.get_json(silent=True) or {}
    if (data.get('phrase') or '').strip() != DANGER_PHRASES[action]:
        return jsonify({'success': False, 'field': 'phrase',
                        'message': f'Type {DANGER_PHRASES[action]} exactly as shown to confirm.'}), 422
    admin = current_account()
    if not admin or not admin.check_password(str(data.get('password') or '')):
        log_activity(session.get('user_id'), 'system_action_refused', f'Wrong password for the Danger Zone action: {action}')
        return jsonify({'success': False, 'field': 'password', 'message': 'That password is not correct.'}), 422
    return None


@app.route('/admin/system/reset-settings', methods=['POST'])
@admin_required
@limiter.limit('10 per 10 minutes')
def admin_system_reset_settings():
    refused = _danger_refused('reset')
    if refused:
        return refused
    # Only what admins can edit is reset; maintenance mode and internal flags stay.
    SystemSetting.query.filter(SystemSetting.setting_key.in_(list(EDITABLE_SETTINGS))).delete(synchronize_session=False)
    for key, value, description in default_system_settings():
        _put_setting(key, value, description)
    db.session.commit()
    log_activity(session.get('user_id'), 'system_reset_settings', 'Reset all settings to their defaults')
    return jsonify({'success': True, 'message': 'All settings were reset to their defaults.'})


@app.route('/admin/system/clear-data', methods=['POST'])
@admin_required
@limiter.limit('10 per 10 minutes')
def admin_system_clear_data():
    refused = _danger_refused('clear')
    if refused:
        return refused
    from models.technician_models import UploadedFile
    from services.upload_service import path_for
    # The files go only once the rows are gone, so a failed delete never leaves records without their files.
    tech_files = [path_for(f) for f in UploadedFile.query.all()]
    message_files = [os.path.join(app.config['MESSAGE_UPLOAD_FOLDER'], a.filename) for a in MessageAttachment.query.all()]
    receipt_files = [os.path.join(app.config['RECEIPT_UPLOAD_FOLDER'], os.path.basename(t.receipt_image))
                     for t in Transaction.query.filter(Transaction.receipt_image.isnot(None)).all()]
    counts = {}
    try:
        db.session.execute(text('UPDATE messages SET parent_id = NULL'))   # messages point at each other
        for table in ACTIVITY_TABLES:
            counts[table] = db.session.execute(text(f'DELETE FROM {table}')).rowcount
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Clear all data failed')
        return jsonify({'success': False, 'message': 'Nothing was deleted: the database refused. Try again.'}), 500
    for path in tech_files + message_files + receipt_files:
        try:
            file_store.removed(path)
        except Exception:
            app.logger.warning('Could not remove %s', path)
    log_activity(session.get('user_id'), 'system_clear_data',
                 f"Cleared all activity data: {counts['bookings']} bookings, {counts['messages']} messages, "
                 f"{counts['support_tickets']} support chats, {counts['orders']} orders, "
                 f"{len(tech_files) + len(message_files) + len(receipt_files)} files")
    return jsonify({'success': True, 'counts': counts,
                    'message': f"All activity was cleared: {counts['bookings']} bookings, {counts['orders']} orders, "
                               f"{counts['messages']} messages and {counts['support_tickets']} support chats. "
                               'Accounts, services, products and settings were kept.'})


@app.route('/admin/system/deactivate', methods=['POST'])
@admin_required
@limiter.limit('10 per 10 minutes')
def admin_system_deactivate():
    refused = _danger_refused('deactivate')
    if refused:
        return refused
    _put_setting(SYSTEM_DEACTIVATED, '1', 'Maintenance mode: only admins can use the system')
    _put_setting(SYSTEM_DEACTIVATED_AT, datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S'))
    _put_setting(SYSTEM_DEACTIVATED_BY, current_account().full_name or 'Admin')
    db.session.commit()
    log_activity(session.get('user_id'), 'system_deactivate', 'Deactivated the system (maintenance mode on)')
    return jsonify({'success': True, 'message': 'The system is deactivated. Customers and technicians now see a '
                                                'maintenance page; admins keep access.'})


@app.route('/admin/system/reactivate', methods=['POST'])
@admin_required
@limiter.limit('10 per 10 minutes')
def admin_system_reactivate():
    refused = _danger_refused('reactivate')
    if refused:
        return refused
    SystemSetting.query.filter(SystemSetting.setting_key.in_(
        [SYSTEM_DEACTIVATED, SYSTEM_DEACTIVATED_AT, SYSTEM_DEACTIVATED_BY])).delete(synchronize_session=False)
    db.session.commit()
    log_activity(session.get('user_id'), 'system_reactivate', 'Reactivated the system (maintenance mode off)')
    return jsonify({'success': True, 'message': 'The system is active again. Customers and technicians can use it.'})


@app.before_request
def _maintenance_gate():
    """Deactivate System (maintenance mode): customers, technicians and visitors get an
    "offline" page. Admins keep full access so they can turn it back on."""
    path = request.path
    if (path.startswith(('/static/', '/admin', '/api/admin/')) or path in ('/logout', '/favicon.ico')
            or session.get('role') == 'admin' or not system_deactivated()):
        return None
    name = (_setting_values('system_name').get('system_name') or 'DEVTech Computer Services')
    message = f'{name} is temporarily offline for maintenance. Please try again later.'
    if path.startswith(('/api/', '/technician/api/')) or request.is_json or \
            request.accept_mimetypes.best == 'application/json':
        return jsonify({'ok': False, 'success': False, 'message': message, 'reason': message}), 503
    resp = make_response(render_template('errors/maintenance.html', name=name, message=message), 503)
    resp.headers['Retry-After'] = '3600'
    return resp


@app.context_processor
def _inject_system_state():
    """system_deactivated() for the admin layout banner and the Settings page."""
    return {'system_deactivated': system_deactivated, 'danger_phrases': DANGER_PHRASES}


# ==================== ERROR HANDLERS ====================

@app.errorhandler(404)
def page_not_found(error):
    return render_template('errors/404.html'), 404

@app.errorhandler(500)
def internal_error(error):
    db.session.rollback()
    return render_template('errors/500.html'), 500

# ==================== INIT DATABASE ====================

def move_legacy_receipts():
    """Receipts used to be saved under static/, where anyone could fetch them.
    Move them to the private folder that receipt_file() serves from."""
    if not os.path.isdir(LEGACY_RECEIPT_FOLDER):
        return
    for name in os.listdir(LEGACY_RECEIPT_FOLDER):
        src = os.path.join(LEGACY_RECEIPT_FOLDER, name)
        dst = os.path.join(app.config['RECEIPT_UPLOAD_FOLDER'], name)
        if os.path.isfile(src) and not os.path.exists(dst):
            shutil.move(src, dst)

CART_STOCK_MIGRATION_KEY = 'cart_stock_released_v1'

def release_reserved_cart_stock():
    """One-time migration. Stock used to be deducted when an item was added to
    a cart; it is now deducted at checkout. Give back what open carts were
    holding, exactly once (guarded by a system_settings flag).
    Returns the number of units released, or None if it already ran."""
    if SystemSetting.query.filter_by(setting_key=CART_STOCK_MIGRATION_KEY).first():
        return None
    released = 0
    open_items = CartItem.query.join(ShoppingCart, CartItem.cart_id == ShoppingCart.id)\
        .filter(ShoppingCart.status == 'active').all()
    for item in open_items:
        product = db.session.get(Product, item.product_id)
        if product and item.quantity and item.quantity > 0:
            product.stock_quantity += item.quantity
            released += item.quantity
    db.session.add(SystemSetting(setting_key=CART_STOCK_MIGRATION_KEY, value=str(released),
                                 description='Units returned to stock when cart reservations were removed'))
    db.session.commit()
    cache.delete('active_products')
    return released

def init_db():
    with app.app_context():
        move_legacy_receipts()
        db.create_all()
        print("Tables created successfully")
        
        # Create messages table
        create_messages_table()
        
        # Create support tickets table
        create_support_tickets_table()
        
        # Update payment_method column
        update_payment_method_column()

        # Self-healing schema patches for columns added after the initial
        # release. Safe to run every startup - each is a no-op once the
        # column/constraint already exists.
        add_receipt_image_column()
        add_service_category_columns()
        add_profile_columns()
        add_workflow_columns()
        add_technician_verification_columns()
        add_booking_device_columns()
        add_shop_delivery_columns()
        add_paymongo_columns()
        add_service_device_column()
        add_support_chat_columns()
        add_service_fee_and_receipt_columns()
        add_id_back_and_address_columns()
        add_email_confirm_column()
        
        # No default admin is ever created here. Create one with
        # `flask --app app create-admin` (or /setup/first-admin with SETUP_TOKEN).
        if not Admin.query.first():
            print("No admin account exists yet. Create one with: flask --app app create-admin")

        # Service categories and services (services/service_catalog.py) for a new database.
        if ServiceCategory.query.count() == 0:
            from services.service_catalog import sync_service_catalog
            sync_service_catalog(db, ServiceCategory, Service)
            print("Default services added successfully!")
        
        # No sample products: the shop's real inventory is added in Admin > Products.

        # Add system settings
        # Add each default that is missing (never overwrites an admin's value).
        # Checked per key, not "table is empty", because migration flags such
        # as CART_STOCK_MIGRATION_KEY also live in this table.
        default_settings = default_system_settings()
        existing_keys = {s.setting_key for s in SystemSetting.query.all()}
        missing = [SystemSetting(setting_key=k, value=v, description=d)
                   for k, v, d in default_settings if k not in existing_keys]
        if missing:
            db.session.add_all(missing)
            print(f"Added {len(missing)} default setting(s).")
        
        db.session.commit()

        released = release_reserved_cart_stock()
        if released:
            print(f"Returned {released} unit(s) held in open carts to product stock.")
        print("Database initialized successfully!")

# ==================== TECHNICIAN BLUEPRINTS ====================
# Registered here (after app, db, csrf, limiter and all models exist) so the
# blueprints can import from this module without a circular-import error.
from blueprints.technician import technician_bp
from blueprints.technician_api import technician_api_bp

app.register_blueprint(technician_bp, url_prefix='/technician')
app.register_blueprint(technician_api_bp, url_prefix='/technician/api')

# CLI: flask --app app create-admin | list-admins | deactivate-admin | activate-admin | ...
register_commands(app)


if __name__ == '__main__':
    with app.app_context():
        init_db()
        
    dev_host = os.environ.get('DEV_HOST', '127.0.0.1')
    # DEV_SSL=1 serves a self-signed HTTPS cert.
    ssl_context = 'adhoc' if os.environ.get('DEV_SSL') == '1' else None
    app.run(debug=app.config['DEBUG'], host=dev_host, port=5000, ssl_context=ssl_context)