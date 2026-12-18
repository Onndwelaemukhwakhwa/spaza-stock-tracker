"""One complete working day in a shop, start to finish."""
from helpers import Browser, add_item, html, item_id, register_shop, stock_of


def test_a_full_day_in_a_new_shop(dev):
    # 1. a new owner registers and stocks the shop
    owner = register_shop(dev, 'Mama Thandi Spaza', 'thandi', 'password99')
    add_item(owner, 'Bread', '18.00', '10', '3')
    add_item(owner, 'Milk 1L', '22.50', '5', '5')
    add_item(owner, 'Airtime R10', '10.00', '100', '10')
    assert 'Milk 1L <strong class="low">(LOW)' in html(owner.get('/items'))

    # 2. the owner hires a cashier
    assert 'created' in html(owner.post('/staff', {'username': 'cashier1', 'password': 'password99'},
                                        page='/staff', follow=True))
    cashier = Browser(dev)
    assert 'Welcome, cashier1' in html(cashier.login('cashier1', 'password99'))

    # 3. the cashier sells; the till refuses mistakes
    bread, milk, airtime = (item_id(dev, n, None) for n in ('Bread', 'Milk 1L', 'Airtime R10'))
    # (item ids belong to Mama Thandi's shop because the demo shop's Bread has a lower id)
    with dev.app.app_context():
        shop = dev.User.query.filter_by(username='thandi').first().spaza_id
    bread, milk, airtime = (item_id(dev, n, shop) for n in ('Bread', 'Milk 1L', 'Airtime R10'))
    assert 'Sale recorded: R58.50 (cash)' in html(cashier.post(
        '/sales/new', {'payment_method': 'cash', f'qty_{bread}': '2', f'qty_{milk}': '1'},
        page='/sales/new', follow=True))
    assert 'Sale recorded: R30.00 (card)' in html(cashier.post(
        '/sales/new', {'payment_method': 'card', f'qty_{airtime}': '3'}, page='/sales/new', follow=True))
    assert 'Not enough Milk 1L' in html(cashier.post(
        '/sales/new', {'payment_method': 'cash', f'qty_{milk}': '99'}, page='/sales/new', follow=True))
    assert (stock_of(dev, 'Bread', shop), stock_of(dev, 'Milk 1L', shop), stock_of(dev, 'Airtime R10', shop)) == (8, 4, 97)

    # 4. the owner closes the day
    page = html(owner.get('/dashboard'))
    assert 'R88.50' in page and 'R58.50' in page and 'R30.00' in page
    assert '<span>Sales</span><strong>2<' in page
    assert 'cashier1' in page.split("Today's sales")[1]
    assert 'Milk 1L' in page.split('Running low')[1].split("Today's sales")[0]

    # 5. the cashier leaves: access ends at once, history stays
    with dev.app.app_context():
        member = dev.User.query.filter_by(username='cashier1').first().id
    owner.post(f'/staff/{member}/remove', page='/staff')
    assert cashier.get('/sales/new').status_code == 302
    assert 'Wrong username' in html(Browser(dev).login('cashier1', 'password99'))
    assert 'cashier1' in html(owner.get('/dashboard'))

    # 6. the activity log tells the story
    log = html(owner.get('/activity'))
    for event in ('shop registered', 'item added', 'staff created', 'sale recorded', 'staff removed'):
        assert event in log
    assert 'Welcome' in html(owner.get('/dashboard'))
    assert 'Log in' in html(owner.logout())
