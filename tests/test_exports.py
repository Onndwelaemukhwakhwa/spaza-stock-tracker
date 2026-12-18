"""CSV downloads: correct content, owner-only, per shop, and safe to open in Excel."""
import csv
import io

import pytest

from helpers import (add_item, audit_actions, html, insert_sale, item_id, logged_in, register_shop,
                     sa_date, utc_at)


def read_csv(response):
    text = response.get_data(as_text=True)
    assert text.startswith('\ufeff'), "missing the byte-order mark Excel needs"
    return list(csv.reader(io.StringIO(text[1:])))


def test_sales_export_has_one_row_per_line_with_the_right_columns(dev):
    owner = logged_in(dev)
    insert_sale(dev, [('Bread', 2), ('Milk 1L', 1)], when=utc_at(dev, sa_date(dev, 1), 9, 30), method='card')
    r = owner.get('/export/sales.csv')
    assert r.status_code == 200 and r.mimetype == 'text/csv'
    assert 'attachment; filename="sales_' in r.headers['Content-Disposition']
    rows = read_csv(r)
    assert rows[0] == ['sale_id', 'date_time', 'cashier', 'payment', 'status', 'item', 'quantity',
                       'unit_price_rand', 'line_total_rand', 'unit_cost_rand', 'refund_reason']
    assert len(rows) == 3
    assert rows[1][:9] == ['1', f'{sa_date(dev, 1)} 09:30', 'staff1', 'card', 'completed', 'Bread', '2', '18.00', '36.00']
    assert rows[1][9] == '14.00' and rows[2][5] == 'Milk 1L'


def test_sales_export_includes_refunds_and_reasons(dev):
    owner = logged_in(dev)
    insert_sale(dev, [('Bread', 1)], status='refunded', refund_reason='Wrong item')
    row = read_csv(owner.get('/export/sales.csv'))[1]
    assert row[4] == 'refunded' and row[10] == 'Wrong item'


def test_sales_export_respects_the_date_range(dev):
    owner = logged_in(dev)
    insert_sale(dev, [('Bread', 1)], when=utc_at(dev, sa_date(dev, 40), 9))
    insert_sale(dev, [('Milk 1L', 1)])
    rows = read_csv(owner.get('/export/sales.csv', query_string={'range': '7d'}))
    assert [r[5] for r in rows[1:]] == ['Milk 1L']


@pytest.mark.parametrize('name', ['=HYPERLINK("http://evil.example","click")', '+1+1', '-2+3', '@SUM(A1)', '\tTAB'])
def test_spreadsheet_formulas_in_item_names_are_neutralised(dev, name):
    owner = logged_in(dev)
    with dev.app.app_context():
        dev.db.session.add(dev.Item(spaza_id=1, name=name, price_cents=500, cost_cents=300, stock_quantity=4))
        dev.db.session.commit()
    insert_sale(dev, [(name, 1)])
    for path in ('/export/sales.csv', '/export/inventory.csv'):
        cells = [cell for row in read_csv(owner.get(path)) for cell in row]
        assert not any(c[:1] in ('=', '+', '-', '@', '\t') for c in cells), path
        assert any(c.startswith("'") for c in cells), path


def test_numbers_are_not_mangled_by_the_formula_protection(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/adjust', {'change': '-2', 'reason': 'two went mouldy'}, page=f'/items/{iid}')
    rows = read_csv(owner.get('/export/stock-movements.csv', query_string={'range': 'today'}))
    adjustment = next(r for r in rows if r[2] == 'adjustment')
    assert adjustment[3] == '-2' and adjustment[4] == '18'


def test_inventory_export_shows_costs_and_archived_status(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/archive', page=f'/items/{iid}')
    rows = {r[0]: r for r in read_csv(owner.get('/export/inventory.csv'))[1:]}
    assert rows['Bread'][1:] == ['18.00', '14.00', '20', '5', 'archived']
    assert rows['Milk 1L'][-1] == 'yes'


def test_movements_export_lists_who_and_why(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/restock', {'quantity': '4', 'total_cents': '', 'total_cost': '56.00', 'supplier': 'Makro'},
               page='/items')
    rows = read_csv(owner.get('/export/stock-movements.csv', query_string={'range': 'today'}))
    restock = next(r for r in rows if r[2] == 'restock')
    assert restock[1] == 'Bread' and restock[3] == '4' and restock[5] == '56.00'
    assert restock[6] == 'owner1' and restock[8] == 'Supplier: Makro'


def test_every_download_is_logged(dev):
    owner = logged_in(dev)
    for path in ('/export/sales.csv', '/export/inventory.csv', '/export/stock-movements.csv'):
        owner.get(path)
    assert audit_actions(dev, 'data_exported') == 3


def test_exports_are_owner_only_and_per_shop(dev):
    insert_sale(dev, [('Bread', 1)])
    staff = logged_in(dev, 'staff1', 'staff123')
    for path in ('/export/sales.csv', '/export/inventory.csv', '/export/stock-movements.csv'):
        assert staff.get(path).status_code == 403
    other = register_shop(dev, 'Shop B', 'ownerb')
    add_item(other, 'Only B', '5.00', '3', '1')
    assert len(read_csv(other.get('/export/sales.csv'))) == 1                       # header only
    inventory = [r[0] for r in read_csv(other.get('/export/inventory.csv'))[1:]]
    assert inventory == ['Only B']


def test_a_huge_export_is_refused_politely(dev, monkeypatch):
    owner = logged_in(dev)
    insert_sale(dev, [('Bread', 1), ('Milk 1L', 1), ('Airtime R10', 1)])
    monkeypatch.setattr(dev, 'MAX_EXPORT_ROWS', 2)
    r = owner.get('/export/sales.csv', follow_redirects=True)
    assert 'shorter date range' in html(r)
