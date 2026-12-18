"""Production must fail CLOSED: anything unclear stops the app instead of weakening it."""
import pytest

from conftest import PROD_ENV, PROD_URL
from helpers import Browser, html, logged_in


# ---- refusing to start with unsafe settings --------------------------------------------------
@pytest.mark.parametrize('secret', ['', 'dev-only-key', 'changeme', 'short', 'x' * 31, 'SECRET'])
def test_production_refuses_a_missing_or_weak_secret_key(make_app, secret):
    with pytest.raises(RuntimeError, match='SECRET_KEY'):
        make_app({**PROD_ENV, 'SECRET_KEY': secret}, init=False)


def test_production_accepts_a_strong_secret_key(make_app):
    assert make_app({**PROD_ENV, 'SECRET_KEY': 'a' * 32}, init=False).IS_PROD is True


def test_production_requires_allowed_hosts(make_app):
    with pytest.raises(RuntimeError, match='ALLOWED_HOSTS'):
        make_app({**PROD_ENV, 'ALLOWED_HOSTS': ''}, init=False)


@pytest.mark.parametrize('value', ['prod', 'Production!', 'live', 'staging'])
def test_unknown_app_env_values_stop_the_app(make_app, value):
    with pytest.raises(RuntimeError, match='APP_ENV'):
        make_app({'APP_ENV': value}, init=False)


def test_app_env_is_case_insensitive(make_app):
    assert make_app({**PROD_ENV, 'APP_ENV': 'PRODUCTION'}, init=False).IS_PROD is True


@pytest.mark.parametrize('marker', ['RENDER', 'DYNO', 'RAILWAY_ENVIRONMENT', 'FLY_APP_NAME', 'K_SERVICE'])
def test_forgetting_app_env_on_a_hosting_platform_stops_the_app(make_app, marker):
    with pytest.raises(RuntimeError, match='hosting platform'):
        make_app({marker: 'true'}, init=False)          # development mode + hosting marker


def test_render_hostname_is_allowed_automatically(make_app):
    module = make_app({'APP_ENV': 'production', 'SECRET_KEY': 'k' * 64, 'RENDER': 'true',
                       'RENDER_EXTERNAL_HOSTNAME': 'my-shop.onrender.com'}, init=False)
    assert module.ALLOWED_HOSTS == ['my-shop.onrender.com']


def test_development_defaults_are_friendly(make_app):
    module = make_app(init=False)
    assert module.IS_PROD is False and module.ALLOWED_HOSTS == []


# ---- behaviour of a correctly configured production app ---------------------------------------
def test_plain_http_is_redirected_to_the_configured_domain(prod):
    r = Browser(prod, 'http://example.test').get('/login?next=%2Fitems')
    assert r.status_code == 301
    assert r.headers['Location'] == 'https://example.test/login?next=%2Fitems'


def test_a_forged_host_header_is_rejected_and_never_used_in_a_redirect(prod):
    for base in ('http://evil.test', 'https://evil.test'):
        r = Browser(prod, base).get('/login')
        assert r.status_code == 400
        assert 'evil.test' not in r.headers.get('Location', '')


def test_x_forwarded_host_is_ignored(prod):
    r = Browser(prod, 'http://example.test', {'X-Forwarded-Host': 'evil.test'}).get('/login')
    assert r.status_code == 301 and r.headers['Location'].startswith('https://example.test/')


def test_health_check_works_over_http_and_from_any_host(prod):
    assert Browser(prod, 'http://some-internal-host').get('/healthz').status_code == 200


def test_production_sends_hsts_and_secure_cookies(prod):
    r = Browser(prod, PROD_URL).login('owner1', 'owner123', follow=False)
    assert 'Strict-Transport-Security' in r.headers
    assert any('Secure' in h for h in r.headers.getlist('Set-Cookie'))


def test_production_works_end_to_end_over_https(prod):
    b = logged_in(prod, base_url=PROD_URL)
    assert b.get('/items').status_code == 200
    assert 'Welcome' in html(b.get('/dashboard'))


def test_proxy_headers_decide_the_client_address(make_app):
    module = make_app(PROD_ENV)
    b = Browser(module, PROD_URL)
    b.login('owner1', 'wrong-password', headers={'X-Forwarded-For': '1.2.3.4, 5.6.7.8'})
    with module.app.app_context():
        assert module.AuditLog.query.filter_by(action='login_failed').first().ip == '5.6.7.8'


def test_more_proxies_means_trusting_further_back(make_app):
    module = make_app({**PROD_ENV, 'PROXY_HOPS': '2'})
    Browser(module, PROD_URL).login('owner1', 'wrong-password',
                                    headers={'X-Forwarded-For': '1.2.3.4, 5.6.7.8'})
    with module.app.app_context():
        assert module.AuditLog.query.filter_by(action='login_failed').first().ip == '1.2.3.4'


def test_garbage_in_the_forwarded_header_is_never_stored_or_trusted(make_app):
    module = make_app(PROD_ENV)
    Browser(module, PROD_URL).login('owner1', 'wrong-password',
                                    headers={'X-Forwarded-For': "drop table users; --<script>alert('x')</script>"})
    with module.app.app_context():
        assert module.AuditLog.query.filter_by(action='login_failed').first().ip == 'invalid'


# ---- no default accounts in production ----------------------------------------------------------
def test_production_never_creates_demo_accounts_by_itself(make_app):
    module = make_app({**PROD_ENV, 'AUTO_INIT_DB': 'true'}, init=False, empty=True)
    with module.app.app_context():
        assert module.User.query.count() == 0 and module.Spaza.query.count() == 0


def test_seed_demo_command_refuses_missing_or_default_passwords_in_production(make_app):
    module = make_app(PROD_ENV, seed=False)
    runner = module.app.test_cli_runner()
    assert runner.invoke(args=['seed-demo']).exit_code != 0
    for bad in ('owner123', 'staff123', 'short'):
        result = runner.invoke(args=['seed-demo'], env={'DEMO_OWNER_PASSWORD': bad,
                                                         'DEMO_STAFF_PASSWORD': 'a-long-unique-pass-1'})
        assert result.exit_code != 0
    with module.app.app_context():
        assert module.User.query.count() == 0


def test_seed_demo_command_uses_passwords_from_the_environment(make_app, monkeypatch):
    module = make_app(PROD_ENV, seed=False)
    monkeypatch.setenv('DEMO_OWNER_PASSWORD', 'owner-unique-pass-1')
    monkeypatch.setenv('DEMO_STAFF_PASSWORD', 'staff-unique-pass-1')
    runner = module.app.test_cli_runner()
    assert runner.invoke(args=['seed-demo']).exit_code == 0
    again = runner.invoke(args=['seed-demo'])
    assert again.exit_code == 0 and 'already exist' in again.output
    assert 'Welcome' in html(Browser(module, PROD_URL).login('owner1', 'owner-unique-pass-1'))
    assert 'Wrong' in html(Browser(module, PROD_URL).login('owner1', 'owner123'))
    assert 'Welcome' in html(Browser(module, PROD_URL).login('staff1', 'staff-unique-pass-1'))


def test_development_seeding_uses_the_documented_demo_passwords(make_app):
    module = make_app(seed=False)
    assert module.app.test_cli_runner().invoke(args=['seed-demo']).exit_code == 0
    assert 'Welcome' in html(Browser(module).login('owner1', 'owner123'))


# ---- database set-up is separate from serving requests ------------------------------------------
def test_an_uninitialised_database_gives_a_generic_503_and_no_details(make_app):
    module = make_app(PROD_ENV, init=False, empty=True)
    r = Browser(module, PROD_URL).get('/login')
    assert r.status_code == 503
    body = html(r).lower()
    assert 'init-db' not in body and 'table' not in body and 'sql' not in body
    assert Browser(module, PROD_URL).get('/healthz').status_code == 200


def test_init_db_command_prepares_an_empty_database(make_app):
    module = make_app(PROD_ENV, init=False, empty=True)
    assert module.app.test_cli_runner().invoke(args=['init-db']).exit_code == 0
    assert Browser(module, PROD_URL).get('/login').status_code == 200
