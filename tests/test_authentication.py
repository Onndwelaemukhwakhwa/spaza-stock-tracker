"""Logging in, failing to log in, lockouts and password rules."""
from helpers import Browser, html, logged_in


def test_correct_password_logs_in(dev):
    r = Browser(dev).login('owner1', 'owner123')
    assert r.status_code == 200 and 'Welcome, owner1' in html(r)


def test_unknown_user_and_wrong_password_look_identical(dev):
    wrong_password = Browser(dev).login('owner1', 'nope-nope')
    unknown_user = Browser(dev).login('nobody-here', 'nope-nope')
    assert wrong_password.status_code == unknown_user.status_code == 200
    assert 'Wrong username or password' in html(wrong_password)
    assert 'Wrong username or password' in html(unknown_user)


def test_username_is_not_case_sensitive(dev):
    assert 'Welcome' in html(Browser(dev).login('OWNER1', 'owner123'))


def test_five_failures_lock_the_login_even_for_the_right_password(dev):
    b = Browser(dev)
    for _ in range(5):
        b.login('owner1', 'wrong-password')
    r = b.login('owner1', 'owner123')
    assert r.status_code == 429
    assert 'Too many attempts' in html(r)


def test_lockout_only_affects_the_attacked_username(dev):
    b = Browser(dev)
    for _ in range(5):
        b.login('owner1', 'wrong-password')
    assert 'Welcome' in html(Browser(dev).login('staff1', 'staff123'))


def test_a_successful_login_resets_the_failure_count(dev):
    b = Browser(dev)
    for _ in range(4):
        b.login('owner1', 'wrong-password')
    assert 'Welcome' in html(Browser(dev).login('owner1', 'owner123'))
    for _ in range(4):
        b.login('owner1', 'wrong-password')
    assert 'Welcome' in html(Browser(dev).login('owner1', 'owner123'))


def test_removed_staff_cannot_log_in_and_get_no_hint_why(dev):
    owner = logged_in(dev)
    staff_id = _staff_id(dev)
    owner.post(f'/staff/{staff_id}/remove', page='/staff')
    r = Browser(dev).login('staff1', 'staff123')
    assert 'Wrong username or password' in html(r)


def test_huge_inputs_are_rejected_politely(dev):
    r = Browser(dev).login('a' * 5000, 'p' * 5000)
    assert r.status_code == 200 and 'Wrong username or password' in html(r)


def test_unknown_users_still_cost_one_password_hash(dev, monkeypatch):
    """No timing leak: a missing username must do the same hashing work as a real one."""
    calls = []
    original = dev.check_password_hash

    def spy(stored, password):
        calls.append(stored)
        return original(stored, password)

    monkeypatch.setattr(dev, 'check_password_hash', spy)
    Browser(dev).login('nobody-here', 'whatever-123')
    assert calls == [dev.DUMMY_HASH]


def test_registration_password_rules(dev):
    def attempt(password, confirm=None):
        return html(Browser(dev).post('/register', {
            'shop_name': 'S', 'location': 'L', 'username': 'newowner',
            'password': password, 'confirm': confirm or password}, follow=True))
    assert 'at least 8' in attempt('short')
    assert 'at most 128' in attempt('x' * 129)
    assert 'do not match' in attempt('password99', 'password98')
    assert 'Welcome' in attempt('password99')


def test_change_password_rules(dev):
    b = logged_in(dev)

    def change(current, new, confirm=None):
        return html(b.post('/account/password', {'current': current, 'new': new,
                                                 'confirm': confirm or new},
                           page='/account/password', follow=True))
    assert 'not correct' in change('WRONG', 'newpassword1')
    assert 'different' in change('owner123', 'owner123')
    assert 'at least 8' in change('owner123', 'abc')
    assert 'do not match' in change('owner123', 'newpassword1', 'newpassword2')
    assert 'Password changed' in change('owner123', 'newpassword1')
    assert 'Wrong username' in html(Browser(dev).login('owner1', 'owner123'))
    assert 'Welcome' in html(Browser(dev).login('owner1', 'newpassword1'))


def test_change_password_attempts_are_limited(dev):
    b = logged_in(dev)
    for _ in range(5):
        b.post('/account/password', {'current': 'nope', 'new': 'whatever123', 'confirm': 'whatever123'},
               page='/account/password')
    r = b.post('/account/password', {'current': 'owner123', 'new': 'whatever123', 'confirm': 'whatever123'},
               page='/account/password')
    assert r.status_code == 429


def _staff_id(module):
    with module.app.app_context():
        return module.User.query.filter_by(username='staff1').first().id
