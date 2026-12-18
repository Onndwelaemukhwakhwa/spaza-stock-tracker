"""Editing, archiving, searching and correcting items."""
import pytest

from helpers import (add_item, audit_actions, html, item_id, logged_in,
                     register_shop, stock_of)


def edit(owner, iid, **fields):
    data = {'name': 'Bread', 'price': '18.00', 'cost': '14.00', 'threshold': '3'}
    data.update({k: v for k, v in fields.items()})
    return owner.post(f'/items/{iid}/edit', data, page=f'/items/{iid}', follow=True)


def test_edit_changes_every_detail_and_is_logged(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    r = edit(owner, iid, name='Brown Bread', price='19.50', cost='15.25', threshold='8')
    assert 'Item updated' in html(r)
    with dev.app.app_context():
        item = dev.db.session.get(dev.Item, iid)
        assert (item.name, item.price_cents, item.cost_cents, item.low_stock_threshold) == ('Brown Bread', 1950, 1525, 8)
        entry = dev.AuditLog.query.filter_by(action='item_edited').first()
        assert 'price R18.00 -> R19.50' in entry.detail and "name 'Bread' -> 'Brown Bread'" in entry.detail


def test_leaving_cost_empty_clears_it(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    edit(owner, iid, cost='')
    with dev.app.app_context():
        assert dev.db.session.get(dev.Item, iid).cost_cents is None


@pytest.mark.parametrize('fields,message', [
    ({'price': '12.999'}, 'at most 2 decimals'), ({'price': 'inf'}, 'Enter a price'),
    ({'price': '0'}, 'Enter a price'), ({'cost': '-1'}, 'cost price'), ({'cost': '0.001'}, 'cost price'),
    ({'cost': 'abc'}, 'cost price'), ({'name': '  '}, 'name is required'), ({'name': 'x' * 101}, 'name is required'),
    ({'threshold': '-1'}, 'low-stock level'), ({'threshold': 'abc'}, 'low-stock level'),
])
def test_edit_rejects_bad_input_and_changes_nothing(dev, fields, message):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    assert message in html(edit(owner, iid, **fields))
    with dev.app.app_context():
        item = dev.db.session.get(dev.Item, iid)
        assert (item.name, item.price_cents, item.cost_cents, item.low_stock_threshold) == ('Bread', 1800, 1400, 5)


def test_renaming_to_another_items_name_is_refused(dev):
    owner = logged_in(dev)
    assert 'already has that name' in html(edit(owner, item_id(dev, 'Bread', 1), name='Milk 1L'))


def test_saving_an_item_without_renaming_it_is_fine(dev):
    owner = logged_in(dev)
    assert 'Item updated' in html(edit(owner, item_id(dev, 'Bread', 1), price='20.00'))


def test_a_price_change_never_rewrites_old_sales(dev):
    owner = logged_in(dev)
    staff = logged_in(dev, 'staff1', 'staff123')
    iid = item_id(dev, 'Bread', 1)
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{iid}': '2'}, page='/sales/new')
    edit(owner, iid, price='25.00')
    page = html(owner.get('/sales/1'))
    assert 'R18.00' in page and 'R36.00' in page and 'R25.00' not in page


def test_profit_uses_the_cost_at_the_time_of_sale(dev):
    owner = logged_in(dev)
    staff = logged_in(dev, 'staff1', 'staff123')
    iid = item_id(dev, 'Bread', 1)
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{iid}': '1'}, page='/sales/new')
    edit(owner, iid, cost='17.00')
    with dev.app.app_context():
        assert dev.SaleItem.query.first().cost_cents_at_sale == 1400


# ---- archiving -----------------------------------------------------------------------------------
def test_archived_items_leave_sales_and_lists_but_keep_history(dev):
    owner = logged_in(dev)
    staff = logged_in(dev, 'staff1', 'staff123')
    iid = item_id(dev, 'Bread', 1)
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{iid}': '1'}, page='/sales/new')
    assert 'archived' in html(owner.post(f'/items/{iid}/archive', page=f'/items/{iid}', follow=True))
    assert 'Bread' not in html(staff.get('/sales/new'))
    assert 'Bread' not in html(owner.get('/items'))
    assert 'Bread' in html(owner.get('/items?filter=archived'))
    assert 'Bread' in html(owner.get('/sales/1'))                       # history is untouched
    assert audit_actions(dev, 'item_archived') == 1


def test_an_archived_item_cannot_be_sold_even_with_a_forged_form(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/archive', page=f'/items/{iid}')
    r = staff.post('/sales/new', {'payment_method': 'cash', f'qty_{iid}': '3'}, page='/sales/new', follow=True)
    assert 'Add at least one item' in html(r) and stock_of(dev, 'Bread', 1) == 20


def test_archived_items_cannot_be_restocked_or_corrected(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/archive', page=f'/items/{iid}')
    assert 'Archived items cannot be restocked' in html(owner.post(
        f'/items/{iid}/restock', {'quantity': '5'}, page='/items', follow=True))
    assert owner.post(f'/items/{iid}/adjust', {'change': '5', 'reason': 'found some'},
                      page=f'/items/{iid}').status_code == 404
    assert stock_of(dev, 'Bread', 1) == 20


def test_archived_items_are_not_reported_as_running_low(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/adjust', {'change': '-19', 'reason': 'big delivery rotted'}, page=f'/items/{iid}')
    assert 'Bread' in html(owner.get('/dashboard')).split('Running low')[1].split("Today's sales")[0]
    owner.post(f'/items/{iid}/archive', page=f'/items/{iid}')
    assert 'Bread' not in html(owner.get('/dashboard')).split('Running low')[1].split("Today's sales")[0]


def test_restoring_brings_the_item_back_and_names_stay_reserved(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/archive', page=f'/items/{iid}')
    r = owner.post('/items', {'name': 'Bread', 'price': '5', 'stock': '1', 'threshold': '1'}, page='/items', follow=True)
    assert 'may be archived' in html(r)
    assert 'back in your shop' in html(owner.post(f'/items/{iid}/restore', page=f'/items/{iid}', follow=True))
    assert 'Bread' in html(owner.get('/items'))


def test_archiving_twice_or_restoring_an_active_item_is_a_404(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    assert owner.post(f'/items/{iid}/restore', page=f'/items/{iid}').status_code == 404
    owner.post(f'/items/{iid}/archive', page=f'/items/{iid}')
    assert owner.post(f'/items/{iid}/archive', page=f'/items/{iid}').status_code == 404


# ---- searching and paging -------------------------------------------------------------------
def test_search_is_case_insensitive_and_treats_wildcards_as_text(dev):
    owner = logged_in(dev)
    assert 'Bread' in html(owner.get('/items?q=bre')) and 'Milk' not in html(owner.get('/items?q=bre'))
    for wildcard in ('%', '_', '%%', 'B_ead', '\\'):
        page = html(owner.get('/items', query_string={'q': wildcard}))
        assert 'No items match' in page, wildcard


def test_low_stock_filter(dev):
    owner = logged_in(dev)
    add_item(owner, 'Almost gone', '5.00', '1', '3')
    page = html(owner.get('/items?filter=low'))
    assert 'Almost gone' in page and 'Bread' not in page


def test_items_are_paged_and_bad_page_numbers_are_harmless(dev):
    owner = logged_in(dev)
    for i in range(30):
        add_item(owner, f'Item {i:02d}', '5.00', '9', '1')
    first, second = html(owner.get('/items')), html(owner.get('/items?page=2'))
    assert 'Page 1 of 2' in first and 'Page 2 of 2' in second
    assert 'Item 00' in first and 'Item 29' in second and 'Item 29' not in first
    for bad in ('0', '-4', 'abc', '99999', '1e3'):
        assert owner.get('/items', query_string={'page': bad}).status_code == 200


def test_margin_is_shown_when_a_cost_is_known(dev):
    owner = logged_in(dev)
    page = html(owner.get('/items'))
    assert '22%' in page                                 # Bread: sells R18.00, costs R14.00
    add_item(owner, 'No cost item', '10.00', '5', '1')
    assert 'No cost item' in html(owner.get('/items'))


def test_cost_is_optional_and_validated_when_adding(dev):
    owner = logged_in(dev)
    ok = owner.post('/items', {'name': 'With cost', 'price': '10', 'cost': '7.50', 'stock': '1', 'threshold': '1'},
                    page='/items', follow=True)
    assert 'Item added' in html(ok)
    bad = owner.post('/items', {'name': 'Bad cost', 'price': '10', 'cost': '7.555', 'stock': '1', 'threshold': '1'},
                     page='/items', follow=True)
    assert 'cost price' in html(bad)


# ---- who may do this ------------------------------------------------------------------------
@pytest.mark.parametrize('method,path,data', [
    ('get', '/items/{id}', None), ('get', '/items/{id}/history', None),
    ('post', '/items/{id}/edit', {'name': 'X', 'price': '5', 'threshold': '1'}),
    ('post', '/items/{id}/archive', {}), ('post', '/items/{id}/adjust', {'change': '1', 'reason': 'because'}),
    ('post', '/items/{id}/restock', {'quantity': '1'}),
])
def test_other_shops_cannot_touch_my_items(dev, method, path, data):
    other = register_shop(dev, 'Shop B', 'ownerb')
    iid = item_id(dev, 'Bread', 1)
    url = path.format(id=iid)
    r = other.get(url) if method == 'get' else other.post(url, data, page='/items')
    assert r.status_code == 404
    assert stock_of(dev, 'Bread', 1) == 20


def test_staff_cannot_use_item_management(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    iid = item_id(dev, 'Bread', 1)
    for path in (f'/items/{iid}', f'/items/{iid}/history'):
        assert staff.get(path).status_code == 403
    for path in ('edit', 'archive', 'adjust', 'restock'):
        assert staff.post(f'/items/{iid}/{path}', {'quantity': '1'}, page='/dashboard').status_code == 403
