"""Cross-site request forgery: every form action needs the secret token."""
import re

import pytest

from helpers import Browser, html, logged_in

POST_PATHS = ['/login', '/register', '/logout', '/items', '/items/1/restock', '/sales/new',
              '/staff', '/staff/1/remove', '/staff/1/restore', '/staff/1/password',
              '/account/password', '/items/1/edit', '/items/1/archive', '/items/1/restore',
              '/items/1/adjust', '/sales/1/refund']


@pytest.mark.parametrize('path', POST_PATHS)
def test_posting_without_a_token_is_rejected(dev, path):
    owner = logged_in(dev)
    r = owner.post(path, {'username': 'x', 'password': 'y'}, token=False)
    assert r.status_code == 400


@pytest.mark.parametrize('path', POST_PATHS)
def test_a_forged_token_is_rejected(dev, path):
    owner = logged_in(dev)
    r = owner.client.post(path, data={'csrf_token': 'forged-token'}, base_url=owner.base_url)
    assert r.status_code == 400


def test_a_token_from_another_session_does_not_work(dev):
    attacker = Browser(dev)
    stolen = attacker.token('/login')
    victim = Browser(dev)
    victim.token('/login')
    r = victim.client.post('/login', data={'username': 'owner1', 'password': 'owner123',
                                           'csrf_token': stolen}, base_url=victim.base_url)
    assert r.status_code == 400


def test_logout_cannot_be_triggered_by_a_plain_link(dev):
    owner = logged_in(dev)
    assert owner.get('/logout').status_code == 405
    assert 'Welcome' in html(owner.get('/dashboard'))


def test_every_form_in_every_page_carries_a_token(dev):
    owner = logged_in(dev)
    for page in ['/dashboard', '/items', '/items/1', '/sales/new', '/sales/1', '/staff', '/activity',
                 '/account/password', '/reports', '/sales']:
        text = html(owner.get(page))
        for form in re.findall(r'<form\b[^>]*method="post"[^>]*>.*?</form>', text, re.S):
            assert 'name="csrf_token"' in form, f"form without token on {page}"
    for page in ['/login', '/register']:
        text = html(Browser(dev).get(page))
        assert 'name="csrf_token"' in text


def test_rejected_forms_are_recorded(dev):
    from helpers import audit_actions
    Browser(dev).post('/login', {'username': 'a', 'password': 'b'}, token=False)
    assert audit_actions(dev, 'csrf_failed') == 1
