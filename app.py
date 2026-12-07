from datetime import datetime, timezone
from functools import wraps
import os
from dotenv import load_dotenv
from flask import Flask,render_template, request, redirect, url_for, flash, session ,abort
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash

load_dotenv()  
MIN_PASSWORD_LENGTH = 8


app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///spaza.db'
db = SQLAlchemy(app)

#------------helpers----------------# 
def utc_now():
   
    return datetime.now(timezone.utc)


def current_user():
    return db.session.get(User, session.get('user_id'))

def username_taken(username):
    return User.query.filter(db.func.lower(User.username) == username.lower()).first() is not None

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper

def owner_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        if current_user().role != 'owner':
            abort(403)
        return f(*args, **kwargs)
    return wrapper

#-----------------models-----------------#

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

 #------------------routes-----------------#


#home route
@app.route("/")
def home():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))

@app.route("/login", methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form['username'].strip()
        password = request.form['password']
        user = User.query.filter_by(username=username).first()
        if user and user.check_password(password):
            session.clear()
            session['user_id'] = user.id
            return redirect(url_for('dashboard'))
        return render_template("login.html", error="Wrong username or password")
    return render_template("login.html")  

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html", user=current_user())

@app.route("/items", methods=['GET', 'POST'])
@owner_required
def items():
    user = current_user()
    if request.method == 'POST':
        name = request.form['name'].strip()
        try:
            price_cents = round(float(request.form['price']) * 100)
            stock = int(request.form['stock'])
            threshold = int(request.form['threshold'])
        except ValueError:
            flash("Please enter valid numbers.")
            return redirect(url_for('items'))

        if not name or price_cents <= 0 or stock < 0 or threshold < 0:
            flash("Name is required, price must be above 0, and stock can't be negative.")
            return redirect(url_for('items'))

        if Item.query.filter_by(spaza_id=user.spaza_id, name=name).first():
            flash("That item already exists in your shop.")
            return redirect(url_for('items'))

        db.session.add(Item(spaza_id=user.spaza_id, name=name,
                            price_cents=price_cents,
                            stock_quantity=stock,
                            low_stock_threshold=threshold))
        db.session.commit()
        flash("Item added.")
        return redirect(url_for('items'))

    shop_items = Item.query.filter_by(spaza_id=user.spaza_id).order_by(Item.name).all()
    return render_template("items.html", items=shop_items)

@app.route("/items/<int:item_id>/restock", methods=['POST'])
@owner_required
def restock(item_id):
    user = current_user()
    # filter by spaza_id too, so an owner can't touch another shop's item
    item = Item.query.filter_by(id=item_id, spaza_id=user.spaza_id).first_or_404()
    try:
        qty = int(request.form['quantity'])
    except ValueError:
        flash("Enter a whole number.")
        return redirect(url_for('items'))
    if qty <= 0:
        flash("Quantity must be above 0.")
        return redirect(url_for('items'))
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
        for item in shop_items:
            raw = request.form.get(f'qty_{item.id}', '').strip()
            if raw in ('', '0'):
                continue
            try:
                qty = int(raw)
            except ValueError:
                flash(f"Invalid quantity for {item.name}.")
                return redirect(url_for('new_sale'))
            if qty < 0:
                flash(f"Quantity for {item.name} can't be negative.")
                return redirect(url_for('new_sale'))
            if qty > item.stock_quantity:
                flash(f"Not enough {item.name} in stock (only {item.stock_quantity} left).")
                return redirect(url_for('new_sale'))
            lines.append((item, qty))
            total += item.price_cents * qty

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
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash("Something went wrong. The sale was not saved.")
            return redirect(url_for('new_sale'))

        flash(f"Sale recorded: R{total / 100:.2f} ({payment_method}).")
        return redirect(url_for('new_sale'))

    return render_template("new_sale.html", items=shop_items)

@app.route("/register", methods=['GET', 'POST'])
def register():
    # Public sign-up for a NEW shop owner. Role and shop are decided here on the
    # server: the form can never choose them.
    if request.method == 'POST':
        shop_name = request.form['shop_name'].strip()
        location = request.form['location'].strip()
        username = request.form['username'].strip()
        password = request.form['password']
        confirm = request.form['confirm']

        error = None
        if not shop_name or not location or not username:
            error = "Please fill in every field."
        elif len(password) < MIN_PASSWORD_LENGTH:
            error = f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
        elif password != confirm:
            error = "Passwords do not match."
        elif username_taken(username):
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
        except Exception:
            db.session.rollback()
            return render_template("register.html", error="Could not create the account. Try another username.")

        session.clear()
        session['user_id'] = owner.id
        return redirect(url_for('dashboard'))
    return render_template("register.html")


@app.route("/staff", methods=['GET', 'POST'])
@owner_required
def staff():
    owner = current_user()
    if request.method == 'POST':
        username = request.form['username'].strip()
        password = request.form['password']

        if not username:
            flash("Username is required.")
        elif len(password) < MIN_PASSWORD_LENGTH:
            flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
        elif username_taken(username):
            flash("That username is already taken.")
        else:
            try:
                # shop and role come from the logged-in owner, never from the form
                member = User(spaza_id=owner.spaza_id, username=username, role='staff')
                member.set_password(password)
                db.session.add(member)
                db.session.commit()
                flash(f"Staff account '{username}' created.")
            except Exception:
                db.session.rollback()
                flash("Could not create the account.")
        return redirect(url_for('staff'))

    team = User.query.filter_by(spaza_id=owner.spaza_id, role='staff').order_by(User.username).all()
    return render_template("staff.html", team=team)


def seed():
    if Spaza.query.first():
        return  # already seeded

    shop = Spaza(name='Test Spaza', location='Vereeniging')
    db.session.add(shop)
    db.session.commit()  # commit so shop.id exists

    owner = User(spaza_id=shop.id, username='owner1', role='owner')
    owner.set_password('owner123')
    staff = User(spaza_id=shop.id, username='staff1', role='staff')
    staff.set_password('staff123')
    db.session.add_all([owner, staff])
    db.session.commit()    

   
    
if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        seed()
    app.run(debug=True)        