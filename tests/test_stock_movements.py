"""Every change to stock leaves a record, and the records always add up."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest
from sqlalchemy.exc import IntegrityError

from helpers import (add_item, html, item_id, logged_in, movements, stock_of)


def test_opening_stock_is_recorded_when_an_item_is_added(dev):
    owner = logged_in(dev)
    add_item(owner, 'Fresh', '5.00', '12', '2')
    add_item(owner, 'Empty', '5.00', '0', '2')
    assert movements(dev, 'Fresh') == [('initial', 12, 12, None, 'Opening stock', None)]
    assert movements(dev, 'Empty') == []


def test_a_sale_records_a_negative_movement_linked_to_the_sale(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{item_id(dev, "Bread", 1)}': '3'}, page='/sales/new')
    kind, change, after, cost, note, sale_id = movements(dev, 'Bread')[-1]
    assert (kind, change, after, sale_id) == ('sale', -3, 17, 1)


def test_restock_records_cost_and_supplier(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/restock', {'quantity': '10', 'total_cost': '140.00', 'supplier': 'Makro',
                                         'from': 'detail'}, page=f'/items/{iid}')
    owner.post(f'/items/{iid}/restock', {'quantity': '5'}, page='/items')
    rows = movements(dev, 'Bread')
    assert rows[-2] == ('restock', 10, 30, 14000, 'Supplier: Makro', None)
    assert rows[-1] == ('restock', 5, 35, None, None, None)


def test_a_bad_restock_cost_is_refused_and_nothing_changes(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    r = owner.post(f'/items/{iid}/restock', {'quantity': '10', 'total_cost': '12.345'}, page='/items', follow=True)
    assert 'total cost' in html(r) and stock_of(dev, 'Bread', 1) == 20


@pytest.mark.parametrize('change,reason,ok', [
    ('5', 'found in the storeroom', True), ('-4', 'damaged', True), ('0', 'nothing', False),
    ('-21', 'too many', False), ('3', 'ab', False), ('3', '', False), ('x', 'valid reason', False),
    ('1000001', 'valid reason', False),
])
def test_stock_corrections(dev, change, reason, ok):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    before = len(movements(dev, 'Bread'))
    owner.post(f'/items/{iid}/adjust', {'change': change, 'reason': reason}, page=f'/items/{iid}')
    if ok:
        assert stock_of(dev, 'Bread', 1) == 20 + int(change) and len(movements(dev, 'Bread')) == before + 1
        assert movements(dev, 'Bread')[-1][0] == 'adjustment' and reason in movements(dev, 'Bread')[-1][4]
    else:
        assert stock_of(dev, 'Bread', 1) == 20 and len(movements(dev, 'Bread')) == before


def test_a_failed_sale_leaves_no_movement_behind(dev, monkeypatch):
    staff = logged_in(dev, 'staff1', 'staff123')
    bread, milk = item_id(dev, 'Bread', 1), item_id(dev, 'Milk 1L', 1)
    real = dev.deduct_stock
    monkeypatch.setattr(dev, 'deduct_stock',
                        lambda i, s, q: False if i == max(bread, milk) else real(i, s, q))
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{bread}': '1', f'qty_{milk}': '1'}, page='/sales/new')
    assert all(m[0] == 'initial' for m in movements(dev, 'Bread') + movements(dev, 'Milk 1L'))


def test_the_records_always_add_up_to_the_stock(dev):
    """Sell, restock, correct and refund in a mixed order: the log must match the shelf."""
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    bread, milk = item_id(dev, 'Bread', 1), item_id(dev, 'Milk 1L', 1)
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{bread}': '4', f'qty_{milk}': '2'}, page='/sales/new')
    owner.post(f'/items/{bread}/restock', {'quantity': '30', 'total_cost': '300'}, page='/items')
    staff.post('/sales/new', {'payment_method': 'card', f'qty_{bread}': '7'}, page='/sales/new')
    owner.post(f'/items/{milk}/adjust', {'change': '-3', 'reason': 'milk went off'}, page=f'/items/{milk}')
    owner.post('/sales/1/refund', {'reason': 'customer changed mind', 'confirm': 'yes'}, page='/sales/1')
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{milk}': '5'}, page='/sales/new')
    with dev.app.app_context():
        for item in dev.Item.query.all():
            rows = dev.StockMovement.query.filter_by(item_id=item.id).order_by(dev.StockMovement.id).all()
            assert sum(m.quantity_change for m in rows) == item.stock_quantity, item.name
            assert rows[-1].stock_after == item.stock_quantity
            balance = 0
            for m in rows:
                balance += m.quantity_change
                assert m.stock_after == balance, (item.name, m.kind)


def test_history_page_lists_newest_first_and_pages(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    with dev.app.app_context():
        for n in range(60):
            dev.db.session.add(dev.StockMovement(spaza_id=1, item_id=iid, kind='restock', quantity_change=1,
                                                 stock_after=21 + n, note=f'delivery {n}'))
        dev.db.session.commit()
    first, second = html(owner.get(f'/items/{iid}/history')), html(owner.get(f'/items/{iid}/history?page=2'))
    assert 'delivery 59' in first and 'delivery 0' not in first and 'Page 1 of 2' in first
    assert 'delivery 0' in second and 'Opening stock' in second


@pytest.mark.parametrize('fields', [{'quantity_change': 0}, {'stock_after': -1}, {'kind': 'theft'}, {'cost_cents': -5}])
def test_the_database_refuses_nonsense_movements(dev, fields):
    values = dict(spaza_id=1, item_id=1, kind='restock', quantity_change=1, stock_after=5)
    values.update(fields)
    with dev.app.app_context():
        dev.db.session.add(dev.StockMovement(**values))
        with pytest.raises(IntegrityError):
            dev.db.session.commit()
        dev.db.session.rollback()


def test_many_simultaneous_changes_never_break_the_books(dev):
    owner = logged_in(dev)
    add_item(owner, 'Busy item', '5.00', '10', '1')
    iid = item_id(dev, 'Busy item', 1)
    cashiers = [logged_in(dev, 'staff1', 'staff123') for _ in range(8)]
    owners = [logged_in(dev) for _ in range(4)]
    gate = threading.Barrier(len(cashiers) + len(owners))

    def sell(b):
        tok = b.token('/sales/new')
        gate.wait()
        b.client.post('/sales/new', data={'payment_method': 'cash', f'qty_{iid}': '2', 'csrf_token': tok},
                      base_url=b.base_url)

    def restock(b):
        tok = b.token('/items')
        gate.wait()
        b.client.post(f'/items/{iid}/restock', data={'quantity': '3', 'csrf_token': tok}, base_url=b.base_url)

    with ThreadPoolExecutor(max_workers=12) as pool:
        jobs = [pool.submit(sell, b) for b in cashiers] + [pool.submit(restock, b) for b in owners]
        for j in jobs:
            j.result()
    with dev.app.app_context():
        item = dev.db.session.get(dev.Item, iid)
        rows = dev.StockMovement.query.filter_by(item_id=iid).all()
        assert item.stock_quantity >= 0
        assert sum(m.quantity_change for m in rows) == item.stock_quantity
        assert all(m.stock_after >= 0 for m in rows)
