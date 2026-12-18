"""Rate limits live in the database, so every worker shares them and memory cannot fill up."""
from datetime import timedelta

from helpers import Browser


def fail_logins(b, n, username='owner1'):
    for _ in range(n):
        b.login(username, 'wrong-password')


def test_there_is_no_in_memory_counter_left(dev):
    assert not hasattr(dev, '_hits')


def test_lockout_is_shared_between_separate_server_processes(make_app):
    """A second copy of the app (like another gunicorn worker) sees the same lockout."""
    worker_1 = make_app()
    fail_logins(Browser(worker_1), 5)
    worker_2 = make_app(init=False)            # separate module, same database
    r = Browser(worker_2).login('owner1', 'owner123')
    assert r.status_code == 429


def test_lockout_survives_a_restart(make_app):
    first = make_app()
    fail_logins(Browser(first), 5)
    restarted = make_app(init=False)
    assert Browser(restarted).login('owner1', 'owner123').status_code == 429


def test_one_address_trying_many_usernames_is_stopped(dev):
    b = Browser(dev)
    for i in range(20):
        b.login(f'user{i}', 'wrong-password')
    assert b.login('owner1', 'owner123').status_code == 429


def test_the_limiter_stores_hashes_not_raw_usernames(dev):
    Browser(dev).login('SomeUnusualName', 'wrong-password')
    with dev.app.app_context():
        rows = dev.RateLimitHit.query.all()
        assert rows and all('SomeUnusualName'.lower() not in r.key for r in rows)
        assert all(len(r.key) == 40 for r in rows)


def test_absurdly_long_usernames_cannot_break_the_limiter(dev):
    r = Browser(dev).login('u' * 200000, 'wrong-password')
    assert r.status_code in (200, 413)


def test_old_rows_are_deleted_so_the_table_cannot_grow_forever(dev):
    with dev.app.app_context():
        old = dev.naive_utc_now() - timedelta(hours=5)
        dev.db.session.add_all([dev.RateLimitHit(bucket='login', key='k' * 40, created_at=old)
                                for _ in range(100)])
        dev.db.session.add(dev.RateLimitHit(bucket='login', key='f' * 40))   # fresh row
        dev.db.session.commit()
        dev.prune_rate_limits()
        assert dev.RateLimitHit.query.count() == 1


def test_the_prune_command_removes_old_rows(dev):
    with dev.app.app_context():
        dev.db.session.add(dev.RateLimitHit(bucket='x', key='k' * 40,
                                            created_at=dev.naive_utc_now() - timedelta(days=3)))
        dev.db.session.commit()
    result = dev.app.test_cli_runner().invoke(args=['prune-audit'])
    assert result.exit_code == 0
    with dev.app.app_context():
        assert dev.RateLimitHit.query.count() == 0


def test_a_limit_window_expires(dev):
    with dev.app.app_context():
        for _ in range(5):
            dev.db.session.add(dev.RateLimitHit(bucket='t', key=dev._rate_key('who'),
                                                created_at=dev.naive_utc_now() - timedelta(seconds=400)))
        dev.db.session.commit()
        assert dev.too_many('t', 'who', 5, 300) is False   # all older than the 5-minute window
        assert dev.too_many('t', 'who', 5, 600) is True


def test_sign_ups_are_limited_per_address(dev):
    b = Browser(dev)
    codes = []
    for i in range(7):
        r = b.post('/register', {'shop_name': 'S', 'location': 'L', 'username': f'shopper{i}',
                                 'password': 'password99', 'confirm': 'password99'})
        codes.append(r.status_code)
        b = Browser(dev)
    assert codes[:5] == [302] * 5 and codes[5:] == [429, 429]
