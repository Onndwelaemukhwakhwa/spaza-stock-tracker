from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
import os
import re
import time

from dotenv import load_dotenv
from flask import (Flask, render_template, request, redirect, url_for,
                   flash, session, abort)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect, CSRFError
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
    if IS_PROD and not request.is_secure:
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


def current_user():
    uid = session.get('user_id')
    return db.session.get(User, uid) if uid else None


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            session.clear()
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper


def owner_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            session.clear()
            return redirect(url_for('login'))
        if user.role != 'owner':
            abort(403)
        return f(*args, **kwargs)
    return wrapper


@app.context_processor
def inject_user():
    return {'user': current_user()}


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
    return error_page(400, "Your form expired or was invalid. Go back, refresh the page and try again.")


@app.errorhandler(500)
def server_error(e):
    db.session.rollback()
    return error_page(500, "Something went wrong on our side. Please try again.")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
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
            return render_template(
                "login.html",
                error="Too many attempts. Please wait a few minutes and try again."), 429

        user = None
        if username and len(password) <= MAX_PASSWORD_LENGTH:
            user = User.query.filter(db.func.lower(User.username) == username.lower()).first()

        # Always run one hash check, so response time doesn't reveal valid usernames.
        password_ok = check_password_hash(user.password_hash if user else DUMMY_HASH,
                                          password[:MAX_PASSWORD_LENGTH])
        if user and password_ok:
            clear_hits('login', user_key)
            session.clear()  # new session on login (prevents session fixation)
            session.permanent = True
            session['user_id'] = user.id
            return redirect(url_for('dashboard'))

        note_hit('login', user_key)
        note_hit('login-ip', ip)
        return render_template("login.html", error="Wrong username or password")
    return render_template("login.html")


@app.route("/logout", methods=['POST'])  # POST + CSRF token: another site can't log you out
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route("/register", methods=['GET', 'POST'])
def register():
    # Public sign-up for a NEW shop owner. The role and the shop are decided here
    # on the server: the form can never choose them.
    if request.method == 'POST':
        ip = request.remote_addr or 'unknown'
        if too_many('register', ip, 5, 3600):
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
        return redirect(url_for('dashboard'))
    return render_template("register.html")


SA_TZ = timezone(timedelta(hours=2))  # South Africa is UTC+2 all year (no daylight saving)


def start_of_today_utc():
    # Midnight today in South Africa, converted to UTC (times in the database are UTC)
    now_sa = datetime.now(SA_TZ)
    midnight_sa = now_sa.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight_sa.astimezone(timezone.utc).replace(tzinfo=None)


@app.route("/dashboard")
@login_required
def dashboard():
    user = current_user()
    if user.role != 'owner':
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
        'time': s.created_at.replace(tzinfo=timezone.utc).astimezone(SA_TZ).strftime('%H:%M'),
        'by': s.user.username,
        'method': s.payment_method,
        'total_cents': s.total_cents,
    } for s in recent]

    report = {
        'cash_cents': totals['cash'],
        'card_cents': totals['card'],
        'total_cents': totals['cash'] + totals['card'],
        'count': count,
        'low_items': low_items,
        'recent': recent_rows,
    }
    return render_template("dashboard.html", report=report)


@app.route("/items", methods=['GET', 'POST'])
@owner_required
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
                flash("Item added.")
            except IntegrityError:
                db.session.rollback()
                flash("That item already exists in your shop.")
        return redirect(url_for('items'))

    shop_items = Item.query.filter_by(spaza_id=user.spaza_id).order_by(Item.name).all()
    return render_template("items.html", items=shop_items)


@app.route("/items/<int:item_id>/restock", methods=['POST'])
@owner_required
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
        flash(f"Added {qty} to {item.name}.")
    return redirect(url_for('items'))


@app.route("/sales/new", methods=['GET', 'POST'])
@login_required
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

        flash(f"Sale recorded: R{total / 100:.2f} ({payment_method}).")
        return redirect(url_for('new_sale'))

    return render_template("new_sale.html", items=shop_items)


@app.route("/staff", methods=['GET', 'POST'])
@owner_required
def staff():
    owner = current_user()
    if request.method == 'POST':
        username = clean_text(request.form.get('username'))
        password = request.form.get('password', '')
        staff_count = User.query.filter_by(spaza_id=owner.spaza_id, role='staff').count()

        if not USERNAME_RE.match(username):
            flash("Username must be 3 to 30 characters: letters, numbers, dot, dash or underscore.")
        elif password_error(password):
            flash(password_error(password))
        elif staff_count >= MAX_STAFF_PER_SHOP:
            flash(f"You can have at most {MAX_STAFF_PER_SHOP} staff accounts.")
        elif User.query.filter(db.func.lower(User.username) == username.lower()).first():
            flash("That username is already taken.")
        else:
            try:
                # shop and role come from the logged-in owner, never from the form
                member = User(spaza_id=owner.spaza_id, username=username, role='staff')
                member.set_password(password)
                db.session.add(member)
                db.session.commit()
                flash(f"Staff account '{username}' created.")
            except IntegrityError:
                db.session.rollback()
                flash("That username is already taken.")
        return redirect(url_for('staff'))

    team = User.query.filter_by(spaza_id=owner.spaza_id, role='staff').order_by(User.username).all()
    return render_template("staff.html", team=team)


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
    db.create_all()
    seed()


if __name__ == '__main__':
    app.run(debug=not IS_PROD)  # debug mode is never on in production