"""Everything a person can type is checked on the server."""
import pytest

from helpers import Browser, add_item, html, logged_in


# ---- the small helper functions ---------------------------------------------------------
@pytest.mark.parametrize('raw,cents', [
    ('12.50', 1250), ('12.5', 1250), ('12', 1200), ('0.01', 1), ('100000', 10000000),
    ('12.500', 1250), (' 7.25 ', 725), ('1e2', 10000),
])
def test_money_accepts_sensible_amounts(dev, raw, cents):
    assert dev.parse_money_cents(raw) == cents


@pytest.mark.parametrize('raw', [
    '12.999', '0.001', '0', '-5', '100000.01', '1e30', 'inf', '-inf', 'nan', 'abc', '', None,
    '1,50', '12.50.1', '٣٫٥', '$5',
])
def test_money_rejects_bad_amounts(dev, raw):
    assert dev.parse_money_cents(raw) is None


@pytest.mark.parametrize('raw,expected', [('5', 5), (' 5 ', 5), ('0', 0), ('1000000', 1000000)])
def test_whole_numbers_accepted(dev, raw, expected):
    assert dev.parse_int(raw, 0, 1000000) == expected


@pytest.mark.parametrize('raw', ['-1', '1.5', '1e3', 'abc', '', None, '1000001', '٣', '9' * 30, '5 5'])
def test_whole_numbers_rejected(dev, raw):
    assert dev.parse_int(raw, 0, 1000000) is None


def test_clean_text_trims_collapses_and_strips_control_characters(dev):
    assert dev.clean_text('  Mama\t  Sauce \n ') == 'Mama Sauce'
    assert dev.clean_text('a\x00b\x07c') == 'abc'
    assert dev.clean_text(None) == ''


def test_log_text_cannot_forge_lines_or_break_out_of_quotes(dev):
    text = dev.safe_log_text('bob"\nevent=login_success user="owner1"')
    assert '\n' not in text and '"' not in text


@pytest.mark.parametrize('name,ok', [
    ('abc', True), ('a.b-c_d', True), ('Owner99', True), ('x' * 30, True),
    ('ab', False), ('x' * 31, False), ('has space', False), ('bad!', False),
    ('semi;colon', False), ("quote'", False), ('<script>', False), ('', False), ('ünïcode', False),
])
def test_username_rules(dev, name, ok):
    assert bool(dev.USERNAME_RE.match(name)) is ok


# ---- through the real forms ---------------------------------------------------------------
@pytest.mark.parametrize('fields,message', [
    ({'price': '12.999'}, 'at most 2 decimals'),
    ({'price': 'inf'}, 'Enter a price'),
    ({'price': 'nan'}, 'Enter a price'),
    ({'price': '-5'}, 'Enter a price'),
    ({'price': '1e30'}, 'Enter a price'),
    ({'stock': '-1'}, 'whole numbers'),
    ({'stock': '99999999999'}, 'whole numbers'),
    ({'stock': 'abc'}, 'whole numbers'),
    ({'threshold': '1.5'}, 'whole numbers'),
    ({'name': '   '}, 'name is required'),
    ({'name': 'x' * 101}, 'name is required'),
])
def test_item_form_rejects_bad_input_without_crashing(dev, fields, message):
    owner = logged_in(dev)
    data = {'name': 'Valid item', 'price': '5.00', 'stock': '5', 'threshold': '1'}
    data.update(fields)
    r = owner.post('/items', data, page='/items', follow=True)
    assert r.status_code == 200 and message in html(r)
    assert 'Item added' not in html(r)


def test_item_names_are_cleaned_before_saving(dev):
    owner = logged_in(dev)
    add_item(owner, '  Mama   Sauce  ', '12.50', '4', '1')
    with dev.app.app_context():
        assert dev.Item.query.filter_by(name='Mama Sauce').first().price_cents == 1250


def test_duplicate_item_names_in_one_shop_are_refused(dev):
    owner = logged_in(dev)
    r = owner.post('/items', {'name': 'Bread', 'price': '1', 'stock': '1', 'threshold': '1'},
                   page='/items', follow=True)
    assert 'already exists' in html(r)


@pytest.mark.parametrize('qty', ['-3', '0.5', '1e3', 'abc', '99999999999'])
def test_sale_quantities_are_validated(dev, qty):
    staff = logged_in(dev, 'staff1', 'staff123')
    r = staff.post('/sales/new', {'payment_method': 'cash', 'qty_1': qty}, page='/sales/new', follow=True)
    assert 'Invalid quantity' in html(r) or 'Add at least one item' in html(r)
    assert 'Sale recorded' not in html(r)


def test_unknown_payment_methods_are_refused(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    r = staff.post('/sales/new', {'payment_method': 'bitcoin', 'qty_1': '1'}, page='/sales/new', follow=True)
    assert 'Choose cash or card' in html(r)


def test_script_tags_are_shown_as_text_never_run(dev):
    owner = logged_in(dev)
    payload = '<script>alert(1)</script>'
    add_item(owner, payload, '5.00', '3', '1')
    for page in ('/items', '/sales/new', '/activity'):
        text = html(owner.get(page))
        assert payload not in text and '&lt;script&gt;' in text


def test_attribute_breaking_payloads_are_escaped(dev):
    owner = logged_in(dev)
    add_item(owner, '"><img src=x onerror=alert(1)>', '5.00', '3', '1')
    assert '<img src=x' not in html(owner.get('/items'))


def test_oversized_requests_are_refused(dev):
    owner = logged_in(dev)
    r = owner.post('/items', {'name': 'x' * (2 * 1024 * 1024)}, page='/items')
    assert r.status_code == 413


def test_error_pages_do_not_reveal_internals(dev):
    text = html(Browser(dev).get('/no/such/page'))
    assert 'Traceback' not in text and 'werkzeug' not in text.lower() and 'sqlalchemy' not in text.lower()
