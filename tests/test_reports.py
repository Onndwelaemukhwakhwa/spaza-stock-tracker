"""Reports: income, refunds, profit, purchases and day boundaries in South African time."""

import pytest

from helpers import (add_item, html, insert_sale, item_id, logged_in, register_shop,
                     sa_date, stat, utc_at)


def report(owner, **params):
    return html(owner.get('/reports', query_string=params))


def test_income_cash_card_average_and_profit_add_up(dev):
    owner = logged_in(dev)
    day = sa_date(dev, 1)
    insert_sale(dev, [('Bread', 2)], when=utc_at(dev, day, 9), method='cash')                  # R36.00, cost R28.00
    insert_sale(dev, [('Milk 1L', 1), ('Airtime R10', 3)], when=utc_at(dev, day, 15), method='card')   # R52.00, cost R45.00
    page = report(owner, range='7d')
    assert stat(page, 'Income') == 'R88.00' and stat(page, 'Sales') == '2' and stat(page, 'Average sale') == 'R44.00'
    assert stat(page, 'Cash') == 'R36.00' and stat(page, 'Card') == 'R52.00'
    assert stat(page, 'Cost of goods sold') == 'R73.00'
    assert stat(page, 'Gross profit') == 'R15.00'
    assert stat(page, 'Margin') == '17.0%'
    assert 'Every unit sold had a cost price' in page


def test_refunded_sales_are_reported_separately_and_not_as_income(dev):
    owner = logged_in(dev)
    insert_sale(dev, [('Bread', 1)])
    insert_sale(dev, [('Milk 1L', 2)], status='refunded')
    page = report(owner, range='today')
    assert stat(page, 'Income') == 'R18.00' and stat(page, 'Refunded') == 'R44.00'
    assert '1 refunded sale(s)' in page and stat(page, 'Gross profit') == 'R4.00'


def test_items_without_a_cost_are_left_out_of_profit_and_the_page_says_so(dev):
    owner = logged_in(dev)
    add_item(owner, 'No cost', '10.00', '50', '1')
    insert_sale(dev, [('Bread', 2)])                       # costed, units 2
    insert_sale(dev, [('No cost', 2)])                     # not costed, units 2
    page = report(owner, range='today')
    assert stat(page, 'Income') == 'R56.00'
    assert stat(page, 'Gross profit') == 'R8.00'           # only Bread counts: 36 - 28
    assert '50% of the units sold' in page


def test_no_cost_prices_at_all_gives_a_helpful_message(dev):
    owner = logged_in(dev)
    with dev.app.app_context():
        for item in dev.Item.query.all():
            item.cost_cents = None
        dev.db.session.commit()
    insert_sale(dev, [('Bread', 1)])
    page = report(owner, range='today')
    assert 'No profit figures yet' in page and 'Gross profit' not in page


def test_money_spent_on_stock_is_totalled(dev):
    owner = logged_in(dev)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/restock', {'quantity': '10', 'total_cost': '140.00'}, page='/items')
    owner.post(f'/items/{iid}/restock', {'quantity': '5', 'total_cost': '72.50', 'supplier': 'Makro'}, page='/items')
    owner.post(f'/items/{iid}/restock', {'quantity': '5'}, page='/items')           # no cost given
    page = report(owner, range='today')
    assert 'Spent on stock deliveries in this period: <strong>R212.50</strong> (2 delivery record(s)' in page


def test_best_sellers_are_ranked_by_units(dev):
    owner = logged_in(dev)
    insert_sale(dev, [('Milk 1L', 5)])
    insert_sale(dev, [('Bread', 2), ('Airtime R10', 9)])
    rows = report(owner, range='today').split('Best sellers')[1].split('Day by day')[0]
    assert rows.index('Airtime R10') < rows.index('Milk 1L') < rows.index('Bread')


def test_a_late_night_sale_belongs_to_the_south_african_day_it_happened_on(dev):
    """22:30 UTC is 00:30 the NEXT morning in South Africa (UTC+2)."""
    owner = logged_in(dev)
    insert_sale(dev, [('Bread', 1)], when=__import__('datetime').datetime(2026, 3, 9, 22, 30))    # SA: 10 March 00:30
    insert_sale(dev, [('Milk 1L', 1)], when=__import__('datetime').datetime(2026, 3, 10, 22, 30))  # SA: 11 March 00:30
    day10 = report(owner, **{'from': '2026-03-10', 'to': '2026-03-10'})
    assert stat(day10, 'Income') == 'R18.00'
    day11 = report(owner, **{'from': '2026-03-11', 'to': '2026-03-11'})
    assert stat(day11, 'Income') == 'R22.00'
    daily = report(owner, **{'from': '2026-03-09', 'to': '2026-03-11'}).split('Day by day')[1]
    assert daily.index('2026-03-10') < daily.index('R18.00') < daily.index('2026-03-11') < daily.index('R22.00')


def test_each_day_in_the_range_gets_a_row_even_without_sales(dev):
    owner = logged_in(dev)
    page = report(owner, **{'from': '2026-03-01', 'to': '2026-03-07'})
    assert page.count('<progress') == 7 and 'R0.00' in page


def test_ranges_never_exceed_92_days(dev):
    owner = logged_in(dev)
    page = report(owner, **{'from': '2020-01-01', 'to': str(sa_date(dev, 0))})
    assert page.count('<progress') == 92


@pytest.mark.parametrize('params,days', [({'range': 'today'}, 1), ({'range': '7d'}, 7), ({'range': '30d'}, 30),
                                         ({'range': 'bogus'}, 7), ({}, 7),
                                         ({'from': 'nonsense', 'to': '2026-01-01'}, 7),
                                         ({'from': '2026-02-10', 'to': '2026-02-01'}, 7)])
def test_presets_and_bad_dates_fall_back_sensibly(dev, params, days):
    assert report(logged_in(dev), **params).count('<progress') == days


def test_this_month_starts_on_the_first(dev):
    page = report(logged_in(dev), range='month')
    first = sa_date(dev, 0).replace(day=1)
    assert f'value="{first.isoformat()}"' in page


def test_an_empty_period_has_friendly_empty_states(dev):
    page = report(logged_in(dev), **{'from': '2020-01-01', 'to': '2020-01-03'})
    assert 'No sales in this period' in page and stat(page, 'Income') == 'R0.00' and stat(page, 'Sales') == '0'


def test_reports_are_per_shop_and_owner_only(dev):
    insert_sale(dev, [('Bread', 3)])
    other = register_shop(dev, 'Shop B', 'ownerb')
    assert stat(report(other, range='today'), 'Income') == 'R0.00'
    assert logged_in(dev, 'staff1', 'staff123').get('/reports').status_code == 403


def test_sales_in_other_periods_are_not_counted(dev):
    owner = logged_in(dev)
    insert_sale(dev, [('Bread', 1)], when=utc_at(dev, sa_date(dev, 40), 10))
    assert stat(report(owner, range='7d'), 'Income') == 'R0.00'
    assert stat(report(owner, range='30d'), 'Income') == 'R0.00'
