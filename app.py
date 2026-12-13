from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import time

from dotenv import load_dotenv
from flask import (Flask, render_template, request, redirect, url_for,
                   flash, session, abort)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect, CSRFError
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
# Set APP_ENV=production on the live site. It switches on HTTPS enforcement,
# HSTS, secure cookies and turns debug mode off.
IS_PROD = os.getenv('APP_ENV') == 'production'

app = Flask(__name__)

secret = os.getenv('SECRET_KEY')
if not secret:
    if IS_PROD:
        # Never fall back to a known key on the live site.
        raise RuntimeError("SECRET_KEY must be set in production")
    secret = 'dev-only-key'
app.config['SECRET_KEY'] = secret

db_url = os.getenv('DATABASE_URL', 'sqlite:///spaza.db')
if db_url.startswith('postgres://'):  # some hosts still use the old prefix
    db_url = db_url.replace('postgres://', 'postgresql://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = db_url

# Secure cookies
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,       # JavaScript cannot read the session cookie
    SESSION_COOKIE_SAMESITE='Lax',      # not sent on cross-site POSTs
    SESSION_COOKIE_SECURE=IS_PROD,      # only sent over HTTPS on the live site
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),  # idle logout
    MAX_CONTENT_LENGTH=1024 * 1024,     # reject request bodies over 1 MB
    WTF_CSRF_TIME_LIMIT=None,           # a till page left open must still submit
)

if IS_PROD:
    # The host terminates HTTPS and tells us via X-Forwarded-* headers.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

db = SQLAlchemy(app)
csrf = CSRFProtect(app)  # every POST form must carry a valid token


# ---------------------------------------------------------------------------
# Security logging (goes to the console, which hosts collect, and to a file)
# ---------------------------------------------------------------------------
security_log = logging.getLogger('spaza.security')
if not security_log.handlers:
    security_log.setLevel(logging.INFO)
    security_log.propagate = False
    _fmt = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    _console = logging.StreamHandler()
    _console.setFormatter(_fmt)
    security_log.addHandler(_console)
    try:  # a file is a bonus: some hosts don't allow writing files
        _log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
        os.makedirs(_log_dir, exist_ok=True)
        _file = RotatingFileHandler(os.path.join(_log_dir, 'security.log'),
                                    maxBytes=1_000_000, backupCount=3, encoding='utf-8')
        _file.setFormatter(_fmt)
        security_log.addHandler(_file)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# HTTPS + security headers
# ---------------------------------------------------------------------------
CSP = ("default-src 'self'; "
       "script-src 'self'; "
       "style-src 'self'; "
       "img-src 'self' data:; "
       "font-src 'self'; "
       "connect-src 'self'; "
       "object-src 'none'; "
       "base-uri 'self'; "
       "form-action 'self'; "
       "frame-ancestors 'none'")


@app.before_request
def force_https():
    if IS_PROD and not request.is_secure and request.path != '/healthz':
        return redirect(request.url.replace('http://', 'https://', 1), code=301)


@app.after_request
def set_security_headers(resp):
    resp.headers['Content-Security-Policy'] = CSP
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['X-Frame-Options'] = 'DENY'
    resp.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    resp.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=(), payment=()'
    resp.headers['Cross-Origin-Opener-Policy'] = 'same-origin'
    resp.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
    if request.endpoint != 'static':
        resp.headers['Cache-Control'] = 'no-store'  # don't cache shop data
    if IS_PROD:
        resp.headers['Strict-Transport-Security'] = 'max-age=31536000'
    return resp


# ---------------------------------------------------------------------------
# Input validation and sanitising helpers
# ---------------------------------------------------------------------------
CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f]')
USERNAME_RE = re.compile(r'^[A-Za-z0-9_.-]{3,30}$')
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128  # stops someone submitting a huge string to burn CPU hashing it
MAX_MONEY = Decimal('100000')
MAX_COUNT = 1_000_000
MAX_STAFF_PER_SHOP = 50


def clean_text(value):
    """Trim, collapse whitespace and strip control characters."""
    value = ' '.join((value or '').split())
    return CONTROL_CHARS.sub('', value)


def safe_log_text(value, max_len=200):
    """Make text safe to write to a log: one line, no quotes, limited length.
    Stops attackers forging log lines with newlines (log injection)."""
    return clean_text(str(value or '')).replace('"', "'")[:max_len]


def parse_int(raw, lo, hi):
    """Whole number in [lo, hi], or None if invalid. ASCII digits only."""
    raw = (raw or '').strip()
    if not re.fullmatch(r'[0-9]{1,9}', raw):
        return None
    n = int(raw)
    return n if lo <= n <= hi else None


def parse_money_cents(raw):
    """A rand amount like '12.50' -> 1250 cents, or None if invalid."""
    try:
        d = Decimal((raw or '').strip())
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0 or d > MAX_MONEY:
        return None
    return int((d * 100).to_integral_value())


def password_error(password):
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
    return None


# Simple in-memory rate limiter (per server process).
_hits = {}


def too_many(bucket, key, limit, window):
    now = time.time()
    k = (bucket, key)
    recent = [t for t in _hits.get(k, []) if now - t < window]
    _hits[k] = recent
    return len(recent) >= limit


def note_hit(bucket, key):
    if len(_hits) > 10000:
        _hits.clear()
    _hits.setdefault((bucket, key), []).append(time.time())


def clear_hits(bucket, key):
    _hits.pop((bucket, key), None)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def utc_now():
    return datetime.now(timezone.utc)


def naive_utc_now():
    # The database stores UTC without a timezone label.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def current_user():
    """The logged-in user, or None. A session stops working the moment the account
    is removed or its password changes (session_version no longer matches)."""
    uid = session.get('user_id')
    if not uid:
        return None
    user = db.session.get(User, uid)
    if user is None or not user.active or session.get('sv') != user.session_version:
        return None
    return user


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            session.clear()
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper


# Permission control: one table says who may do what. Routes ask for a
# permission, never for a role name.
PERMISSIONS = {
    'owner': {'sell', 'manage_items', 'manage_staff', 'view_activity'},
    'staff': {'sell'},
}


def can(permission):
    user = current_user()
    return bool(user and permission in PERMISSIONS.get(user.role, set()))


def permission_required(permission):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            user = current_user()
            if user is None:
                session.clear()
                return redirect(url_for('login'))
            if permission not in PERMISSIONS.get(user.role, set()):
                audit('permission_denied', f"{request.method} {request.path} needs {permission}", user=user)
                abort(403)
            return f(*args, **kwargs)
        return wrapper
    return decorator


@app.context_processor
def inject_user():
    return {'user': current_user(), 'can': can}


# Used to burn the same time whether or not a username exists (no timing leak).
DUMMY_HASH = generate_password_hash('not-a-real-password')


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class Spaza(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    location = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)

    def __repr__(self):
        return f'<Spaza {self.name}>'


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    spaza_id = db.Column(db.Integer, db.ForeignKey('spaza.id'), nullable=False)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(10), nullable=False)  # 'owner' or 'staff'
    active = db.Column(db.Boolean, nullable=False, default=True)  # False = access removed
    session_version = db.Column(db.Integer, nullable=False, default=0)  # bump to log the user out everywhere
    created_at = db.Column(db.DateTime, default=utc_now)

    spaza = db.relationship('Spaza', backref='users')

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def __repr__(self):
        return f'<User {self.username} ({self.role})>'


class Item(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    spaza_id = db.Column(db.Integer, db.ForeignKey('spaza.id'), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    price_cents = db.Column(db.Integer, nullable=False)  # R12.50 stored as 1250
    stock_quantity = db.Column(db.Integer, nullable=False, default=0)
    low_stock_threshold = db.Column(db.Integer, nullable=False, default=5)

    spaza = db.relationship('Spaza', backref='items')

    # Same item name allowed in different shops, but not twice in one shop
    __table_args__ = (db.UniqueConstraint('spaza_id', 'name', name='uq_item_per_spaza'),)

    def is_low_stock(self):
        return self.stock_quantity <= self.low_stock_threshold

    def __repr__(self):
        return f'<Item {self.name}>'


class Sale(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    spaza_id = db.Column(db.Integer, db.ForeignKey('spaza.id'), nullable=False)
    recorded_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    payment_method = db.Column(db.String(10), nullable=False)  # 'cash' or 'card'
    total_cents = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)

    spaza = db.relationship('Spaza', backref='sales')
    user = db.relationship('User', backref='sales')
    lines = db.relationship('SaleItem', backref='sale', cascade='all, delete-orphan')


class SaleItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'), nullable=False)
    item_id = db.Column(db.Integer, db.ForeignKey('item.id'), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    price_cents_at_sale = db.Column(db.Integer, nullable=False)

    item = db.relationship('Item')


class AuditLog(db.Model):
    """Who did what, when, from where. Owners see their own shop's rows only."""
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)
    spaza_id = db.Column(db.Integer, db.ForeignKey('spaza.id'), nullable=True, index=True)
    username = db.Column(db.String(50))
    action = db.Column(db.String(40), nullable=False)
    detail = db.Column(db.String(200))
    ip = db.Column(db.String(45))


AUDIT_RETENTION_DAYS = 180


def audit(action, detail='', user=None, spaza_id=None, username=None):
    """Record a security-relevant event in the log and in the audit table.
    Call it AFTER the main commit, so it never commits half-finished work."""
    if user is None and username is None:
        user = current_user()
    ip = request.remote_addr if request else None
    sid = spaza_id if spaza_id is not None else (user.spaza_id if user else None)
    uname = safe_log_text(username if username is not None else (user.username if user else ''), 50)
    detail = safe_log_text(detail)
    security_log.info('event=%s user="%s" shop=%s ip=%s detail="%s"',
                      action, uname or '-', sid or '-', ip or '-', detail or '-')
    try:
        db.session.add(AuditLog(spaza_id=sid, username=uname or None, action=action,
                                detail=detail or None, ip=ip))
        db.session.commit()
    except Exception:
        db.session.rollback()
        security_log.error('event=audit_write_failed action=%s', action)


def prune_audit():
    cutoff = naive_utc_now() - timedelta(days=AUDIT_RETENTION_DAYS)
    AuditLog.query.filter(AuditLog.created_at < cutoff).delete()
    db.session.commit()


def ensure_schema():
    """Create missing tables and add the two newer user columns to an existing
    database, so you don't have to delete your data."""
    db.create_all()
    cols = {c['name'] for c in inspect(db.engine).get_columns('user')}
    with db.engine.begin() as conn:
        if 'active' not in cols:
            conn.execute(text('ALTER TABLE "user" ADD COLUMN active BOOLEAN NOT NULL DEFAULT TRUE'))
        if 'session_version' not in cols:
            conn.execute(text('ALTER TABLE "user" ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0'))


# ---------------------------------------------------------------------------
# Error pages (no stack traces or internal details shown to users)
# ---------------------------------------------------------------------------
def error_page(code, message):
    return render_template("error.html", code=code, message=message), code


@app.errorhandler(403)
def forbidden(e):
    return error_page(403, "You don't have permission to open this page.")


@app.errorhandler(404)
def not_found(e):
    return error_page(404, "That page doesn't exist.")


@app.errorhandler(413)
def too_large(e):
    return error_page(413, "That request was too large.")


@app.errorhandler(CSRFError)
def csrf_failed(e):
    audit('csrf_failed', f"{request.method} {request.path}")
    return error_page(400, "Your form expired or was invalid. Go back, refresh the page and try again.")


@app.errorhandler(500)
def server_error(e):
    db.session.rollback()
    security_log.error('event=server_error path=%s', safe_log_text(request.path, 100))
    return error_page(500, "Something went wrong on our side. Please try again.")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/healthz")
def healthz():
    # For uptime monitors. Reveals nothing about the app.
    return "ok", 200


@app.route("/")
def home():
    if current_user():
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))


@app.route("/login", methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = clean_text(request.form.get('username'))
        password = request.form.get('password', '')
        ip = request.remote_addr or 'unknown'
        user_key = f"{ip}|{username.lower()}"

        if too_many('login', user_key, 5, 300) or too_many('login-ip', ip, 20, 300):
            security_log.warning('event=login_blocked user="%s" ip=%s', safe_log_text(username, 50), ip)
            return render_template(
                "login.html",
                error="Too many attempts. Please wait a few minutes and try again."), 429

        user = None
        if username and len(password) <= MAX_PASSWORD_LENGTH:
            user = User.query.filter(db.func.lower(User.username) == username.lower()).first()

        # Always run one hash check, so response time doesn't reveal valid usernames.
        password_ok = check_password_hash(user.password_hash if user else DUMMY_HASH,
                                          password[:MAX_PASSWORD_LENGTH])
        if user and password_ok and user.active:
            clear_hits('login', user_key)
            session.clear()  # new session on login (prevents session fixation)
            session.permanent = True
            session['user_id'] = user.id
            session['sv'] = user.session_version
            audit('login_success', user=user)
            return redirect(url_for('dashboard'))

        note_hit('login', user_key)
        note_hit('login-ip', ip)
        if user and password_ok and not user.active:
            audit('login_blocked_removed', "correct password but access was removed", user=user)
        else:
            audit('login_failed', username=username, spaza_id=user.spaza_id if user else None)
        if too_many('login', user_key, 5, 300):
            audit('login_lockout', "5 failed attempts, locked for 5 minutes",
                  username=username, spaza_id=user.spaza_id if user else None)
        return render_template("login.html", error="Wrong username or password")
    return render_template("login.html")


@app.route("/logout", methods=['POST'])  # POST + CSRF token: another site can't log you out
def logout():
    user = current_user()
    if user:
        audit('logout', user=user)
    session.clear()
    return redirect(url_for('login'))


@app.route("/register", methods=['GET', 'POST'])
def register():
    # Public sign-up for a NEW shop owner. The role and the shop are decided here
    # on the server: the form can never choose them.
    if request.method == 'POST':
        ip = request.remote_addr or 'unknown'
        if too_many('register', ip, 5, 3600):
            security_log.warning('event=register_blocked ip=%s', ip)
            return render_template(
                "register.html",
                error="Too many sign-ups from this connection. Try again later."), 429
        note_hit('register', ip)

        shop_name = clean_text(request.form.get('shop_name'))
        location = clean_text(request.form.get('location'))
        username = clean_text(request.form.get('username'))
        password = request.form.get('password', '')
        confirm = request.form.get('confirm', '')

        error = None
        if not shop_name or not location:
            error = "Please fill in the shop name and location."
        elif len(shop_name) > 100 or len(location) > 100:
            error = "Shop name and location must be 100 characters or fewer."
        elif not USERNAME_RE.match(username):
            error = "Username must be 3 to 30 characters: letters, numbers, dot, dash or underscore."
        elif password_error(password):
            error = password_error(password)
        elif password != confirm:
            error = "Passwords do not match."
        elif User.query.filter(db.func.lower(User.username) == username.lower()).first():
            error = "That username is already taken."

        if error:
            return render_template("register.html", error=error)

        try:
            shop = Spaza(name=shop_name, location=location)
            db.session.add(shop)
            db.session.flush()  # gives shop.id without committing yet
            owner = User(spaza_id=shop.id, username=username, role='owner')
            owner.set_password(password)
            db.session.add(owner)
            db.session.commit()  # shop and owner are saved together, or not at all
        except IntegrityError:
            db.session.rollback()
            return render_template("register.html", error="That username is already taken.")

        session.clear()
        session.permanent = True
        session['user_id'] = owner.id
        session['sv'] = owner.session_version
        audit('shop_registered', f"shop '{shop.name}'", user=owner)
        return redirect(url_for('dashboard'))
    return render_template("register.html")


@app.route("/account/password", methods=['GET', 'POST'])
@login_required
def change_password():
    user = current_user()
    if request.method == 'POST':
        limit_key = f"user{user.id}"
        if too_many('pwchange', limit_key, 5, 600):
            return render_template("password.html",
                                   error="Too many attempts. Please wait a few minutes."), 429

        current = request.form.get('current', '')
        new = request.form.get('new', '')
        confirm = request.form.get('confirm', '')

        error = None
        if len(current) > MAX_PASSWORD_LENGTH or not user.check_password(current):
            note_hit('pwchange', limit_key)
            audit('password_change_failed', "wrong current password", user=user)
            error = "Your current password is not correct."
        elif password_error(new):
            error = password_error(new)
        elif new != confirm:
            error = "The new passwords do not match."
        elif new == current:
            error = "Choose a password that is different from your current one."

        if error:
            return render_template("password.html", error=error)

        user.set_password(new)
        user.session_version += 1      # logs this account out on every other device
        db.session.commit()
        session['sv'] = user.session_version  # ...but keeps this device logged in
        audit('password_changed', user=user)
        flash("Password changed. Any other devices were logged out.")
        return redirect(url_for('dashboard'))
    return render_template("password.html")


SA_TZ = timezone(timedelta(hours=2))  # South Africa is UTC+2 all year (no daylight saving)


def to_sa_time(dt, fmt):
    return dt.replace(tzinfo=timezone.utc).astimezone(SA_TZ).strftime(fmt)


def start_of_today_utc():
    # Midnight today in South Africa, converted to UTC (times in the database are UTC)
    now_sa = datetime.now(SA_TZ)
    midnight_sa = now_sa.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight_sa.astimezone(timezone.utc).replace(tzinfo=None)


@app.route("/dashboard")
@login_required
def dashboard():
    user = current_user()
    if not can('manage_items'):  # staff see no reports
        return render_template("dashboard.html", report=None)

    since = start_of_today_utc()

    rows = (db.session.query(Sale.payment_method,
                             db.func.count(Sale.id),
                             db.func.coalesce(db.func.sum(Sale.total_cents), 0))
            .filter(Sale.spaza_id == user.spaza_id, Sale.created_at >= since)
            .group_by(Sale.payment_method)
            .all())

    totals = {'cash': 0, 'card': 0}
    count = 0
    for method, n, cents in rows:
        totals[method] = cents
        count += n

    low_items = (Item.query
                 .filter(Item.spaza_id == user.spaza_id,
                         Item.stock_quantity <= Item.low_stock_threshold)
                 .order_by(Item.stock_quantity)
                 .all())

    recent = (Sale.query
              .filter(Sale.spaza_id == user.spaza_id, Sale.created_at >= since)
              .order_by(Sale.created_at.desc())
              .limit(10)
              .all())
    recent_rows = [{
        'time': to_sa_time(s.created_at, '%H:%M'),
        'by': s.user.username,
        'method': s.payment_method,
        'total_cents': s.total_cents,
    } for s in recent]

    failed_24h = (AuditLog.query
                  .filter(AuditLog.spaza_id == user.spaza_id,
                          AuditLog.action.in_(['login_failed', 'login_lockout', 'login_blocked_removed']),
                          AuditLog.created_at >= naive_utc_now() - timedelta(hours=24))
                  .count())

    report = {
        'cash_cents': totals['cash'],
        'card_cents': totals['card'],
        'total_cents': totals['cash'] + totals['card'],
        'count': count,
        'low_items': low_items,
        'recent': recent_rows,
        'failed_logins_24h': failed_24h,
    }
    return render_template("dashboard.html", report=report)


@app.route("/activity")
@permission_required('view_activity')
def activity():
    user = current_user()
    events = (AuditLog.query
              .filter_by(spaza_id=user.spaza_id)
              .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
              .limit(100)
              .all())
    rows = [{
        'time': to_sa_time(e.created_at, '%Y-%m-%d %H:%M'),
        'who': e.username or '-',
        'action': e.action.replace('_', ' '),
        'detail': e.detail or '',
        'ip': e.ip or '-',
        'alert': e.action in ('login_failed', 'login_lockout', 'permission_denied',
                              'csrf_failed', 'login_blocked_removed', 'password_change_failed'),
    } for e in events]
    since = naive_utc_now() - timedelta(hours=24)
    counts = dict(db.session.query(AuditLog.action, db.func.count(AuditLog.id))
                  .filter(AuditLog.spaza_id == user.spaza_id, AuditLog.created_at >= since,
                          AuditLog.action.in_(['login_failed', 'login_lockout', 'permission_denied', 'csrf_failed']))
                  .group_by(AuditLog.action).all())
    return render_template("activity.html", rows=rows, counts=counts)


@app.route("/items", methods=['GET', 'POST'])
@permission_required('manage_items')
def items():
    user = current_user()
    if request.method == 'POST':
        name = clean_text(request.form.get('name'))
        price_cents = parse_money_cents(request.form.get('price'))
        stock = parse_int(request.form.get('stock'), 0, MAX_COUNT)
        threshold = parse_int(request.form.get('threshold'), 0, MAX_COUNT)

        if not name or len(name) > 100:
            flash("Item name is required and must be 100 characters or fewer.")
        elif price_cents is None:
            flash("Enter a price above R0 and up to R100000, like 12.50.")
        elif stock is None or threshold is None:
            flash("Stock and low-stock level must be whole numbers from 0 to 1000000.")
        elif Item.query.filter_by(spaza_id=user.spaza_id, name=name).first():
            flash("That item already exists in your shop.")
        else:
            try:
                db.session.add(Item(spaza_id=user.spaza_id, name=name,
                                    price_cents=price_cents,
                                    stock_quantity=stock,
                                    low_stock_threshold=threshold))
                db.session.commit()
                audit('item_added', f"{name} at R{price_cents / 100:.2f}, stock {stock}", user=user)
                flash("Item added.")
            except IntegrityError:
                db.session.rollback()
                flash("That item already exists in your shop.")
        return redirect(url_for('items'))

    shop_items = Item.query.filter_by(spaza_id=user.spaza_id).order_by(Item.name).all()
    return render_template("items.html", items=shop_items)


@app.route("/items/<int:item_id>/restock", methods=['POST'])
@permission_required('manage_items')
def restock(item_id):
    user = current_user()
    # filter by spaza_id too, so an owner can't touch another shop's item
    item = Item.query.filter_by(id=item_id, spaza_id=user.spaza_id).first_or_404()
    qty = parse_int(request.form.get('quantity'), 1, MAX_COUNT)
    if qty is None:
        flash("Enter a whole number from 1 to 1000000.")
    elif item.stock_quantity + qty > 10 * MAX_COUNT:
        flash("That would make the stock figure unrealistically large.")
    else:
        item.stock_quantity += qty
        db.session.commit()
        audit('stock_added', f"{item.name} +{qty}", user=user)
        flash(f"Added {qty} to {item.name}.")
    return redirect(url_for('items'))


@app.route("/sales/new", methods=['GET', 'POST'])
@permission_required('sell')
def new_sale():
    user = current_user()
    shop_items = Item.query.filter_by(spaza_id=user.spaza_id).order_by(Item.name).all()

    if request.method == 'POST':
        payment_method = request.form.get('payment_method')
        if payment_method not in ('cash', 'card'):
            flash("Choose cash or card.")
            return redirect(url_for('new_sale'))

        lines = []
        total = 0
        for item in shop_items:  # only this shop's items are ever read from the form
            raw = request.form.get(f'qty_{item.id}', '').strip()
            if raw in ('', '0'):
                continue
            qty = parse_int(raw, 1, MAX_COUNT)
            if qty is None:
                flash(f"Invalid quantity for {item.name}.")
                return redirect(url_for('new_sale'))
            if qty > item.stock_quantity:
                flash(f"Not enough {item.name} in stock (only {item.stock_quantity} left).")
                return redirect(url_for('new_sale'))
            lines.append((item, qty))
            total += item.price_cents * qty  # price comes from the database, never the form

        if not lines:
            flash("Add at least one item.")
            return redirect(url_for('new_sale'))

        try:
            sale = Sale(spaza_id=user.spaza_id, recorded_by=user.id,
                        payment_method=payment_method, total_cents=total)
            db.session.add(sale)
            for item, qty in lines:
                sale.lines.append(SaleItem(item_id=item.id, quantity=qty,
                                           price_cents_at_sale=item.price_cents))
                item.stock_quantity -= qty
            db.session.commit()  # sale, lines and stock change succeed or fail together
        except Exception:
            db.session.rollback()
            flash("Something went wrong. The sale was not saved.")
            return redirect(url_for('new_sale'))

        audit('sale_recorded', f"R{total / 100:.2f} by {payment_method}", user=user)
        flash(f"Sale recorded: R{total / 100:.2f} ({payment_method}).")
        return redirect(url_for('new_sale'))

    return render_template("new_sale.html", items=shop_items)


@app.route("/staff", methods=['GET', 'POST'])
@permission_required('manage_staff')
def staff():
    owner = current_user()
    if request.method == 'POST':
        username = clean_text(request.form.get('username'))
        password = request.form.get('password', '')
        staff_count = User.query.filter_by(spaza_id=owner.spaza_id, role='staff', active=True).count()

        if not USERNAME_RE.match(username):
            flash("Username must be 3 to 30 characters: letters, numbers, dot, dash or underscore.")
        elif password_error(password):
            flash(password_error(password))
        elif staff_count >= MAX_STAFF_PER_SHOP:
            flash(f"You can have at most {MAX_STAFF_PER_SHOP} active staff accounts.")
        elif User.query.filter(db.func.lower(User.username) == username.lower()).first():
            flash("That username is already taken.")
        else:
            try:
                # shop and role come from the logged-in owner, never from the form
                member = User(spaza_id=owner.spaza_id, username=username, role='staff')
                member.set_password(password)
                db.session.add(member)
                db.session.commit()
                audit('staff_created', username, user=owner)
                flash(f"Staff account '{username}' created.")
            except IntegrityError:
                db.session.rollback()
                flash("That username is already taken.")
        return redirect(url_for('staff'))

    team = (User.query.filter_by(spaza_id=owner.spaza_id, role='staff')
            .order_by(User.active.desc(), User.username).all())
    return render_template("staff.html", team=team)


def find_staff_member(member_id):
    """Only staff of the logged-in owner's own shop can be found."""
    owner = current_user()
    return User.query.filter_by(id=member_id, spaza_id=owner.spaza_id, role='staff').first_or_404()


@app.route("/staff/<int:member_id>/remove", methods=['POST'])
@permission_required('manage_staff')
def remove_staff(member_id):
    member = find_staff_member(member_id)
    member.active = False
    member.session_version += 1  # any open session of theirs stops working now
    db.session.commit()
    audit('staff_removed', member.username)
    flash(f"'{member.username}' can no longer log in.")
    return redirect(url_for('staff'))


@app.route("/staff/<int:member_id>/restore", methods=['POST'])
@permission_required('manage_staff')
def restore_staff(member_id):
    member = find_staff_member(member_id)
    member.active = True
    db.session.commit()
    audit('staff_restored', member.username)
    flash(f"'{member.username}' can log in again.")
    return redirect(url_for('staff'))


@app.route("/staff/<int:member_id>/password", methods=['POST'])
@permission_required('manage_staff')
def reset_staff_password(member_id):
    member = find_staff_member(member_id)
    new = request.form.get('password', '')
    if password_error(new):
        flash(password_error(new))
    else:
        member.set_password(new)
        member.session_version += 1
        db.session.commit()
        audit('staff_password_reset', member.username)
        flash(f"New password set for '{member.username}'.")
    return redirect(url_for('staff'))


# ---------------------------------------------------------------------------
# Seed data (made-up test data only)
# ---------------------------------------------------------------------------
def seed():
    if Spaza.query.first():
        return  # already seeded

    shop = Spaza(name='Test Spaza', location='Vereeniging')
    db.session.add(shop)
    db.session.commit()  # commit so shop.id exists

    owner = User(spaza_id=shop.id, username='owner1', role='owner')
    owner.set_password('owner123')
    staff_user = User(spaza_id=shop.id, username='staff1', role='staff')
    staff_user.set_password('staff123')
    db.session.add_all([owner, staff_user])

    db.session.add_all([
        Item(spaza_id=shop.id, name='Bread', price_cents=1800, stock_quantity=20),
        Item(spaza_id=shop.id, name='Milk 1L', price_cents=2200, stock_quantity=15),
        Item(spaza_id=shop.id, name='Airtime R10', price_cents=1000, stock_quantity=50),
    ])
    db.session.commit()


with app.app_context():
    ensure_schema()
    seed()
    prune_audit()


if __name__ == '__main__':
    app.run(debug=not IS_PROD)  # debug mode is never on in production
