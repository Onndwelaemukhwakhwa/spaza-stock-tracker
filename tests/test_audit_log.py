"""The audit trail: what is recorded, who can read it and what happens when logging breaks."""
from helpers import Browser, add_item, html, item_id, logged_in, register_shop


def actions(module, shop_id=1):
    with module.app.app_context():
        return [a.action for a in module.AuditLog.query.filter_by(spaza_id=shop_id).order_by(module.AuditLog.id)]


def test_important_events_are_recorded(dev):
    owner = logged_in(dev)
    add_item(owner, 'Gadget', '5.00', '5', '1')
    owner.post(f'/items/{item_id(dev, "Gadget", 1)}/restock', {'quantity': '2'}, page='/items')
    owner.post('/staff', {'username': 'till2', 'password': 'password99'}, page='/staff')
    staff = logged_in(dev, 'staff1', 'staff123')
    staff.post('/sales/new', {'payment_method': 'cash', f'qty_{item_id(dev, "Bread", 1)}': '1'},
               page='/sales/new')
    owner.post('/account/password', {'current': 'owner123', 'new': 'newpassword9', 'confirm': 'newpassword9'},
               page='/account/password')
    logged = actions(dev)
    for expected in ('login_success', 'item_added', 'stock_added', 'staff_created',
                     'sale_recorded', 'password_changed'):
        assert expected in logged, expected


def test_failed_logins_lockouts_and_removed_logins_are_recorded(dev):
    b = Browser(dev)
    for _ in range(5):
        b.login('owner1', 'wrong-password')
    logged = actions(dev)
    assert logged.count('login_failed') == 5 and logged.count('login_lockout') == 1


def test_the_log_records_the_address_and_never_a_password(dev):
    Browser(dev).login('owner1', 'SuperSecret-Password-123')
    with dev.app.app_context():
        for row in dev.AuditLog.query.all():
            assert 'SuperSecret' not in (row.detail or '') + (row.username or '')
        assert dev.AuditLog.query.filter_by(action='login_failed').first().ip == '127.0.0.1'


def test_owners_see_the_events_page_staff_do_not(dev):
    assert logged_in(dev).get('/activity').status_code == 200
    assert logged_in(dev, 'staff1', 'staff123').get('/activity').status_code == 403


def test_activity_shows_newest_first_and_warns_about_failures(dev):
    Browser(dev).login('owner1', 'wrong-password')
    owner = logged_in(dev)
    page = html(owner.get('/activity'))
    assert page.index('login success') < page.index('login failed')
    assert '1 failed login' in html(owner.get('/dashboard'))


def test_each_shop_reads_only_its_own_events(dev):
    other = register_shop(dev, 'Shop B', 'ownerb')
    Browser(dev).login('ownerb', 'wrong-password')      # attack on shop B's account
    assert 'ownerb' in html(other.get('/activity'))
    assert 'ownerb' not in html(logged_in(dev).get('/activity'))


def test_log_text_cannot_be_forged_with_newlines_or_quotes(dev):
    Browser(dev).login('bob"\nevent=login_success user="owner1" forged', 'x')
    with dev.app.app_context():
        row = dev.AuditLog.query.filter_by(action='login_failed').order_by(dev.AuditLog.id.desc()).first()
        assert '\n' not in row.username and '"' not in row.username


def test_a_script_in_the_log_is_displayed_as_text(dev):
    owner = logged_in(dev)
    add_item(owner, '<script>alert(1)</script>', '5.00', '5', '1')
    page = html(owner.get('/activity'))
    assert '<script>alert(1)</script>' not in page and '&lt;script&gt;' in page


def test_if_the_audit_table_breaks_the_request_still_works_and_the_failure_is_logged(dev, monkeypatch):
    import logging
    seen = []

    class Catch(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    handler = Catch()
    dev.security_log.addHandler(handler)

    def broken_constructor(self, *a, **k):
        raise RuntimeError('disk full')

    monkeypatch.setattr(dev.AuditLog, '__init__', broken_constructor)   # only writing breaks, reading still works
    try:
        r = Browser(dev).login('owner1', 'owner123')
    finally:
        dev.security_log.removeHandler(handler)
    assert 'Welcome' in html(r)                              # the user is not punished for a logging problem
    assert any('audit_write_failed' in m for m in seen)
    assert dev.audit_failures >= 1


def test_old_audit_rows_are_deleted_by_the_retention_job(dev):
    from datetime import timedelta
    with dev.app.app_context():
        dev.db.session.add(dev.AuditLog(spaza_id=1, action='ancient',
                                        created_at=dev.naive_utc_now() - timedelta(days=400)))
        dev.db.session.add(dev.AuditLog(spaza_id=1, action='recent'))
        dev.db.session.commit()
        dev.prune_audit()
        left = [a.action for a in dev.AuditLog.query.all()]
        assert 'ancient' not in left and 'recent' in left
