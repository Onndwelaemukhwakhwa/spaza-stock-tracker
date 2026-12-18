from datetime import datetime, time as dtime, timezone, timedelta, UTC
from decimal import Decimal, InvalidOperation
from functools import wraps
import csv
import hashlib
import io
import ipaddress
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import re
import secrets

import click
from dotenv import load_dotenv
from flask import (Flask, render_template, request, redirect, url_for,
                   flash, session, abort, Response)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect, CSRFError
from sqlalchemy import inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash

load_dotenv()


# ---------------------------------------------------------------------------
# Configuration (fails CLOSED: anything unclear stops the app instead of
# quietly running with weaker settings)
# ---------------------------------------------------------------------------
def env(name, default=''):
    """Read an environment variable; empty counts as unset."""
    return (os.getenv(name) or default).strip()


def env_list(name):
    return [x.strip().lower() for x in env(name).split(',') if x.strip()]


APP_ENV = env('APP_ENV', 'development').lower()
if APP_ENV not in ('development', 'production', 'testing'):
    raise RuntimeError("APP_ENV must be 'development', 'production' or 'testing'")
IS_PROD = APP_ENV == 'production'

# If we are clearly running on a hosting platform but APP_ENV was forgotten,
# refuse to start rather than silently running in development mode.
HOSTING_MARKERS = ('RENDER', 'DYNO', 'RAILWAY_ENVIRONMENT', 'FLY_APP_NAME',
                   'K_SERVICE', 'WEBSITE_SITE_NAME', 'VERCEL')
if not IS_PROD and any(os.getenv(k) for k in HOSTING_MARKERS):
    raise RuntimeError("This looks like a hosting platform, but APP_ENV is not "
                       "'production'. Set APP_ENV=production.")

WEAK_SECRETS = {'dev-only-key', 'changeme', 'change-me', 'secret', 'password'}
secret_key = env('SECRET_KEY')
if IS_PROD:
    if len(secret_key) < 32 or secret_key.lower() in WEAK_SECRETS:
        raise RuntimeError("In production SECRET_KEY must be a random value of "
                           "at least 32 characters (python -c \"import secrets; "
                           "print(secrets.token_hex(32))\")")
else:
    secret_key = secret_key or 'dev-only-key'

# The only host names this site answers to. Redirects always go to the first one,
# so a forged Host header can never send visitors to another domain.
ALLOWED_HOSTS = env_list('ALLOWED_HOSTS')
if env('RENDER_EXTERNAL_HOSTNAME').lower() not in ALLOWED_HOSTS and env('RENDER_EXTERNAL_HOSTNAME'):
    ALLOWED_HOSTS.append(env('RENDER_EXTERNAL_HOSTNAME').lower())
if IS_PROD and not ALLOWED_HOSTS:
    raise RuntimeError("In production set ALLOWED_HOSTS to your site's domain, "
                       "e.g. ALLOWED_HOSTS=myapp.onrender.com")

# How many reverse proxies sit in front of the app (Render uses 1).
PROXY_HOPS = int(env('PROXY_HOPS', '1'))

REGISTRATION_CODE = env('REGISTRATION_CODE')                 # optional invite code
MAX_NEW_SHOPS_PER_DAY = int(env('MAX_NEW_SHOPS_PER_DAY', '50'))

app = Flask(__name__)
app.config['SECRET_KEY'] = secret_key

db_url = env('DATABASE_URL', 'sqlite:///spaza.db')
if db_url.startswith('postgres://'):  # some hosts still use the old prefix
    db_url = 'postgresql://' + db_url[len('postgres://'):]
if db_url.startswith('postgresql://'):  # use the psycopg 3 driver
    db_url = 'postgresql+psycopg://' + db_url[len('postgresql://'):]
if db_url.startswith('postgresql'):
    # Clear messages instead of a wall of driver errors when this is set up wrongly.
    if '@host/' in db_url or '/dbname' in db_url:
        raise RuntimeError("DATABASE_URL still contains the example text (user:password@host/dbname). "
                           "On your own computer delete the DATABASE_URL line from .env: SQLite is "
                           "then used automatically. Only set it on the live site.")
    # Safety net: development mode must never touch a database that lives somewhere else
    # (for example the live site's database pasted into a local .env by mistake).
    db_host = make_url(db_url).host
    if (not IS_PROD and db_host not in (None, '', 'localhost', '127.0.0.1', '::1')
            and env('ALLOW_REMOTE_DB_IN_DEV').lower() != 'true'):
        raise RuntimeError(f"Development mode refuses to use a database that is not on this computer "
                           f"(host: {db_host}). On your own computer delete the DATABASE_URL line from .env "
                           f"(SQLite is then used). Only the live site, with APP_ENV=production, uses PostgreSQL.")
    try:
        import psycopg  # noqa: F401  (the PostgreSQL driver)
    except Exception as exc:
        raise RuntimeError("The PostgreSQL driver could not be loaded on this computer "
                           f"({exc}). If this is your own computer, delete the DATABASE_URL line from "
                           ".env: SQLite is then used automatically. On Render the driver works normally.") from exc
app.config['SQLALCHEMY_DATABASE_URI'] = db_url
if db_url.startswith('sqlite'):
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'connect_args': {'timeout': 20}}
else:
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True}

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
    # Trust exactly PROXY_HOPS proxies for the client address and the https flag.
    # We deliberately do NOT trust X-Forwarded-Host.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=PROXY_HOPS, x_proto=1)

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
# Input validation and sanitising helpers
# ---------------------------------------------------------------------------
CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f]')
USERNAME_RE = re.compile(r'^[A-Za-z0-9_.-]{3,30}$')
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128  # stops someone submitting a huge string to burn CPU hashing it
MAX_MONEY = Decimal('100000')
MAX_COUNT = 1_000_000
MAX_STOCK = 10 * MAX_COUNT
MAX_STAFF_PER_SHOP = 50
MAX_REPORT_DAYS = 92          # longest date range a report or export may cover
MAX_EXPORT_ROWS = 50_000
PAGE_SIZE = 25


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
    """A rand amount with at most 2 decimals, like '12.50' -> 1250 cents, or None."""
    try:
        d = Decimal((raw or '').strip())
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0 or d > MAX_MONEY:
        return None
    if d.normalize().as_tuple().exponent < -2:  # more than 2 decimal places
        return None
    return int((d * 100).to_integral_value())


def parse_signed_int(raw, lo, hi):
    """Whole number (may be negative) in [lo, hi], or None if invalid."""
    raw = (raw or '').strip()
    if not re.fullmatch(r'-?[0-9]{1,9}', raw):
        return None
    n = int(raw)
    return n if lo <= n <= hi else None


def parse_optional_money(raw):
    """(ok, cents). Blank is fine and means 'not given'. Otherwise the amount must be valid."""
    if not (raw or '').strip():
        return True, None
    cents = parse_money_cents(raw)
    return (cents is not None), cents


def parse_date(raw):
    """A YYYY-MM-DD date, or None."""
    raw = (raw or '').strip()
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', raw):
        return None
    try:
        return datetime.strptime(raw, '%Y-%m-%d').date()
    except ValueError:
        return None


def csv_safe(value):
    """Stop spreadsheet formula injection: a cell that starts with = + - @ would run as a formula in Excel."""
    if isinstance(value, str) and value[:1] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + value
    return value


def like_pattern(text_):
    """Turn what someone typed in a search box into a safe LIKE pattern."""
    escaped = text_.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return f'%{escaped}%'


def password_error(password):
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
    return None


def client_ip():
    """The caller's address, validated so garbage can't reach the logs or limiter."""
    try:
        return str(ipaddress.ip_address(request.remote_addr or ''))
    except ValueError:
        return 'invalid'


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def utc_now():
    return datetime.now(UTC)


def naive_utc_now():
    # The database stores UTC without a timezone label.
    return datetime.now(UTC).replace(tzinfo=None)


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
    'owner': {'sell', 'manage_items', 'manage_staff', 'view_activity',
              'view_reports', 'refund_sales', 'export_data'},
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
    created_at = db.Column(db.DateTime, default=naive_utc_now)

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
    created_at = db.Column(db.DateTime, default=naive_utc_now)

    spaza = db.relationship('Spaza', backref='users')

    __table_args__ = (
        # "Owner1" and "owner1" are the same person: enforced by the database itself.
        db.Index('uq_user_username_lower', db.func.lower(username), unique=True),
        db.CheckConstraint("role IN ('owner', 'staff')", name='ck_user_role'),
    )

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
    cost_cents = db.Column(db.Integer, nullable=True)             # what the shop pays per unit (optional)
    active = db.Column(db.Boolean, nullable=False, default=True)  # False = archived: hidden but kept for history

    spaza = db.relationship('Spaza', backref='items')

    __table_args__ = (
        # Same item name allowed in different shops, but not twice in one shop
        db.UniqueConstraint('spaza_id', 'name', name='uq_item_per_spaza'),
        db.CheckConstraint('cost_cents IS NULL OR cost_cents > 0', name='ck_item_cost_positive'),
        db.CheckConstraint('price_cents > 0', name='ck_item_price_positive'),
        db.CheckConstraint('stock_quantity >= 0', name='ck_item_stock_not_negative'),
        db.CheckConstraint('low_stock_threshold >= 0', name='ck_item_threshold_not_negative'),
    )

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
    created_at = db.Column(db.DateTime, default=naive_utc_now)
    status = db.Column(db.String(10), nullable=False, default='completed')   # 'completed' or 'refunded'
    refunded_at = db.Column(db.DateTime, nullable=True)
    refunded_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    refund_reason = db.Column(db.String(200), nullable=True)

    spaza = db.relationship('Spaza', backref='sales')
    user = db.relationship('User', backref='sales', foreign_keys=[recorded_by])
    lines = db.relationship('SaleItem', backref='sale', cascade='all, delete-orphan')

    __table_args__ = (
        db.Index('ix_sale_shop_time', 'spaza_id', 'created_at'),
        db.CheckConstraint("status IN ('completed', 'refunded')", name='ck_sale_status'),
        db.CheckConstraint("payment_method IN ('cash', 'card')", name='ck_sale_payment_method'),
        db.CheckConstraint('total_cents > 0', name='ck_sale_total_positive'),
    )


class SaleItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'), nullable=False)
    item_id = db.Column(db.Integer, db.ForeignKey('item.id'), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    price_cents_at_sale = db.Column(db.Integer, nullable=False)
    cost_cents_at_sale = db.Column(db.Integer, nullable=True)    # the unit cost when it was sold (for profit)

    item = db.relationship('Item')

    __table_args__ = (
        db.CheckConstraint('cost_cents_at_sale IS NULL OR cost_cents_at_sale > 0', name='ck_saleitem_cost_positive'),
        db.CheckConstraint('quantity > 0', name='ck_saleitem_quantity_positive'),
        db.CheckConstraint('price_cents_at_sale > 0', name='ck_saleitem_price_positive'),
    )


class StockMovement(db.Model):
    """Every change to an item's stock: what, how many, why, who and the balance afterwards."""
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, nullable=False, default=naive_utc_now)
    spaza_id = db.Column(db.Integer, db.ForeignKey('spaza.id'), nullable=False)
    item_id = db.Column(db.Integer, db.ForeignKey('item.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'), nullable=True)
    kind = db.Column(db.String(12), nullable=False)       # initial, sale, refund, restock, adjustment
    quantity_change = db.Column(db.Integer, nullable=False)
    stock_after = db.Column(db.Integer, nullable=False)
    cost_cents = db.Column(db.Integer, nullable=True)     # total paid, for restocks
    note = db.Column(db.String(200), nullable=True)

    item = db.relationship('Item')
    user = db.relationship('User')

    __table_args__ = (
        db.Index('ix_movement_shop_time', 'spaza_id', 'created_at'),
        db.Index('ix_movement_item_time', 'item_id', 'created_at'),
        db.CheckConstraint("kind IN ('initial', 'sale', 'refund', 'restock', 'adjustment')", name='ck_movement_kind'),
        db.CheckConstraint('quantity_change <> 0', name='ck_movement_change_nonzero'),
        db.CheckConstraint('stock_after >= 0', name='ck_movement_balance_not_negative'),
        db.CheckConstraint('cost_cents IS NULL OR cost_cents >= 0', name='ck_movement_cost_not_negative'),
    )


class AuditLog(db.Model):
    """Who did what, when, from where. Owners see their own shop's rows only."""
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=naive_utc_now, index=True)
    spaza_id = db.Column(db.Integer, db.ForeignKey('spaza.id'), nullable=True, index=True)
    username = db.Column(db.String(50))
    action = db.Column(db.String(40), nullable=False)
    detail = db.Column(db.String(200))
    ip = db.Column(db.String(45))


class RateLimitHit(db.Model):
    """One row per counted attempt. Shared by every worker; old rows are deleted."""
    id = db.Column(db.Integer, primary_key=True)
    bucket = db.Column(db.String(30), nullable=False)
    key = db.Column(db.String(64), nullable=False)       # hash, so long or odd input is harmless
    created_at = db.Column(db.DateTime, nullable=False, default=naive_utc_now)

    __table_args__ = (db.Index('ix_rate_limit_lookup', 'bucket', 'key', 'created_at'),)


# ---------------------------------------------------------------------------
# Rate limiting (stored in the database, so it works across all workers,
# survives restarts and cannot grow in memory)
# ---------------------------------------------------------------------------
RATE_LIMIT_KEEP = timedelta(hours=2)  # longer than the longest window we use


def _rate_key(key):
    return hashlib.sha256(str(key).encode('utf-8', 'replace')).hexdigest()[:40]


def too_many(bucket, key, limit, window):
    since = naive_utc_now() - timedelta(seconds=window)
    count = (db.session.query(db.func.count(RateLimitHit.id))
             .filter(RateLimitHit.bucket == bucket,
                     RateLimitHit.key == _rate_key(key),
                     RateLimitHit.created_at >= since)
             .scalar())
    return count >= limit


def note_hit(bucket, key):
    try:
        db.session.add(RateLimitHit(bucket=bucket, key=_rate_key(key)))
        db.session.commit()
    except Exception:
        db.session.rollback()
        security_log.exception('event=rate_limit_write_failed bucket=%s', bucket)
    if secrets.randbelow(50) == 0:  # tidy up now and then
        prune_rate_limits()


def clear_hits(bucket, key):
    try:
        RateLimitHit.query.filter_by(bucket=bucket, key=_rate_key(key)).delete()
        db.session.commit()
    except Exception:
        db.session.rollback()


def prune_rate_limits():
    try:
        RateLimitHit.query.filter(RateLimitHit.created_at < naive_utc_now() - RATE_LIMIT_KEEP).delete()
        db.session.commit()
    except Exception:
        db.session.rollback()


# ---------------------------------------------------------------------------
# Audit trail
# ---------------------------------------------------------------------------
AUDIT_RETENTION_DAYS = 180
audit_failures = 0  # how many audit writes have failed since this process started


def audit(action, detail='', user=None, spaza_id=None, username=None):
    """Record a security-relevant event in the log and in the audit table.
    Call it AFTER the main commit, so it never commits half-finished work."""
    global audit_failures
    if user is None and username is None:
        user = current_user()
    ip = client_ip() if request else None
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
        audit_failures += 1
        # ERROR with the traceback: set an alert on "audit_write_failed" in your host's logs.
        security_log.exception('event=audit_write_failed action=%s failures_since_start=%s',
                               action, audit_failures)


def prune_audit():
    cutoff = naive_utc_now() - timedelta(days=AUDIT_RETENTION_DAYS)
    AuditLog.query.filter(AuditLog.created_at < cutoff).delete()
    db.session.commit()
    prune_rate_limits()


# ---------------------------------------------------------------------------
# Atomic stock changes: the database itself checks and changes the number in
# ONE statement, so two cashiers (or two workers) can never oversell.
# ---------------------------------------------------------------------------
def deduct_stock(item_id, spaza_id, qty):
    """Take qty off an item's stock. Returns False, changing nothing, if there is not enough."""
    result = db.session.execute(
        update(Item)
        .where(Item.id == item_id, Item.spaza_id == spaza_id, Item.stock_quantity >= qty)
        .values(stock_quantity=Item.stock_quantity - qty)
        .execution_options(synchronize_session=False))
    return result.rowcount == 1


def add_stock(item_id, spaza_id, qty):
    """Add qty to an item's stock. Returns False, changing nothing, if it would pass the limit."""
    result = db.session.execute(
        update(Item)
        .where(Item.id == item_id, Item.spaza_id == spaza_id, Item.stock_quantity + qty <= MAX_STOCK)
        .values(stock_quantity=Item.stock_quantity + qty)
        .execution_options(synchronize_session=False))
    return result.rowcount == 1


def apply_stock_change(item_id, spaza_id, delta, kind, user_id=None, sale_id=None, note=None, cost_cents=None):
    """Change stock atomically AND write the stock-movement record in the same transaction.
    Returns False (changing nothing) if the change is not allowed. The caller commits."""
    if delta == 0:
        return False
    ok = deduct_stock(item_id, spaza_id, -delta) if delta < 0 else add_stock(item_id, spaza_id, delta)
    if not ok:
        return False
    # Our UPDATE holds the row lock until commit, so this is exactly the balance after our change.
    balance = db.session.execute(select(Item.stock_quantity).where(Item.id == item_id)).scalar_one()
    db.session.add(StockMovement(spaza_id=spaza_id, item_id=item_id, user_id=user_id, sale_id=sale_id,
                                 kind=kind, quantity_change=delta, stock_after=balance,
                                 cost_cents=cost_cents, note=note))
    return True


# ---------------------------------------------------------------------------
# Database set-up (kept OUT of normal request handling and worker start-up)
# ---------------------------------------------------------------------------
def ensure_schema():
    """Create missing tables, add newer columns to an older database, and make sure the
    extra indexes exist. Safe to run again and again."""
    db.create_all()
    timestamp = 'TIMESTAMP' if db.engine.dialect.name == 'postgresql' else 'DATETIME'
    wanted = {
        'user': {'active': 'BOOLEAN NOT NULL DEFAULT TRUE',
                 'session_version': 'INTEGER NOT NULL DEFAULT 0'},
        'item': {'cost_cents': 'INTEGER',
                 'active': 'BOOLEAN NOT NULL DEFAULT TRUE'},
        'sale': {'status': "VARCHAR(10) NOT NULL DEFAULT 'completed'",
                 'refunded_at': timestamp, 'refunded_by': 'INTEGER', 'refund_reason': 'VARCHAR(200)'},
        'sale_item': {'cost_cents_at_sale': 'INTEGER'},
    }
    with db.engine.begin() as conn:
        insp = inspect(conn)
        for table, columns in wanted.items():
            existing = {c['name'] for c in insp.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {name} {ddl}'))
    try:
        with db.engine.begin() as conn:
            conn.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_user_username_lower '
                              'ON "user" (lower(username))'))
    except Exception:
        security_log.exception('event=username_index_failed (are there usernames that differ only by capitals?)')
    with db.engine.begin() as conn:
        conn.execute(text('CREATE INDEX IF NOT EXISTS ix_sale_shop_time ON sale (spaza_id, created_at)'))


_schema_ok = False


def schema_ready():
    global _schema_ok
    if _schema_ok:
        return True
    insp = inspect(db.engine)
    tables = ('user', 'spaza', 'item', 'sale', 'sale_item', 'audit_log', 'rate_limit_hit', 'stock_movement')
    ok = all(insp.has_table(t_) for t_ in tables)
    if ok:
        ok = ('active' in {c['name'] for c in insp.get_columns('user')}
              and 'active' in {c['name'] for c in insp.get_columns('item')}
              and 'status' in {c['name'] for c in insp.get_columns('sale')})
    _schema_ok = ok
    return ok


DEFAULT_DEMO_PASSWORDS = {'owner123', 'staff123'}


DEMO_ITEMS = [  # name, price, cost, stock the shop ends up with
    ('Bread', 1800, 1400, 20),
    ('Milk 1L', 2200, 1800, 15),
    ('Airtime R10', 1000, 900, 50),
]


def _seed_demo_history(shop, owner, staff_user, items):
    """Fourteen days of made-up trading so reports and history have something to show.
    The stock numbers are built backwards, so each item ends on exactly its normal demo level."""
    rng = random.Random(2026)  # nosec B311 - only invents made-up demo sales; never used for anything secret
    today = datetime.now(SA_TZ).date()
    sales = []
    for days_ago in range(14, 0, -1):
        day = today - timedelta(days=days_ago)
        for _ in range(rng.randint(2, 6)):
            when_sa = datetime.combine(day, dtime(rng.randint(7, 19), rng.randint(0, 59)), tzinfo=SA_TZ)
            lines = [(rng.choice(items), rng.randint(1, 3)) for _ in range(rng.randint(1, 2))]
            merged = {}
            for item, qty in lines:
                merged[item.id] = (item, merged.get(item.id, (item, 0))[1] + qty)
            sales.append({'when': when_sa.astimezone(UTC).replace(tzinfo=None),
                          'lines': list(merged.values()),
                          'method': 'cash' if rng.random() < 0.6 else 'card',
                          'by': rng.choice([owner, staff_user, staff_user]),
                          'refunded': False})
    rng.choice(sales[3:])['refunded'] = True            # one sale was taken back by the owner
    restock_item, restock_qty, restock_cost = items[0], 10, 14000   # a Bread delivery, R140.00 in total
    restock_when = (datetime.combine(today - timedelta(days=7), dtime(9, 0), tzinfo=SA_TZ)
                    .astimezone(UTC).replace(tzinfo=None))

    sold = {i.id: 0 for i in items}
    for sale in sales:
        if not sale['refunded']:
            for item, qty in sale['lines']:
                sold[item.id] += qty
    base = {i.id: i.stock_quantity for i in items}
    opening = {i.id: base[i.id] + sold[i.id] - (restock_qty if i.id == restock_item.id else 0) for i in items}
    start_time = (datetime.combine(today - timedelta(days=15), dtime(8, 0), tzinfo=SA_TZ)
                  .astimezone(UTC).replace(tzinfo=None))

    events = []   # (time, tie-break, item, delta, kind, sale, note, cost)
    for item in items:
        events.append((start_time, 0, item, opening[item.id], 'initial', None, 'Opening stock', None))
    events.append((restock_when, 1, restock_item, restock_qty, 'restock', None, 'Supplier: Makro', restock_cost))
    created = []
    for sale in sales:
        total = sum(q * i.price_cents for i, q in sale['lines'])
        row = Sale(spaza_id=shop.id, recorded_by=sale['by'].id, payment_method=sale['method'],
                   total_cents=total, created_at=sale['when'])
        for item, qty in sale['lines']:
            row.lines.append(SaleItem(item_id=item.id, quantity=qty, price_cents_at_sale=item.price_cents,
                                      cost_cents_at_sale=item.cost_cents))
        if sale['refunded']:
            row.status, row.refunded_by = 'refunded', owner.id
            row.refunded_at = sale['when'] + timedelta(hours=1)
            row.refund_reason = 'Customer returned the goods'
        db.session.add(row)
        created.append((sale, row))
    db.session.flush()
    for sale, row in created:
        for item, qty in sale['lines']:
            events.append((sale['when'], 2, item, -qty, 'sale', row, None, None))
            if sale['refunded']:
                events.append((row.refunded_at, 3, item, qty, 'refund', row, row.refund_reason, None))
    events.sort(key=lambda e: (e[0], e[1]))
    balance = {i.id: 0 for i in items}
    for when, _, item, delta, kind, row, note, cost in events:
        balance[item.id] += delta
        db.session.add(StockMovement(created_at=when, spaza_id=shop.id, item_id=item.id,
                                     user_id=(row.refunded_by if kind == 'refund' else row.recorded_by) if row else owner.id,
                                     sale_id=row.id if row else None, kind=kind, quantity_change=delta,
                                     stock_after=balance[item.id], cost_cents=cost, note=note))
    for item in items:
        if balance[item.id] != base[item.id]:   # the books must balance by construction
            raise RuntimeError(f"demo history does not add up for {item.name}")


def seed_demo(owner_password, staff_password, with_history=False):
    """Create the demo shop with an owner and a staff login. Does nothing if owner1 already exists."""
    if User.query.filter(db.func.lower(User.username) == 'owner1').first():
        return False
    shop = Spaza(name='Test Spaza', location='Vereeniging')
    db.session.add(shop)
    db.session.commit()  # commit so shop.id exists

    owner = User(spaza_id=shop.id, username='owner1', role='owner')
    owner.set_password(owner_password)
    staff_user = User(spaza_id=shop.id, username='staff1', role='staff')
    staff_user.set_password(staff_password)
    db.session.add_all([owner, staff_user])
    items = [Item(spaza_id=shop.id, name=name, price_cents=price, cost_cents=cost, stock_quantity=stock)
             for name, price, cost, stock in DEMO_ITEMS]
    db.session.add_all(items)
    db.session.commit()
    if with_history:
        _seed_demo_history(shop, owner, staff_user, items)
    else:
        for item in items:
            db.session.add(StockMovement(spaza_id=shop.id, item_id=item.id, user_id=owner.id, kind='initial',
                                         quantity_change=item.stock_quantity, stock_after=item.stock_quantity,
                                         note='Opening stock'))
    db.session.commit()
    return True


@app.cli.command('init-db')
def init_db_command():
    """Create or upgrade the tables. Run once before starting the server."""
    ensure_schema()
    click.echo('Database is ready.')


@app.cli.command('seed-demo')
@click.option('--with-history', is_flag=True, help='Also create 14 days of made-up sales, one refund and a stock delivery.')
def seed_demo_command(with_history):
    """Create the demo owner1/staff1 logins (passwords come from the environment)."""
    owner_pw, staff_pw = env('DEMO_OWNER_PASSWORD'), env('DEMO_STAFF_PASSWORD')
    if IS_PROD:
        for label, pw in (('DEMO_OWNER_PASSWORD', owner_pw), ('DEMO_STAFF_PASSWORD', staff_pw)):
            if len(pw) < 12 or pw in DEFAULT_DEMO_PASSWORDS:
                raise click.ClickException(f"In production {label} must be set to a unique password "
                                           f"of at least 12 characters.")
    else:
        owner_pw, staff_pw = owner_pw or 'owner123', staff_pw or 'staff123'
    created = seed_demo(owner_pw, staff_pw, with_history=with_history)
    click.echo('Demo accounts created.' if created else 'Demo accounts already exist; nothing changed.')


@app.cli.command('prune-audit')
def prune_audit_command():
    """Delete audit and rate-limit rows that are past their retention period."""
    prune_audit()
    click.echo('Old rows removed.')


# Convenience for local development only: create the tables and demo logins on start.
AUTO_INIT_DB = env('AUTO_INIT_DB', 'false' if IS_PROD else 'true').lower() == 'true'
if AUTO_INIT_DB:
    with app.app_context():
        ensure_schema()
        if not IS_PROD and db_url.startswith('sqlite'):
            # Known passwords, so ONLY ever into a throw-away local SQLite file, never into PostgreSQL.
            seed_demo('owner123', 'staff123')
        prune_audit()
    _schema_ok = True


# ---------------------------------------------------------------------------
# Request gates: allowed hosts, HTTPS, database ready
# ---------------------------------------------------------------------------
@app.before_request
def check_host():
    if IS_PROD and ALLOWED_HOSTS and request.path != '/healthz':   # not enforced on a developer's own computer
        host = (request.host or '').split(':')[0].lower()
        if host not in ALLOWED_HOSTS:
            security_log.warning('event=host_rejected host="%s"', safe_log_text(host, 100))
            return "Bad request", 400


@app.before_request
def force_https():
    if IS_PROD and not request.is_secure and request.path != '/healthz':
        # Always the configured domain: never anything taken from the incoming Host header.
        target = f"https://{ALLOWED_HOSTS[0]}{request.full_path}".rstrip('?')
        return redirect(target, code=301)


@app.before_request
def database_ready():
    if request.path == '/healthz' or schema_ready():
        return None
    security_log.critical("event=database_not_initialised run: flask --app app init-db")
    return "Service temporarily unavailable", 503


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
        ip = client_ip()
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


def render_register(error=None, status=200):
    return render_template("register.html", error=error, needs_code=bool(REGISTRATION_CODE)), status


@app.route("/register", methods=['GET', 'POST'])
def register():
    # Public sign-up for a NEW shop owner. The role and the shop are decided here
    # on the server: the form can never choose them.
    if request.method == 'POST':
        ip = client_ip()
        if too_many('register', ip, 5, 3600):
            security_log.warning('event=register_blocked ip=%s', ip)
            return render_register("Too many sign-ups from this connection. Try again later.", 429)
        note_hit('register', ip)

        if request.form.get('website'):  # hidden field: only bots fill it in
            audit('register_bot_blocked', "honeypot field was filled in", username='-')
            return render_register("Could not create the account.", 400)

        if REGISTRATION_CODE and not secrets.compare_digest(
                request.form.get('invite_code', '').encode(), REGISTRATION_CODE.encode()):
            audit('register_bad_code', username='-')
            return render_register("That invite code is not valid.", 403)

        new_today = Spaza.query.filter(Spaza.created_at >= naive_utc_now() - timedelta(hours=24)).count()
        if new_today >= MAX_NEW_SHOPS_PER_DAY:
            security_log.warning('event=register_daily_cap_reached')
            return render_register("New registrations are paused for today. Please try again tomorrow.", 503)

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
            return render_register(error)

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
            return render_register("That username is already taken.")

        session.clear()
        session.permanent = True
        session['user_id'] = owner.id
        session['sv'] = owner.session_version
        audit('shop_registered', f"shop '{shop.name}'", user=owner)
        return redirect(url_for('dashboard'))
    return render_register()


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
    return dt.replace(tzinfo=UTC).astimezone(SA_TZ).strftime(fmt)


def start_of_today_utc():
    # Midnight today in South Africa, converted to UTC (times in the database are UTC)
    now_sa = datetime.now(SA_TZ)
    midnight_sa = now_sa.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight_sa.astimezone(UTC).replace(tzinfo=None)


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
            .filter(Sale.spaza_id == user.spaza_id, Sale.created_at >= since,
                    Sale.status == 'completed')
            .group_by(Sale.payment_method)
            .all())

    totals = {'cash': 0, 'card': 0}
    count = 0
    for method, n, cents in rows:
        totals[method] = int(cents)
        count += n

    low_items = (Item.query
                 .filter(Item.spaza_id == user.spaza_id, Item.active.is_(True),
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
        'status': s.status,
        'id': s.id,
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


# ---------------------------------------------------------------------------
# Items, stock, sales, refunds, reports and exports
# ---------------------------------------------------------------------------
@app.template_filter('rand')
def rand_filter(cents):
    """Show a number of cents as rand, e.g. 1250 -> R12.50."""
    return f"R{(cents or 0) / 100:.2f}"


def shop_item_or_404(item_id, active=None):
    """Only items of the logged-in user's own shop can be found."""
    user = current_user()
    query = Item.query.filter_by(id=item_id, spaza_id=user.spaza_id)
    if active is not None:
        query = query.filter(Item.active.is_(active))
    return query.first_or_404()


def page_number(pages):
    return min(parse_int(request.args.get('page'), 1, 100000) or 1, pages)


def page_count(total, per_page=PAGE_SIZE):
    return max(1, -(-total // per_page))


def movement_rows(movements):
    labels = {'initial': 'Opening stock', 'sale': 'Sale', 'refund': 'Refund', 'restock': 'Restock',
              'adjustment': 'Adjustment'}
    return [{'time': to_sa_time(m.created_at, '%Y-%m-%d %H:%M'), 'item': m.item.name if m.item else '',
             'kind': labels.get(m.kind, m.kind), 'change': m.quantity_change, 'after': m.stock_after,
             'who': m.user.username if m.user else '-', 'note': m.note or '', 'cost_cents': m.cost_cents,
             'sale_id': m.sale_id} for m in movements]


@app.route("/items", methods=['GET', 'POST'])
@permission_required('manage_items')
def items():
    user = current_user()
    if request.method == 'POST':
        name = clean_text(request.form.get('name'))
        price_cents = parse_money_cents(request.form.get('price'))
        cost_ok, cost_cents = parse_optional_money(request.form.get('cost'))
        stock = parse_int(request.form.get('stock'), 0, MAX_COUNT)
        threshold = parse_int(request.form.get('threshold'), 0, MAX_COUNT)

        if not name or len(name) > 100:
            flash("Item name is required and must be 100 characters or fewer.")
        elif price_cents is None:
            flash("Enter a price above R0 and up to R100000 with at most 2 decimals, like 12.50.")
        elif not cost_ok:
            flash("The cost price must be an amount above R0 with at most 2 decimals, or left empty.")
        elif stock is None or threshold is None:
            flash("Stock and low-stock level must be whole numbers from 0 to 1000000.")
        elif Item.query.filter_by(spaza_id=user.spaza_id, name=name).first():
            flash("That item already exists in your shop (it may be archived).")
        else:
            try:
                item = Item(spaza_id=user.spaza_id, name=name, price_cents=price_cents, cost_cents=cost_cents,
                            stock_quantity=stock, low_stock_threshold=threshold)
                db.session.add(item)
                db.session.flush()
                if stock > 0:
                    db.session.add(StockMovement(spaza_id=user.spaza_id, item_id=item.id, user_id=user.id,
                                                 kind='initial', quantity_change=stock, stock_after=stock,
                                                 note='Opening stock'))
                db.session.commit()
                audit('item_added', f"{name} at R{price_cents / 100:.2f}, stock {stock}", user=user)
                flash("Item added.")
            except IntegrityError:
                db.session.rollback()
                flash("That item already exists in your shop.")
        return redirect(url_for('items'))

    search = clean_text(request.args.get('q'))[:50]
    view = request.args.get('filter', 'all')
    if view not in ('all', 'low', 'archived'):
        view = 'all'
    query = Item.query.filter_by(spaza_id=user.spaza_id)
    if view == 'archived':
        query = query.filter(Item.active.is_(False))
    else:
        query = query.filter(Item.active.is_(True))
        if view == 'low':
            query = query.filter(Item.stock_quantity <= Item.low_stock_threshold)
    if search:
        query = query.filter(Item.name.ilike(like_pattern(search), escape='\\'))
    total = query.count()
    pages = page_count(total)
    page = page_number(pages)
    rows = query.order_by(Item.name).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE).all()
    archived_count = Item.query.filter_by(spaza_id=user.spaza_id).filter(Item.active.is_(False)).count()
    return render_template("items.html", items=rows, q=search, view=view, page=page, pages=pages,
                           total=total, archived_count=archived_count)


@app.route("/items/<int:item_id>")
@permission_required('manage_items')
def item_detail(item_id):
    item = shop_item_or_404(item_id)
    recent = (StockMovement.query.filter_by(item_id=item.id, spaza_id=item.spaza_id)
              .order_by(StockMovement.created_at.desc(), StockMovement.id.desc()).limit(8).all())
    return render_template("item_edit.html", item=item, movements=movement_rows(recent))


@app.route("/items/<int:item_id>/history")
@permission_required('manage_items')
def item_history(item_id):
    item = shop_item_or_404(item_id)
    query = StockMovement.query.filter_by(item_id=item.id, spaza_id=item.spaza_id)
    pages = page_count(query.count(), 50)
    page = page_number(pages)
    rows = (query.order_by(StockMovement.created_at.desc(), StockMovement.id.desc())
            .limit(50).offset((page - 1) * 50).all())
    return render_template("item_history.html", item=item, movements=movement_rows(rows), page=page, pages=pages)


@app.route("/items/<int:item_id>/edit", methods=['POST'])
@permission_required('manage_items')
def edit_item(item_id):
    user = current_user()
    item = shop_item_or_404(item_id)
    name = clean_text(request.form.get('name'))
    price_cents = parse_money_cents(request.form.get('price'))
    cost_ok, cost_cents = parse_optional_money(request.form.get('cost'))
    threshold = parse_int(request.form.get('threshold'), 0, MAX_COUNT)

    if not name or len(name) > 100:
        flash("Item name is required and must be 100 characters or fewer.")
    elif price_cents is None:
        flash("Enter a price above R0 and up to R100000 with at most 2 decimals, like 12.50.")
    elif not cost_ok:
        flash("The cost price must be an amount above R0 with at most 2 decimals, or left empty.")
    elif threshold is None:
        flash("The low-stock level must be a whole number from 0 to 1000000.")
    elif Item.query.filter(Item.spaza_id == user.spaza_id, Item.name == name, Item.id != item.id).first():
        flash("Another item in your shop already has that name.")
    else:
        changes = []
        if name != item.name:
            changes.append(f"name '{item.name}' -> '{name}'")
        if price_cents != item.price_cents:
            changes.append(f"price R{item.price_cents / 100:.2f} -> R{price_cents / 100:.2f}")
        if cost_cents != item.cost_cents:
            before = 'none' if item.cost_cents is None else f"R{item.cost_cents / 100:.2f}"
            after = 'none' if cost_cents is None else f"R{cost_cents / 100:.2f}"
            changes.append(f"cost {before} -> {after}")
        if threshold != item.low_stock_threshold:
            changes.append(f"low-stock level {item.low_stock_threshold} -> {threshold}")
        try:
            item.name, item.price_cents, item.cost_cents, item.low_stock_threshold = (
                name, price_cents, cost_cents, threshold)
            db.session.commit()
            if changes:
                audit('item_edited', '; '.join(changes), user=user)
            flash("Item updated. Past sales keep the price they were sold at.")
        except IntegrityError:
            db.session.rollback()
            flash("Another item in your shop already has that name.")
    return redirect(url_for('item_detail', item_id=item.id))


@app.route("/items/<int:item_id>/archive", methods=['POST'])
@permission_required('manage_items')
def archive_item(item_id):
    item = shop_item_or_404(item_id, active=True)
    item.active = False
    db.session.commit()
    audit('item_archived', item.name)
    flash(f"'{item.name}' is archived: hidden from sales, kept in your history. You can restore it any time.")
    return redirect(url_for('items'))


@app.route("/items/<int:item_id>/restore", methods=['POST'])
@permission_required('manage_items')
def restore_item(item_id):
    item = shop_item_or_404(item_id, active=False)
    item.active = True
    db.session.commit()
    audit('item_restored', item.name)
    flash(f"'{item.name}' is back in your shop.")
    return redirect(url_for('item_detail', item_id=item.id))


@app.route("/items/<int:item_id>/adjust", methods=['POST'])
@permission_required('manage_items')
def adjust_stock(item_id):
    user = current_user()
    item = shop_item_or_404(item_id, active=True)
    change = parse_signed_int(request.form.get('change'), -MAX_COUNT, MAX_COUNT)
    reason = clean_text(request.form.get('reason'))
    if not change:
        flash("Enter how many to add (like 3) or remove (like -2). It cannot be 0.")
    elif not 3 <= len(reason) <= 200:
        flash("Give a reason of 3 to 200 characters, like 'damaged' or 'found in storeroom'.")
    elif not apply_stock_change(item.id, user.spaza_id, change, 'adjustment', user.id, note=reason):
        db.session.rollback()
        flash("Not enough stock to remove that many, or the total would be too large.")
    else:
        db.session.commit()
        audit('stock_adjusted', f"{item.name} {change:+d}: {reason}", user=user)
        flash(f"Stock of {item.name} adjusted by {change:+d}.")
    return redirect(url_for('item_detail', item_id=item.id))


@app.route("/items/<int:item_id>/restock", methods=['POST'])
@permission_required('manage_items')
def restock(item_id):
    user = current_user()
    # filter by spaza_id too, so an owner can't touch another shop's item
    item = shop_item_or_404(item_id)
    qty = parse_int(request.form.get('quantity'), 1, MAX_COUNT)
    cost_ok, total_cost = parse_optional_money(request.form.get('total_cost'))
    supplier = clean_text(request.form.get('supplier'))[:100]
    back = url_for('item_detail', item_id=item.id) if request.form.get('from') == 'detail' else url_for('items')
    if not item.active:
        flash("Archived items cannot be restocked. Restore the item first.")
    elif qty is None:
        flash("Enter a whole number from 1 to 1000000.")
    elif not cost_ok:
        flash("The total cost must be an amount above R0 with at most 2 decimals, or left empty.")
    elif not apply_stock_change(item.id, user.spaza_id, qty, 'restock', user.id,
                                note=f"Supplier: {supplier}" if supplier else None, cost_cents=total_cost):
        db.session.rollback()
        flash("That would make the stock figure unrealistically large.")
    else:
        db.session.commit()
        spent = f" for R{total_cost / 100:.2f}" if total_cost else ""
        audit('stock_added', f"{item.name} +{qty}{spent}", user=user)
        flash(f"Added {qty} to {item.name}.")
    return redirect(back)


@app.route("/sales/new", methods=['GET', 'POST'])
@permission_required('sell')
def new_sale():
    user = current_user()
    shop_items = (Item.query.filter_by(spaza_id=user.spaza_id).filter(Item.active.is_(True))
                  .order_by(Item.name).all())

    if request.method == 'POST':
        payment_method = request.form.get('payment_method')
        if payment_method not in ('cash', 'card'):
            flash("Choose cash or card.")
            return redirect(url_for('new_sale'))

        lines = []
        total = 0
        for item in shop_items:  # only this shop's active items are ever read from the form
            raw = request.form.get(f'qty_{item.id}', '').strip()
            if raw in ('', '0'):
                continue
            qty = parse_int(raw, 1, MAX_COUNT)
            if qty is None:
                flash(f"Invalid quantity for {item.name}.")
                return redirect(url_for('new_sale'))
            if qty > item.stock_quantity:  # friendly early message; the database check below is the real one
                flash(f"Not enough {item.name} in stock (only {item.stock_quantity} left).")
                return redirect(url_for('new_sale'))
            lines.append((item, qty))
            total += item.price_cents * qty  # price comes from the database, never the form

        if not lines:
            flash("Add at least one item.")
            return redirect(url_for('new_sale'))

        lines.sort(key=lambda line: line[0].id)  # same order every time: avoids database deadlocks
        try:
            sale = Sale(spaza_id=user.spaza_id, recorded_by=user.id,
                        payment_method=payment_method, total_cents=total)
            db.session.add(sale)
            db.session.flush()
            for item, qty in lines:
                sale.lines.append(SaleItem(item_id=item.id, quantity=qty, price_cents_at_sale=item.price_cents,
                                           cost_cents_at_sale=item.cost_cents))
                if not apply_stock_change(item.id, user.spaza_id, -qty, 'sale', user.id, sale_id=sale.id):
                    db.session.rollback()  # undo the whole sale, including earlier lines
                    flash(f"Not enough {item.name} in stock any more. Nothing was sold, please try again.")
                    return redirect(url_for('new_sale'))
            db.session.commit()  # sale, lines, stock changes and movements succeed or fail together
        except Exception:
            db.session.rollback()
            security_log.exception('event=sale_failed')
            flash("Something went wrong. The sale was not saved.")
            return redirect(url_for('new_sale'))

        audit('sale_recorded', f"R{total / 100:.2f} by {payment_method}", user=user)
        flash(f"Sale recorded: R{total / 100:.2f} ({payment_method}).")
        return redirect(url_for('new_sale'))

    return render_template("new_sale.html", items=shop_items)


# ---- date ranges (South African time) ------------------------------------------------------
def resolve_range(args):
    """(first_day, last_day, preset) from ?range=today|7d|30d|month or ?from=&to=. Never longer than MAX_REPORT_DAYS."""
    today = datetime.now(SA_TZ).date()
    preset = args.get('range', '7d')
    d_from, d_to = parse_date(args.get('from')), parse_date(args.get('to'))
    if d_from and d_to and d_from <= d_to:
        preset = 'custom'
    elif preset == 'today':
        d_from = d_to = today
    elif preset == '30d':
        d_from, d_to = today - timedelta(days=29), today
    elif preset == 'month':
        d_from, d_to = today.replace(day=1), today
    else:
        preset, d_from, d_to = '7d', today - timedelta(days=6), today
    if (d_to - d_from).days >= MAX_REPORT_DAYS:
        d_from = d_to - timedelta(days=MAX_REPORT_DAYS - 1)
    return d_from, d_to, preset


def sa_bounds(d_from, d_to):
    """The UTC moments that start d_from and end d_to, as South Africans experience those days."""
    def to_utc(day):
        return datetime.combine(day, dtime.min, tzinfo=SA_TZ).astimezone(UTC).replace(tzinfo=None)
    return to_utc(d_from), to_utc(d_to + timedelta(days=1))


@app.route("/sales")
@permission_required('view_reports')
def sales_history():
    user = current_user()
    d_from, d_to, preset = resolve_range(request.args)
    status = request.args.get('status', 'all')
    if status not in ('all', 'completed', 'refunded'):
        status = 'all'
    start, end = sa_bounds(d_from, d_to)
    query = Sale.query.filter(Sale.spaza_id == user.spaza_id, Sale.created_at >= start, Sale.created_at < end)
    if status != 'all':
        query = query.filter(Sale.status == status)
    count, money = (db.session.query(db.func.count(Sale.id), db.func.coalesce(db.func.sum(Sale.total_cents), 0))
                    .filter(Sale.spaza_id == user.spaza_id, Sale.created_at >= start, Sale.created_at < end,
                            Sale.status == 'completed' if status != 'refunded' else Sale.status == 'refunded')
                    .one())
    total = query.count()
    pages = page_count(total)
    page = page_number(pages)
    rows = (query.options(joinedload(Sale.user)).order_by(Sale.created_at.desc(), Sale.id.desc())
            .limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE).all())
    sales = [{'id': s.id, 'time': to_sa_time(s.created_at, '%Y-%m-%d %H:%M'), 'by': s.user.username,
              'method': s.payment_method, 'total_cents': s.total_cents, 'status': s.status} for s in rows]
    args = {'from': d_from.isoformat(), 'to': d_to.isoformat(), 'status': status}
    return render_template("sales_history.html", sales=sales, total=total, page=page, pages=pages,
                           d_from=d_from, d_to=d_to, preset=preset, status=status, args=args,
                           shown_count=int(count), shown_cents=int(money))


@app.route("/sales/<int:sale_id>")
@permission_required('view_reports')
def sale_detail(sale_id):
    user = current_user()
    sale = Sale.query.filter_by(id=sale_id, spaza_id=user.spaza_id).first_or_404()
    lines = [{'name': line.item.name, 'qty': line.quantity, 'price_cents': line.price_cents_at_sale,
              'total_cents': line.quantity * line.price_cents_at_sale} for line in sale.lines]
    refunder = db.session.get(User, sale.refunded_by) if sale.refunded_by else None
    return render_template("sale_detail.html", sale=sale, lines=lines,
                           when=to_sa_time(sale.created_at, '%Y-%m-%d %H:%M'),
                           refunded_when=to_sa_time(sale.refunded_at, '%Y-%m-%d %H:%M') if sale.refunded_at else '',
                           refunder=refunder.username if refunder else '')


@app.route("/sales/<int:sale_id>/refund", methods=['POST'])
@permission_required('refund_sales')
def refund_sale(sale_id):
    """Take a whole sale back: the goods return to stock and the sale stops counting as income."""
    user = current_user()
    sale = Sale.query.filter_by(id=sale_id, spaza_id=user.spaza_id).first_or_404()
    reason = clean_text(request.form.get('reason'))
    back = redirect(url_for('sale_detail', sale_id=sale.id))
    if request.form.get('confirm') != 'yes':
        flash("Tick the box to confirm the refund.")
        return back
    if not 3 <= len(reason) <= 200:
        flash("Give a reason of 3 to 200 characters.")
        return back
    try:
        # Only one request can flip completed -> refunded, so stock is never restored twice.
        claimed = db.session.execute(
            update(Sale)
            .where(Sale.id == sale.id, Sale.spaza_id == user.spaza_id, Sale.status == 'completed')
            .values(status='refunded', refunded_at=naive_utc_now(), refunded_by=user.id, refund_reason=reason)
            .execution_options(synchronize_session=False)).rowcount
        if claimed != 1:
            db.session.rollback()
            flash("That sale has already been refunded.")
            return back
        for line in sorted(sale.lines, key=lambda ln: ln.item_id):
            if not apply_stock_change(line.item_id, user.spaza_id, line.quantity, 'refund', user.id,
                                      sale_id=sale.id, note=reason):
                db.session.rollback()
                flash("The refund could not be completed because a stock figure would become too large.")
                return back
        db.session.commit()
    except Exception:
        db.session.rollback()
        security_log.exception('event=refund_failed')
        flash("Something went wrong. The refund was not saved.")
        return back
    audit('sale_refunded', f"sale #{sale.id} R{sale.total_cents / 100:.2f}: {reason}", user=user)
    flash(f"Sale #{sale.id} refunded: the goods are back in stock.")
    return back


@app.route("/reports")
@permission_required('view_reports')
def reports():
    user = current_user()
    d_from, d_to, preset = resolve_range(request.args)
    start, end = sa_bounds(d_from, d_to)
    in_range = (Sale.spaza_id == user.spaza_id, Sale.created_at >= start, Sale.created_at < end)

    by_status = {}
    for status, method, count, cents in (db.session.query(Sale.status, Sale.payment_method,
                                                          db.func.count(Sale.id),
                                                          db.func.coalesce(db.func.sum(Sale.total_cents), 0))
                                         .filter(*in_range).group_by(Sale.status, Sale.payment_method).all()):
        by_status[(status, method)] = (int(count), int(cents))
    cash_cents = by_status.get(('completed', 'cash'), (0, 0))[1]
    card_cents = by_status.get(('completed', 'card'), (0, 0))[1]
    sales_count = by_status.get(('completed', 'cash'), (0, 0))[0] + by_status.get(('completed', 'card'), (0, 0))[0]
    revenue = cash_cents + card_cents
    refunded_count = sum(v[0] for k, v in by_status.items() if k[0] == 'refunded')
    refunded_cents = sum(v[1] for k, v in by_status.items() if k[0] == 'refunded')

    lines = db.session.query(SaleItem).join(Sale, SaleItem.sale_id == Sale.id)
    units_total = int(lines.with_entities(db.func.coalesce(db.func.sum(SaleItem.quantity), 0))
                      .filter(*in_range, Sale.status == 'completed').scalar())
    costed = (lines.with_entities(db.func.coalesce(db.func.sum(SaleItem.quantity), 0),
                                  db.func.coalesce(db.func.sum(SaleItem.quantity * SaleItem.price_cents_at_sale), 0),
                                  db.func.coalesce(db.func.sum(SaleItem.quantity * SaleItem.cost_cents_at_sale), 0))
              .filter(*in_range, Sale.status == 'completed', SaleItem.cost_cents_at_sale.isnot(None)).one())
    units_costed, revenue_costed, cost_of_goods = int(costed[0]), int(costed[1]), int(costed[2])
    gross_profit = revenue_costed - cost_of_goods
    margin = round(100 * gross_profit / revenue_costed, 1) if revenue_costed else None
    coverage = round(100 * units_costed / units_total) if units_total else None

    top = (db.session.query(Item.name, db.func.sum(SaleItem.quantity),
                            db.func.sum(SaleItem.quantity * SaleItem.price_cents_at_sale))
           .select_from(SaleItem).join(Sale, SaleItem.sale_id == Sale.id).join(Item, Item.id == SaleItem.item_id)
           .filter(*in_range, Sale.status == 'completed')
           .group_by(Item.id, Item.name).order_by(db.func.sum(SaleItem.quantity).desc(), Item.name).limit(5).all())
    top_items = [{'name': n, 'units': int(u), 'cents': int(c)} for n, u, c in top]

    spent, deliveries = (db.session.query(db.func.coalesce(db.func.sum(StockMovement.cost_cents), 0),
                                          db.func.count(StockMovement.id))
                         .filter(StockMovement.spaza_id == user.spaza_id, StockMovement.kind == 'restock',
                                 StockMovement.created_at >= start, StockMovement.created_at < end,
                                 StockMovement.cost_cents.isnot(None)).one())

    per_day = {}
    for created, cents in (db.session.query(Sale.created_at, Sale.total_cents)
                           .filter(*in_range, Sale.status == 'completed').all()):
        day = created.replace(tzinfo=UTC).astimezone(SA_TZ).date()
        count_, sum_ = per_day.get(day, (0, 0))
        per_day[day] = (count_ + 1, sum_ + cents)
    days = []
    day = d_from
    while day <= d_to:
        count_, sum_ = per_day.get(day, (0, 0))
        days.append({'day': day.isoformat(), 'count': count_, 'cents': sum_})
        day += timedelta(days=1)
    best = max((d['cents'] for d in days), default=0)

    args = {'from': d_from.isoformat(), 'to': d_to.isoformat()}
    return render_template("reports.html", d_from=d_from, d_to=d_to, preset=preset, args=args, days=days,
                           best=best, revenue=revenue, cash_cents=cash_cents, card_cents=card_cents,
                           sales_count=sales_count, average=(revenue // sales_count) if sales_count else 0,
                           refunded_count=refunded_count, refunded_cents=refunded_cents,
                           units_total=units_total, units_costed=units_costed, coverage=coverage,
                           cost_of_goods=cost_of_goods, gross_profit=gross_profit, margin=margin,
                           revenue_costed=revenue_costed, top_items=top_items,
                           spent_cents=int(spent), deliveries=int(deliveries))


# ---- CSV exports -----------------------------------------------------------------------------
def csv_download(filename, header, rows, what):
    if len(rows) > MAX_EXPORT_ROWS:
        flash(f"That export has more than {MAX_EXPORT_ROWS} rows. Choose a shorter date range.")
        return redirect(url_for('reports'))
    buffer = io.StringIO()
    buffer.write('\ufeff')  # lets Excel read accents and rand signs correctly
    writer = csv.writer(buffer)
    writer.writerow(header)
    for row in rows:
        writer.writerow([csv_safe(cell) for cell in row])
    audit('data_exported', f"{what}, {len(rows)} rows")
    return Response(buffer.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename="{filename}"'})


def money(cents):
    return '' if cents is None else f"{cents / 100:.2f}"


@app.route("/export/sales.csv")
@permission_required('export_data')
def export_sales():
    user = current_user()
    d_from, d_to, _ = resolve_range(request.args)
    start, end = sa_bounds(d_from, d_to)
    found = (db.session.query(Sale, SaleItem, Item.name, User.username)
             .join(SaleItem, SaleItem.sale_id == Sale.id).join(Item, Item.id == SaleItem.item_id)
             .join(User, User.id == Sale.recorded_by)
             .filter(Sale.spaza_id == user.spaza_id, Sale.created_at >= start, Sale.created_at < end)
             .order_by(Sale.created_at, Sale.id, SaleItem.id).limit(MAX_EXPORT_ROWS + 1).all())
    rows = [[sale.id, to_sa_time(sale.created_at, '%Y-%m-%d %H:%M'), cashier, sale.payment_method, sale.status,
             name, line.quantity, money(line.price_cents_at_sale), money(line.quantity * line.price_cents_at_sale),
             money(line.cost_cents_at_sale), sale.refund_reason or '']
            for sale, line, name, cashier in found]
    return csv_download(f"sales_{d_from}_{d_to}.csv",
                        ['sale_id', 'date_time', 'cashier', 'payment', 'status', 'item', 'quantity',
                         'unit_price_rand', 'line_total_rand', 'unit_cost_rand', 'refund_reason'],
                        rows, f"sales {d_from}..{d_to}")


@app.route("/export/stock-movements.csv")
@permission_required('export_data')
def export_movements():
    user = current_user()
    d_from, d_to, _ = resolve_range(request.args)
    start, end = sa_bounds(d_from, d_to)
    found = (StockMovement.query.options(joinedload(StockMovement.item), joinedload(StockMovement.user))
             .filter(StockMovement.spaza_id == user.spaza_id, StockMovement.created_at >= start,
                     StockMovement.created_at < end)
             .order_by(StockMovement.created_at, StockMovement.id).limit(MAX_EXPORT_ROWS + 1).all())
    rows = [[to_sa_time(m.created_at, '%Y-%m-%d %H:%M'), m.item.name, m.kind, m.quantity_change, m.stock_after,
             money(m.cost_cents), m.user.username if m.user else '', m.sale_id or '', m.note or '']
            for m in found]
    return csv_download(f"stock_movements_{d_from}_{d_to}.csv",
                        ['date_time', 'item', 'kind', 'quantity_change', 'stock_after', 'total_cost_rand',
                         'by', 'sale_id', 'note'], rows, f"stock movements {d_from}..{d_to}")


@app.route("/export/inventory.csv")
@permission_required('export_data')
def export_inventory():
    user = current_user()
    found = Item.query.filter_by(spaza_id=user.spaza_id).order_by(Item.name).limit(MAX_EXPORT_ROWS + 1).all()
    rows = [[i.name, money(i.price_cents), money(i.cost_cents), i.stock_quantity, i.low_stock_threshold,
             'yes' if i.active else 'archived'] for i in found]
    return csv_download("inventory.csv", ['item', 'price_rand', 'cost_rand', 'stock', 'low_stock_level', 'status'],
                        rows, "inventory")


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


if __name__ == '__main__':
    app.run(debug=not IS_PROD)  # debug mode is never on in production
