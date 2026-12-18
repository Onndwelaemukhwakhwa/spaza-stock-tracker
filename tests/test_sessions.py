"""Cookies and sessions: flags, expiry, fixation and instant invalidation."""
from datetime import timedelta

from conftest import PROD_URL
from helpers import Browser, html, logged_in


def _session_cookie(response):
    return next(h for h in response.headers.getlist('Set-Cookie') if h.startswith('session='))


def test_cookie_is_httponly_and_samesite(dev):
    cookie = _session_cookie(Browser(dev).login('owner1', 'owner123', follow=False))
    assert 'HttpOnly' in cookie and 'SameSite=Lax' in cookie
    assert 'Secure' not in cookie  # development runs on plain http


def test_cookie_is_secure_in_production(prod):
    cookie = _session_cookie(Browser(prod, PROD_URL).login('owner1', 'owner123', follow=False))
    assert 'Secure' in cookie and 'HttpOnly' in cookie and 'SameSite=Lax' in cookie


def test_sessions_expire_after_eight_hours(dev):
    assert dev.app.config['PERMANENT_SESSION_LIFETIME'] == timedelta(hours=8)


def test_logging_in_throws_away_anything_in_the_old_session(dev):
    b = Browser(dev)
    b.get('/login')
    with b.client.session_transaction() as s:
        s['planted'] = 'attacker-value'
    b.login('owner1', 'owner123')
    with b.client.session_transaction() as s:
        assert 'planted' not in s and s['user_id']


def test_a_tampered_cookie_is_ignored(dev):
    b = Browser(dev)
    b.client.set_cookie('session', 'eyJ1c2VyX2lkIjoxLCJzdiI6MH0.forged.signature', domain='localhost')
    r = b.get('/dashboard')
    assert r.status_code == 302 and '/login' in r.headers['Location']


def test_logout_ends_the_session(dev):
    b = logged_in(dev)
    b.logout()
    assert b.get('/dashboard').status_code == 302


def test_removing_staff_kicks_them_out_immediately(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    assert staff.get('/sales/new').status_code == 200
    owner.post(f'/staff/{_id(dev, "staff1")}/remove', page='/staff')
    assert staff.get('/sales/new').status_code == 302


def test_restoring_staff_does_not_revive_old_sessions(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    sid = _id(dev, 'staff1')
    owner.post(f'/staff/{sid}/remove', page='/staff')
    owner.post(f'/staff/{sid}/restore', page='/staff')
    assert staff.get('/sales/new').status_code == 302          # old cookie stays dead
    assert 'Welcome' in html(Browser(dev).login('staff1', 'staff123'))  # fresh login works


def test_resetting_a_staff_password_logs_them_out(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    owner.post(f'/staff/{_id(dev, "staff1")}/password', {'password': 'brandnew-pw-1'}, page='/staff')
    assert staff.get('/sales/new').status_code == 302
    assert 'Welcome' in html(Browser(dev).login('staff1', 'brandnew-pw-1'))
    assert 'Wrong' in html(Browser(dev).login('staff1', 'staff123'))


def test_changing_your_password_logs_out_other_devices_but_not_this_one(dev):
    phone, laptop = logged_in(dev), logged_in(dev)
    laptop.post('/account/password', {'current': 'owner123', 'new': 'newpassword9',
                                      'confirm': 'newpassword9'}, page='/account/password')
    assert laptop.get('/dashboard').status_code == 200
    assert phone.get('/dashboard').status_code == 302


def test_a_deleted_user_s_cookie_stops_working(dev):
    b = logged_in(dev, 'staff1', 'staff123')
    with dev.app.app_context():
        user = dev.User.query.filter_by(username='staff1').first()
        user.active = False
        dev.db.session.commit()
    assert b.get('/sales/new').status_code == 302


def _id(module, username):
    with module.app.app_context():
        return module.User.query.filter_by(username=username).first().id
