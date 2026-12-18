"""Looking back at past sales, and taking a sale back."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from helpers import (audit_actions, html, insert_sale, item_id, logged_in,
                     movements, register_shop, sa_date, stat, stock_of, utc_at)


def sell(staff, dev, name='Bread', qty=2, method='cash'):
    return staff.post('/sales/new', {'payment_method': method, f'qty_{item_id(dev, name, 1)}': str(qty)},
                      page='/sales/new', follow=True)


def refund(owner, sale_id=1, reason='customer changed their mind', confirm='yes'):
    data = {'reason': reason}
    if confirm:
        data['confirm'] = confirm
    return owner.post(f'/sales/{sale_id}/refund', data, page=f'/sales/{sale_id}', follow=True)


# ---- history ------------------------------------------------------------------------------
def test_history_lists_sales_newest_first_with_totals(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    sell(staff, dev, 'Bread', 2)
    sell(staff, dev, 'Milk 1L', 1, 'card')
    page = html(owner.get('/sales?range=today'))
    assert page.index('#2') < page.index('#1')
    assert '<strong>2</strong> completed sale(s) worth <strong>R58.00</strong>' in page
    assert 'staff1' in page and 'card' in page


def test_history_can_look_at_older_periods(dev):
    owner = logged_in(dev)
    old_day = sa_date(dev, 20)
    insert_sale(dev, [('Bread', 1)], when=utc_at(dev, old_day, 10))
    insert_sale(dev, [('Milk 1L', 1)])
    assert '#1' not in html(owner.get('/sales?range=7d')) and '#2' in html(owner.get('/sales?range=7d'))
    wide = html(owner.get('/sales', query_string={'from': str(sa_date(dev, 30)), 'to': str(sa_date(dev, 0))}))
    assert '#1' in wide and '#2' in wide


def test_history_status_filter_and_refunded_figures(dev):
    owner = logged_in(dev)
    insert_sale(dev, [('Bread', 1)])
    insert_sale(dev, [('Milk 1L', 1)], status='refunded')
    refunded = html(owner.get('/sales?range=today&status=refunded'))
    assert '#2' in refunded and '#1' not in refunded and 'refunded sale(s) worth <strong>R22.00' in refunded
    completed = html(owner.get('/sales?range=today&status=completed'))
    assert '#1' in completed and '#2' not in completed


def test_history_is_paged(dev):
    owner = logged_in(dev)
    for _ in range(30):
        insert_sale(dev, [('Bread', 1)])
    assert 'Page 1 of 2' in html(owner.get('/sales?range=today'))
    assert '#5' in html(owner.get('/sales?range=today&page=2'))
    assert owner.get('/sales?range=today&page=999').status_code == 200


@pytest.mark.parametrize('query', ['range=bogus', 'from=2026-13-45&to=x', 'from=2026-05-02&to=2026-05-01',
                                   'status=hacked', "range='; drop table sale; --", 'page=-1'])
def test_history_shrugs_off_bad_parameters(dev, query):
    assert logged_in(dev).get('/sales?' + query).status_code == 200


def test_sale_detail_shows_the_lines_at_the_price_they_were_sold(dev):
    owner = logged_in(dev)
    sale = insert_sale(dev, [('Bread', 2), ('Milk 1L', 1)])
    page = html(owner.get(f'/sales/{sale}'))
    assert 'Bread' in page and 'Milk 1L' in page and 'R58.00' in page and 'staff1' in page


def test_staff_cannot_see_history_and_other_shops_cannot_see_my_sales(dev):
    sale = insert_sale(dev, [('Bread', 1)])
    assert logged_in(dev, 'staff1', 'staff123').get('/sales').status_code == 403
    assert logged_in(dev, 'staff1', 'staff123').get(f'/sales/{sale}').status_code == 403
    other = register_shop(dev, 'Shop B', 'ownerb')
    assert other.get(f'/sales/{sale}').status_code == 404
    assert '#1' not in html(other.get('/sales?range=today'))


# ---- refunds -----------------------------------------------------------------------------------
def test_refund_returns_goods_to_stock_and_records_everything(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    sell(staff, dev, 'Bread', 3)
    assert stock_of(dev, 'Bread', 1) == 17
    r = refund(owner)
    assert 'refunded: the goods are back in stock' in html(r) and 'Refunded' in html(r)
    assert stock_of(dev, 'Bread', 1) == 20
    assert movements(dev, 'Bread')[-1][:3] == ('refund', 3, 20) and movements(dev, 'Bread')[-1][5] == 1
    assert audit_actions(dev, 'sale_refunded') == 1
    with dev.app.app_context():
        sale = dev.db.session.get(dev.Sale, 1)
        assert (sale.status, sale.refunded_by, sale.refund_reason) == ('refunded', 1, 'customer changed their mind')
        assert sale.refunded_at is not None


def test_refunded_sales_stop_counting_as_income(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    sell(staff, dev, 'Bread', 2)
    sell(staff, dev, 'Milk 1L', 1, 'card')
    assert stat(html(owner.get('/dashboard')), 'Total') == 'R58.00'
    refund(owner, 1)
    page = html(owner.get('/dashboard'))
    assert stat(page, 'Total') == 'R22.00' and stat(page, 'Cash') == 'R0.00' and stat(page, 'Sales') == '1'
    assert 'Refunded' in page                                     # still visible in today's list
    assert stat(html(owner.get('/reports?range=today')), 'Income') == 'R22.00'


def test_a_refund_needs_a_tick_and_a_proper_reason(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    sell(staff, dev)
    assert 'Tick the box' in html(refund(owner, confirm=''))
    assert 'reason of 3 to 200' in html(refund(owner, reason='ab'))
    assert 'reason of 3 to 200' in html(refund(owner, reason='x' * 201))
    assert stock_of(dev, 'Bread', 1) == 18 and audit_actions(dev, 'sale_refunded') == 0


def test_a_sale_can_only_be_refunded_once(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    sell(staff, dev, 'Bread', 2)
    refund(owner)
    assert 'already been refunded' in html(refund(owner))
    assert stock_of(dev, 'Bread', 1) == 20                          # restored once, not twice
    assert sum(1 for m in movements(dev, 'Bread') if m[0] == 'refund') == 1


def test_simultaneous_refund_clicks_restore_stock_exactly_once(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    sell(staff, dev, 'Bread', 5)
    owners = [logged_in(dev) for _ in range(8)]
    gate = threading.Barrier(len(owners))

    def click(b):
        token = b.token('/sales/1')
        gate.wait()
        r = b.client.post('/sales/1/refund', data={'reason': 'double click', 'confirm': 'yes', 'csrf_token': token},
                          base_url=b.base_url, follow_redirects=True)
        return 'refunded: the goods are back' in html(r)

    with ThreadPoolExecutor(max_workers=len(owners)) as pool:
        wins = sum(pool.map(click, owners))
    assert wins == 1
    assert stock_of(dev, 'Bread', 1) == 20
    assert sum(1 for m in movements(dev, 'Bread') if m[0] == 'refund') == 1


def test_refunds_work_for_items_archived_since_the_sale(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    sell(staff, dev, 'Bread', 2)
    iid = item_id(dev, 'Bread', 1)
    owner.post(f'/items/{iid}/archive', page=f'/items/{iid}')
    assert 'goods are back in stock' in html(refund(owner))
    assert stock_of(dev, 'Bread', 1) == 20


def test_refund_sorts_out_a_sale_with_several_lines(dev):
    owner, staff = logged_in(dev), logged_in(dev, 'staff1', 'staff123')
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{item_id(dev, "Bread", 1)}': '2',
                              f'qty_{item_id(dev, "Milk 1L", 1)}': '4'}, page='/sales/new')
    refund(owner)
    assert (stock_of(dev, 'Bread', 1), stock_of(dev, 'Milk 1L', 1)) == (20, 15)


def test_staff_and_other_shops_cannot_refund(dev):
    staff = logged_in(dev, 'staff1', 'staff123')
    sell(staff, dev, 'Bread', 2)
    assert staff.post('/sales/1/refund', {'reason': 'sneaky refund', 'confirm': 'yes'},
                      page='/dashboard').status_code == 403
    other = register_shop(dev, 'Shop B', 'ownerb')
    assert other.post('/sales/1/refund', {'reason': 'not my sale', 'confirm': 'yes'},
                      page='/sales').status_code == 404
    assert stock_of(dev, 'Bread', 1) == 18


def test_the_refund_form_is_only_offered_for_completed_sales(dev):
    owner = logged_in(dev)
    done, taken_back = insert_sale(dev, [('Bread', 1)]), insert_sale(dev, [('Bread', 1)], status='refunded')
    assert 'Refund sale' in html(owner.get(f'/sales/{done}'))
    page = html(owner.get(f'/sales/{taken_back}'))
    assert 'Refund sale' not in page and 'Customer returned the goods' in page
