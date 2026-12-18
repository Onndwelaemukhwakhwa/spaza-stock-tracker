"""Public sign-up cannot be used to flood the system or to grab powers."""
from datetime import timedelta

from helpers import Browser, audit_actions, html


def sign_up(browser, username='newshop', **extra):
    data = {'shop_name': 'Shop', 'location': 'Town', 'username': username,
            'password': 'password99', 'confirm': 'password99'}
    data.update(extra)
    return browser.post('/register', data, follow=True)


def test_normal_sign_up_works_and_logs_the_owner_in(dev):
    r = sign_up(Browser(dev))
    assert 'Welcome, newshop' in html(r)


def test_a_filled_in_honeypot_field_means_a_bot(dev):
    r = sign_up(Browser(dev), website='http://spam.example')
    assert r.status_code == 400 and 'Could not create' in html(r)
    with dev.app.app_context():
        assert dev.User.query.filter_by(username='newshop').first() is None
    assert audit_actions(dev, 'register_bot_blocked') == 1


def test_the_honeypot_field_is_hidden_from_people(dev):
    page = html(Browser(dev).get('/register'))
    assert 'name="website"' in page and 'class="hp"' in page and 'tabindex="-1"' in page


def test_invite_code_is_not_asked_for_unless_configured(dev):
    assert 'invite_code' not in html(Browser(dev).get('/register'))


def test_invite_code_is_required_when_configured(make_app):
    module = make_app({'REGISTRATION_CODE': 'open-sesame-77'})
    assert 'invite_code' in html(Browser(module).get('/register'))
    assert 'not valid' in html(sign_up(Browser(module), invite_code='wrong'))
    assert 'not valid' in html(sign_up(Browser(module)))                 # missing
    assert 'Welcome' in html(sign_up(Browser(module), invite_code='open-sesame-77'))
    assert audit_actions(module, 'register_bad_code') == 2


def test_daily_cap_on_new_shops(make_app):
    module = make_app({'MAX_NEW_SHOPS_PER_DAY': '3'})       # the demo shop counts as one
    assert 'Welcome' in html(sign_up(Browser(module), 'shop1'))
    assert 'Welcome' in html(sign_up(Browser(module), 'shop2'))
    r = sign_up(Browser(module), 'shop3')
    assert r.status_code == 503 and 'paused for today' in html(r)


def test_old_shops_do_not_count_towards_the_daily_cap(make_app):
    module = make_app({'MAX_NEW_SHOPS_PER_DAY': '1'})
    with module.app.app_context():
        for shop in module.Spaza.query.all():
            shop.created_at = module.naive_utc_now() - timedelta(days=2)
        module.db.session.commit()
    assert 'Welcome' in html(sign_up(Browser(module), 'fresh1'))


def test_per_address_limit_survives_new_browsers(dev):
    results = [sign_up(Browser(dev), f'shop{i}').status_code for i in range(7)]
    assert results[:5] == [200] * 5 and results[5:] == [429, 429]


def test_username_collisions_are_reported_not_crashed(dev):
    sign_up(Browser(dev), 'twin')
    assert 'already taken' in html(sign_up(Browser(dev), 'TWIN'))
