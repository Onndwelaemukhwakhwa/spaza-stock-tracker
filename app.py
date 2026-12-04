from datetime import datetime, timezone
from functools import wraps
import os
from dotenv import load_dotenv
from flask import Flask,render_template, request, redirect, url_for, flash, session 
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash

load_dotenv()  


app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///spaza.db'
db = SQLAlchemy(app)

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper

def current_user():
    return db.session.get(User, session.get('user_id'))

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
    
#Register
@app.route("/register",methods=['POST'])
def register():
  if request.method == 'POST':
    id = request.form['id']
    spaza_id = request.form['spaza_id']
    role = request.form['role']
    username = request.form['username']
    password = request.form['password']
    user = User.query.filter_by(id=id).first()
    if user: 
        return render_template("index.html",error="User already logged")
    else:
     new_user = User(username=username)  
     new_user.set_password(password)
     db.session.add(new_user)
     db.session.commit()
     session['id'] = id
     return redirect(url_for('dashboard'))

 @app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html", user=current_user())
def utc_now():
   
    return datetime.now(timezone.utc)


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

 
    
    
if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=True)        