"""Database rules that protect the data even if the application code were bypassed."""
import sqlite3

import pytest
from sqlalchemy.exc import IntegrityError

from conftest import TEST_DB
from helpers import Browser, html


def test_usernames_are_unique_regardless_of_capital_letters(dev):
    with dev.app.app_context():
        dev.db.session.add(dev.User(spaza_id=1, username='OWNER1', password_hash='x', role='staff'))
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()


def test_registering_a_capitalised_copy_of_a_username_is_refused(dev):
    r = Browser(dev).post('/register', {'shop_name': 'S', 'location': 'L', 'username': 'Owner1',
                                        'password': 'password99', 'confirm': 'password99'}, follow=True)
    assert 'already taken' in html(r)


def test_roles_are_limited_to_owner_and_staff(dev):
    with dev.app.app_context():
        dev.db.session.add(dev.User(spaza_id=1, username='sneaky', password_hash='x', role='admin'))
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()


def test_payment_methods_are_limited_to_cash_and_card(dev):
    with dev.app.app_context():
        dev.db.session.add(dev.Sale(spaza_id=1, recorded_by=1, payment_method='bitcoin', total_cents=100))
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()


def test_item_names_are_unique_per_shop(dev):
    with dev.app.app_context():
        dev.db.session.add(dev.Item(spaza_id=1, name='Bread', price_cents=100, stock_quantity=1,
                                    low_stock_threshold=1))
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()


def test_init_db_command_is_safe_to_run_again_and_again(dev):
    runner = dev.app.test_cli_runner()
    for _ in range(3):
        result = runner.invoke(args=['init-db'])
        assert result.exit_code == 0 and 'Database is ready' in result.output
    with dev.app.app_context():
        assert dev.User.query.count() == 2          # data untouched


# ---- upgrading an older database (SQLite file only) ----------------------------------------------
def build_old_database(path, duplicate_usernames=False):
    from werkzeug.security import generate_password_hash
    c = sqlite3.connect(path)
    c.executescript('''
    CREATE TABLE spaza (id INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL, location VARCHAR(100) NOT NULL, created_at DATETIME);
    CREATE TABLE user (id INTEGER PRIMARY KEY, spaza_id INTEGER NOT NULL REFERENCES spaza(id), username VARCHAR(50) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL, role VARCHAR(10) NOT NULL, created_at DATETIME);
    CREATE TABLE item (id INTEGER PRIMARY KEY, spaza_id INTEGER NOT NULL, name VARCHAR(100) NOT NULL, price_cents INTEGER NOT NULL, stock_quantity INTEGER NOT NULL, low_stock_threshold INTEGER NOT NULL, CONSTRAINT uq_item_per_spaza UNIQUE (spaza_id,name));
    CREATE TABLE sale (id INTEGER PRIMARY KEY, spaza_id INTEGER NOT NULL, recorded_by INTEGER NOT NULL, payment_method VARCHAR(10) NOT NULL, total_cents INTEGER NOT NULL, created_at DATETIME);
    CREATE TABLE sale_item (id INTEGER PRIMARY KEY, sale_id INTEGER NOT NULL, item_id INTEGER NOT NULL, quantity INTEGER NOT NULL, price_cents_at_sale INTEGER NOT NULL);
    ''')
    c.execute("INSERT INTO spaza VALUES (1,'Old Shop','Vereeniging','2026-12-01 10:00:00')")
    c.execute("INSERT INTO user VALUES (1,1,'owner1',?, 'owner','2026-12-01 10:00:00')", (generate_password_hash('owner123'),))
    c.execute("INSERT INTO user VALUES (2,1,'staff1',?, 'staff','2026-12-01 10:00:00')", (generate_password_hash('staff123'),))
    if duplicate_usernames:
        c.execute("INSERT INTO user VALUES (3,1,'Owner1',?, 'staff','2026-12-01 10:00:00')", (generate_password_hash('x'),))
    c.execute("INSERT INTO item VALUES (1,1,'Bread',1800,20,5)")
    c.commit()
    c.close()


@pytest.mark.skipif(bool(TEST_DB), reason="old-format upgrade test uses a SQLite file")
def test_an_old_database_is_upgraded_without_losing_data(make_app, tmp_path):
    old = tmp_path / 'old.db'
    build_old_database(old)
    module = make_app(init=False, db=f'sqlite:///{old}')
    with module.app.app_context():
        module.ensure_schema()
        assert module.User.query.count() == 2 and module.Item.query.count() == 1
        assert all(u.active and u.session_version == 0 for u in module.User.query.all())
    c = sqlite3.connect(old)
    names = {r[1] for r in c.execute("PRAGMA table_info('user')")}
    indexes = {r[1] for r in c.execute("PRAGMA index_list('user')")}
    c.close()
    assert {'active', 'session_version'} <= names
    assert 'uq_user_username_lower' in indexes
    c = sqlite3.connect(old)
    item_cols = {r[1] for r in c.execute("PRAGMA table_info('item')")}
    sale_cols = {r[1] for r in c.execute("PRAGMA table_info('sale')")}
    line_cols = {r[1] for r in c.execute("PRAGMA table_info('sale_item')")}
    sale_indexes = {r[1] for r in c.execute("PRAGMA index_list('sale')")}
    tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
    c.close()
    assert {'cost_cents', 'active'} <= item_cols
    assert {'status', 'refunded_at', 'refunded_by', 'refund_reason'} <= sale_cols
    assert 'cost_cents_at_sale' in line_cols and 'ix_sale_shop_time' in sale_indexes
    assert {'stock_movement', 'audit_log', 'rate_limit_hit'} <= tables
    with module.app.app_context():
        assert module.Item.query.first().active is True and module.Item.query.first().cost_cents is None
    assert 'Welcome' in html(Browser(module).login('owner1', 'owner123'))


@pytest.mark.skipif(bool(TEST_DB), reason="old-format upgrade test uses a SQLite file")
def test_upgrade_survives_old_duplicate_usernames_instead_of_crashing(make_app, tmp_path):
    old = tmp_path / 'dupes.db'
    build_old_database(old, duplicate_usernames=True)
    module = make_app(init=False, db=f'sqlite:///{old}')
    with module.app.app_context():
        module.ensure_schema()                       # must not raise
        assert module.User.query.count() == 3


@pytest.mark.parametrize('model,fields', [
    ('Item', {'cost_cents': 0}),
    ('Item', {'cost_cents': -3}),
])
def test_cost_must_be_positive_or_empty(dev, model, fields):
    values = dict(spaza_id=1, name='Costly', price_cents=100, stock_quantity=1, low_stock_threshold=1)
    values.update(fields)
    with dev.app.app_context():
        dev.db.session.add(dev.Item(**values))
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()


def test_sale_status_is_limited_to_completed_and_refunded(dev):
    with dev.app.app_context():
        dev.db.session.add(dev.Sale(spaza_id=1, recorded_by=1, payment_method='cash', total_cents=100,
                                    status='vanished'))
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()


def test_a_sale_line_cost_must_be_positive_or_empty(dev):
    from helpers import logged_in, item_id
    logged_in(dev, 'staff1', 'staff123').post(
        '/sales/new', {'payment_method': 'cash', f'qty_{item_id(dev, "Bread", 1)}': '1'}, page='/sales/new')
    with dev.app.app_context():
        dev.db.session.get(dev.SaleItem, 1).cost_cents_at_sale = 0
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()
