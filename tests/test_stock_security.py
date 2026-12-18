"""Stock can never be oversold or corrupted, even with several people selling at once."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy.exc import IntegrityError

from conftest import TEST_DB
from helpers import add_item, html, item_id, logged_in, stock_of


def seed_item(module, name='Widget', stock=5, price='10.00'):
    owner = logged_in(module)
    add_item(owner, name, price, str(stock), '1')
    return item_id(module, name, 1)


# ---- the two atomic helpers ----------------------------------------------------------------
def test_deduct_stock_takes_exactly_what_is_there_and_no_more(dev):
    iid = item_id(dev, 'Bread', 1)                       # starts with 20
    with dev.app.app_context():
        assert dev.deduct_stock(iid, 1, 20) is True
        dev.db.session.commit()
        assert dev.deduct_stock(iid, 1, 1) is False      # nothing left: refused, nothing changed
        dev.db.session.rollback()
    assert stock_of(dev, 'Bread', 1) == 0


def test_a_stale_view_of_the_stock_cannot_cause_overselling(dev):
    """Two cashiers both 'see' 5 in stock. Only the first sale of 5 may succeed."""
    iid = seed_item(dev, 'Widget', 5)
    with dev.app.app_context():
        stale = dev.db.session.get(dev.Item, iid)
        assert stale.stock_quantity == 5                 # what both cashiers saw on screen
    with dev.app.app_context():
        assert dev.deduct_stock(iid, 1, 5) is True
        dev.db.session.commit()
    with dev.app.app_context():
        assert dev.deduct_stock(iid, 1, 5) is False      # second cashier acts on the old number
        dev.db.session.rollback()
    assert stock_of(dev, 'Widget') == 0


def test_deduct_stock_ignores_items_from_other_shops(dev):
    iid = item_id(dev, 'Bread', 1)
    with dev.app.app_context():
        assert dev.deduct_stock(iid, 999, 1) is False
        dev.db.session.rollback()
    assert stock_of(dev, 'Bread', 1) == 20


def test_add_stock_refuses_to_pass_the_limit_and_is_atomic(dev):
    iid = item_id(dev, 'Bread', 1)
    with dev.app.app_context():
        assert dev.add_stock(iid, 1, 5) is True
        dev.db.session.commit()
        assert dev.add_stock(iid, 1, dev.MAX_STOCK) is False
        dev.db.session.rollback()
    assert stock_of(dev, 'Bread', 1) == 25


def test_restocking_through_the_page(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    r = owner.post(f'/items/{iid}/restock', {'quantity': '12'}, page='/items', follow=True)
    assert 'Added 12 to Bread' in html(r) and stock_of(dev, 'Bread', 1) == 32
    r = owner.post(f'/items/{iid}/restock', {'quantity': '1000000'}, page='/items', follow=True)
    r = owner.post(f'/items/{iid}/restock', {'quantity': '999999'}, page='/items', follow=True)
    assert 'unrealistically large' in html(r) or stock_of(dev, 'Bread', 1) <= dev.MAX_STOCK


# ---- a whole sale is all-or-nothing ---------------------------------------------------------
def test_sale_is_rolled_back_completely_if_any_line_fails(dev, monkeypatch):
    staff = logged_in(dev, 'staff1', 'staff123')
    bread, milk = item_id(dev, 'Bread', 1), item_id(dev, 'Milk 1L', 1)
    real = dev.deduct_stock

    def second_line_fails(item_id_, spaza_id, qty):
        if item_id_ == max(bread, milk):
            return False                                  # someone else took the stock meanwhile
        return real(item_id_, spaza_id, qty)

    monkeypatch.setattr(dev, 'deduct_stock', second_line_fails)
    r = staff.post('/sales/new', {'payment_method': 'cash', f'qty_{bread}': '2', f'qty_{milk}': '2'},
                   page='/sales/new', follow=True)
    assert 'Nothing was sold' in html(r)
    assert stock_of(dev, 'Bread', 1) == 20 and stock_of(dev, 'Milk 1L', 1) == 15   # nothing deducted
    with dev.app.app_context():
        assert dev.Sale.query.count() == 0 and dev.SaleItem.query.count() == 0


def test_normal_sale_updates_stock_and_totals(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    bread, milk = item_id(dev, 'Bread', 1), item_id(dev, 'Milk 1L', 1)
    r = staff.post('/sales/new', {'payment_method': 'card', f'qty_{bread}': '2', f'qty_{milk}': '1'},
                   page='/sales/new', follow=True)
    assert 'Sale recorded: R58.00 (card)' in html(r)
    assert stock_of(dev, 'Bread', 1) == 18 and stock_of(dev, 'Milk 1L', 1) == 14


def test_price_is_taken_from_the_database_not_the_form(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    bread = item_id(dev, 'Bread', 1)
    r = staff.post('/sales/new', {'payment_method': 'cash', f'qty_{bread}': '1', 'price': '0.01',
                                  f'price_{bread}': '0.01', 'total': '0.01'}, page='/sales/new', follow=True)
    assert 'Sale recorded: R18.00' in html(r)


def test_overselling_is_refused_with_a_clear_message(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    r = staff.post('/sales/new', {'payment_method': 'cash', f'qty_{item_id(dev, "Bread", 1)}': '21'},
                   page='/sales/new', follow=True)
    assert 'Not enough Bread' in html(r) and stock_of(dev, 'Bread', 1) == 20


# ---- real simultaneous requests --------------------------------------------------------------
def test_many_cashiers_selling_the_last_items_at_once_never_oversell(dev):
    iid = seed_item(dev, 'Last chance', stock=5)
    cashiers = [logged_in(dev, 'staff1', 'staff123') for _ in range(12)]
    gate = threading.Barrier(len(cashiers))

    def sell(browser):
        token = browser.token('/sales/new')
        gate.wait()                                       # everyone presses "Record sale" together
        r = browser.client.post('/sales/new', data={'payment_method': 'cash', f'qty_{iid}': '1',
                                                    'csrf_token': token}, base_url=browser.base_url,
                                follow_redirects=True)
        return 'Sale recorded' in html(r)

    with ThreadPoolExecutor(max_workers=len(cashiers)) as pool:
        results = list(pool.map(sell, cashiers))
    sold = sum(results)
    final = stock_of(dev, 'Last chance')
    assert final >= 0, "stock went negative"
    assert sold + final == 5, "units sold and units left must add up to what we started with"
    assert sold <= 5
    with dev.app.app_context():
        assert dev.Sale.query.count() == sold
        assert dev.db.session.query(dev.db.func.coalesce(dev.db.func.sum(dev.SaleItem.quantity), 0)).scalar() == sold
    if TEST_DB:   # PostgreSQL has no file locking, so every unit must really be sold
        assert sold == 5 and final == 0


def test_simultaneous_restocks_do_not_lose_updates(dev):
    iid = seed_item(dev, 'Counter', stock=0)
    owners = [logged_in(dev) for _ in range(10)]
    gate = threading.Barrier(len(owners))

    def restock(browser):
        token = browser.token('/items')
        gate.wait()
        r = browser.client.post(f'/items/{iid}/restock', data={'quantity': '3', 'csrf_token': token},
                                base_url=browser.base_url, follow_redirects=True)
        return 'Added 3' in html(r)

    with ThreadPoolExecutor(max_workers=len(owners)) as pool:
        ok = sum(pool.map(restock, owners))
    assert stock_of(dev, 'Counter') == ok * 3, "a restock was overwritten and lost"


# ---- the database refuses bad numbers even if the app is bypassed -----------------------------
@pytest.mark.parametrize('fields', [
    {'price_cents': 0}, {'price_cents': -5}, {'stock_quantity': -1}, {'low_stock_threshold': -1},
])
def test_database_rejects_bad_item_numbers(dev, fields):
    values = dict(spaza_id=1, name='Bad', price_cents=100, stock_quantity=1, low_stock_threshold=1)
    values.update(fields)
    with dev.app.app_context():
        dev.db.session.add(dev.Item(**values))
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()


def test_database_rejects_negative_stock_even_with_raw_sql(dev):
    from sqlalchemy import text
    with dev.app.app_context():
        with pytest.raises(IntegrityError):
            dev.db.session.execute(text("UPDATE item SET stock_quantity = -5 WHERE name = 'Bread'"))
            dev.db.session.commit()
        dev.db.session.rollback()


@pytest.mark.parametrize('fields', [{'quantity': 0}, {'quantity': -2}, {'price_cents_at_sale': 0}])
def test_database_rejects_bad_sale_lines(dev, fields):
    staff = logged_in(dev, 'staff1', 'staff123')
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{item_id(dev, "Bread", 1)}': '1'}, page='/sales/new')
    with dev.app.app_context():
        line = dev.SaleItem.query.first()
        for key, value in fields.items():
            setattr(line, key, value)
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()
