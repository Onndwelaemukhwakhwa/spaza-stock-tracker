"""Each shop only ever sees and changes its own data."""
from helpers import (Browser, add_item, html, item_id, logged_in,
                     register_shop, stock_of)


def two_shops(dev):
    a = logged_in(dev)                       # seeded shop A (owner1)
    b = register_shop(dev, 'Shop B', 'ownerb')
    add_item(b, 'Secret B item', '9.00', '7', '2')
    return a, b


def test_item_lists_do_not_leak(dev):
    a, b = two_shops(dev)
    assert 'Secret B item' not in html(a.get('/items'))
    assert 'Secret B item' not in html(a.get('/sales/new'))
    assert 'Bread' not in html(b.get('/items'))


def test_same_item_name_is_allowed_in_different_shops(dev):
    a, b = two_shops(dev)
    add_item(b, 'Bread', '19.00', '4', '1')     # A already has Bread
    assert 'R19.00' in html(b.get('/items')) and 'R18.00' in html(a.get('/items'))


def test_owner_cannot_restock_another_shops_item(dev):
    a, b = two_shops(dev)
    target = item_id(dev, 'Secret B item')
    r = a.post(f'/items/{target}/restock', {'quantity': '50'}, page='/items')
    assert r.status_code == 404
    assert stock_of(dev, 'Secret B item') == 7


def test_forged_quantity_field_for_another_shops_item_is_ignored(dev):
    a, b = two_shops(dev)
    target = item_id(dev, 'Secret B item')
    bread = item_id(dev, 'Bread', 1)
    staff = logged_in(dev, 'staff1', 'staff123')
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{target}': '3', f'qty_{bread}': '1'},
               page='/sales/new')
    assert stock_of(dev, 'Secret B item') == 7
    assert stock_of(dev, 'Bread', 1) == 19


def test_owner_cannot_manage_another_shops_staff(dev):
    a, b = two_shops(dev)
    with dev.app.app_context():
        staff_id = dev.User.query.filter_by(username='staff1').first().id
    for action, data in (('remove', {}), ('restore', {}), ('password', {'password': 'hijack-pw-99'})):
        r = b.post(f'/staff/{staff_id}/{action}', data, page='/staff')
        assert r.status_code == 404, action
    assert 'Welcome' in html(Browser(dev).login('staff1', 'staff123'))


def test_owner_cannot_remove_an_owner_account(dev):
    a, b = two_shops(dev)
    with dev.app.app_context():
        owner_id = dev.User.query.filter_by(username='owner1').first().id
    assert a.post(f'/staff/{owner_id}/remove', page='/staff').status_code == 404


def test_activity_logs_are_separate(dev):
    a, b = two_shops(dev)
    assert 'ownerb' not in html(a.get('/activity'))
    assert 'owner1' not in html(b.get('/activity'))
    assert 'Secret B item' in html(b.get('/activity'))
    assert 'Secret B item' not in html(a.get('/activity'))


def test_dashboard_totals_are_per_shop(dev):
    a, b = two_shops(dev)
    seller = register_shop(dev, 'Shop C', 'ownerc')  # a third shop
    add_item(seller, 'Thing', '10.00', '5', '1')
    seller.post('/sales/new', {'payment_method': 'cash', f'qty_{item_id(dev, "Thing")}': '2'},
                page='/sales/new')
    assert 'R20.00' in html(seller.get('/dashboard'))
    assert 'R20.00' not in html(a.get('/dashboard'))
    assert 'R20.00' not in html(b.get('/dashboard'))


def test_a_new_account_always_lands_in_its_own_new_shop(dev):
    b = Browser(dev)
    b.post('/register', {'shop_name': 'Mine', 'location': 'X', 'username': 'forger',
                         'password': 'password99', 'confirm': 'password99',
                         'role': 'owner', 'spaza_id': '1', 'id': '1', 'active': 'true'}, follow=True)
    with dev.app.app_context():
        user = dev.User.query.filter_by(username='forger').first()
        assert user.spaza_id != 1 and user.role == 'owner' and user.spaza.name == 'Mine'
