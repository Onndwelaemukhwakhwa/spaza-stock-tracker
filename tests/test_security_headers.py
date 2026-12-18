"""Security headers, CSP and cache rules."""
import pytest

from helpers import Browser, logged_in

REQUIRED = {
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'strict-origin-when-cross-origin',
    'Cross-Origin-Opener-Policy': 'same-origin',
    'Cross-Origin-Resource-Policy': 'same-origin',
}


@pytest.mark.parametrize('path', ['/login', '/register', '/nope-404', '/healthz'])
def test_public_pages_send_all_headers(dev, path):
    r = Browser(dev).get(path)
    for name, value in REQUIRED.items():
        assert r.headers.get(name) == value, name
    assert 'Content-Security-Policy' in r.headers
    assert 'camera=()' in r.headers['Permissions-Policy']


def test_csp_is_strict(dev):
    csp = Browser(dev).get('/login').headers['Content-Security-Policy']
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "form-action 'self'" in csp
    assert 'unsafe-inline' not in csp and 'unsafe-eval' not in csp


def test_pages_with_shop_data_are_never_cached(dev):
    owner = logged_in(dev)
    for page in ['/dashboard', '/items', '/staff', '/activity', '/sales', '/reports']:
        assert owner.get(page).headers['Cache-Control'] == 'no-store'


def test_static_files_may_be_cached(dev):
    r = Browser(dev).get('/static/style.css')
    assert r.status_code == 200
    assert r.headers.get('Cache-Control') != 'no-store'


def test_templates_use_no_inline_scripts_or_styles(dev):
    import pathlib
    import re
    for path in pathlib.Path(dev.app.root_path, 'templates').glob('*.html'):
        text = path.read_text(encoding='utf-8')
        assert not re.search(r'<script|\sstyle=|javascript:|\son[a-z]+\s*=', text), path.name
        assert '|safe' not in text and 'autoescape' not in text, path.name


def test_all_background_images_exist(dev):
    import re
    css = Browser(dev).get('/static/style.css').get_data(as_text=True)
    urls = set(re.findall(r'url\(([^)]+)\)', css))
    assert len(urls) >= 9
    for url in urls:
        assert '\\' not in url
        assert Browser(dev).get('/static/' + url).status_code == 200, url
