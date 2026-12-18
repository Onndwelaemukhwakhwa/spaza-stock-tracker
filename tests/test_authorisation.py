"""Who may do what: the permission table, role checks and protected pages."""
import re

import pytest

from helpers import Browser, html, logged_in, audit_actions

OWNER_ONLY_PAGES = ['/items', '/staff', '/activity', '/sales', '/reports', '/export/sales.csv',
                    '/export/inventory.csv', '/export/stock-movements.csv', '/items/1', '/items/1/history']


def test_permission_table_is_what_we_expect(dev):
    assert {
        'owner': {'sell', 'manage_items', 'manage_staff', 'view_activity',
                  'view_reports', 'refund_sales', 'export_data'},
        'staff': {'sell'},
    } == dev.PERMISSIONS


@pytest.mark.parametrize('path', OWNER_ONLY_PAGES)
def test_staff_are_blocked_from_owner_pages(dev, path):
    staff = logged_in(dev, 'staff1', 'staff123')
    assert staff.get(path).status_code == 403


@pytest.mark.parametrize('path', OWNER_ONLY_PAGES)
def test_owner_can_open_owner_pages(dev, path):
    assert logged_in(dev).get(path).status_code == 200


def test_staff_cannot_use_owner_actions(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    assert staff.post('/staff', {'username': 'sneaky', 'password': 'password99'}, page='/dashboard').status_code == 403
    assert staff.post('/staff/1/remove', page='/dashboard').status_code == 403
    assert staff.post('/staff/1/password', {'password': 'hacked-pw-99'}, page='/dashboard').status_code == 403
    assert staff.post('/items/1/restock', {'quantity': '5'}, page='/dashboard').status_code == 403
    assert staff.post('/items', {'name': 'X', 'price': '1', 'stock': '1', 'threshold': '1'},
                      page='/dashboard').status_code == 403


def test_staff_can_sell_but_do_not_see_reports(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    assert staff.get('/sales/new').status_code == 200
    page = html(staff.get('/dashboard'))
    assert 'Running low' not in page and "Today's sales" not in page


def test_navigation_only_shows_what_the_user_may_open(dev):
    staff_nav = html(logged_in(dev, 'staff1', 'staff123').get('/dashboard'))
    for hidden in ('href="/items"', 'href="/staff"', 'href="/activity"'):
        assert hidden not in staff_nav
    owner_nav = html(logged_in(dev).get('/dashboard'))
    for shown in ('href="/items"', 'href="/staff"', 'href="/activity"'):
        assert shown in owner_nav


def test_blocked_attempts_are_logged(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    staff.get('/items')
    staff.get('/activity')
    assert audit_actions(dev, 'permission_denied') == 2


def test_every_page_except_the_public_ones_needs_a_login(dev):
    public = {'static', 'home', 'login', 'register', 'healthz'}
    anonymous = Browser(dev)
    checked = 0
    for rule in dev.app.url_map.iter_rules():
        if rule.endpoint in public or 'GET' not in rule.methods:
            continue
        path = re.sub(r'<int:\w+>', '1', rule.rule)
        r = anonymous.get(path)
        assert r.status_code == 302 and '/login' in r.headers['Location'], f"{path} is not protected"
        checked += 1
    assert checked >= 14


def test_every_post_only_action_needs_a_login(dev):
    anonymous = Browser(dev)
    for rule in dev.app.url_map.iter_rules():
        if rule.endpoint in ('static', 'login', 'register', 'logout') or 'POST' not in rule.methods:
            continue
        path = re.sub(r'<int:\w+>', '1', rule.rule)
        r = anonymous.post(path, {}, page='/login')
        assert r.status_code == 302 and '/login' in r.headers['Location'], f"POST {path} is not protected"
