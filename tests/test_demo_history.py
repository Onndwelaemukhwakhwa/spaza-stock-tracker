"""The optional demo history: believable, balanced and safe to load."""
from collections import defaultdict

from conftest import PROD_ENV, PROD_URL
from helpers import Browser, html, logged_in, stat


def seeded(make_app, **env):
    module = make_app(env or None, seed=False)
    with module.app.app_context():
        assert module.seed_demo('owner123', 'staff123', with_history=True) is True
    return module


def test_final_stock_is_exactly_the_normal_demo_level(make_app):
    module = seeded(make_app)
    with module.app.app_context():
        stock = {i.name: i.stock_quantity for i in module.Item.query.all()}
    assert stock == {'Bread': 20, 'Milk 1L': 15, 'Airtime R10': 50}


def test_the_movement_log_adds_up_for_every_item(make_app):
    module = seeded(make_app)
    with module.app.app_context():
        for item in module.Item.query.all():
            rows = (module.StockMovement.query.filter_by(item_id=item.id)
                    .order_by(module.StockMovement.created_at, module.StockMovement.id).all())
            balance = 0
            for m in rows:
                balance += m.quantity_change
                assert balance >= 0 and m.stock_after == balance, (item.name, m.kind)
            assert balance == item.stock_quantity


def test_sales_are_internally_consistent(make_app):
    module = seeded(make_app)
    with module.app.app_context():
        sales = module.Sale.query.all()
        assert 30 <= len(sales) <= 90
        for sale in sales:
            assert sale.total_cents == sum(line.quantity * line.price_cents_at_sale for line in sale.lines) > 0
            assert all(line.cost_cents_at_sale for line in sale.lines)
        refunded = [s for s in sales if s.status == 'refunded']
        assert len(refunded) == 1 and refunded[0].refund_reason and refunded[0].refunded_by == 1
        per_sale = defaultdict(int)
        for m in module.StockMovement.query.filter(module.StockMovement.sale_id.isnot(None)).all():
            per_sale[(m.sale_id, m.kind)] += m.quantity_change
        refunded_id = refunded[0].id
        assert per_sale[(refunded_id, 'sale')] == -per_sale[(refunded_id, 'refund')] != 0


def test_sales_span_the_last_two_weeks_and_never_the_future(make_app):
    module = seeded(make_app)
    with module.app.app_context():
        times = [s.created_at for s in module.Sale.query.all()]
        assert max(times) < module.naive_utc_now()
        assert (module.naive_utc_now() - min(times)).days >= 12


def test_reports_and_history_show_the_demo_data(make_app):
    module = seeded(make_app)
    owner = logged_in(module)
    page = html(owner.get('/reports?range=30d'))
    assert stat(page, 'Income') != 'R0.00' and stat(page, 'Gross profit') != 'R0.00'
    assert 'Every unit sold had a cost price' in page and 'delivery record(s)' in page
    assert 'Page 1' in html(owner.get('/sales?range=30d')) or '#' in html(owner.get('/sales?range=30d'))


def test_seeding_twice_changes_nothing(make_app):
    module = seeded(make_app)
    with module.app.app_context():
        before = module.Sale.query.count()
        assert module.seed_demo('owner123', 'staff123', with_history=True) is False
        assert module.Sale.query.count() == before


def test_the_command_line_flag_loads_history_in_production(make_app, monkeypatch):
    module = make_app(PROD_ENV, seed=False)
    monkeypatch.setenv('DEMO_OWNER_PASSWORD', 'owner-unique-pass-1')
    monkeypatch.setenv('DEMO_STAFF_PASSWORD', 'staff-unique-pass-1')
    plain = module.app.test_cli_runner().invoke(args=['seed-demo', '--with-history'])
    assert plain.exit_code == 0, plain.output
    with module.app.app_context():
        assert module.Sale.query.count() > 20
    assert 'Welcome' in html(Browser(module, PROD_URL).login('owner1', 'owner-unique-pass-1'))


def test_without_the_flag_there_are_no_made_up_sales(dev):
    with dev.app.app_context():
        assert dev.Sale.query.count() == 0
        assert dev.StockMovement.query.count() == 3          # just the opening stock
