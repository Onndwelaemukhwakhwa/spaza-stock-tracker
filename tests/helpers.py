"""Small helpers shared by the tests: a pretend browser that handles CSRF tokens."""
import re
from datetime import UTC


class Browser:
    """A pretend browser with its own cookies. Fetches CSRF tokens the way a real page would."""

    def __init__(self, module, base_url='http://localhost', headers=None):
        self.m = module
        self.client = module.app.test_client()
        self.base_url = base_url
        self.headers = dict(headers or {})

    def get(self, path, **kw):
        return self.client.get(path, base_url=self.base_url, headers=self.headers, **kw)

    def token(self, page):
        html = self.get(page).get_data(as_text=True)
        found = re.search(r'name="csrf_token" value="([^"]+)"', html)
        return found.group(1) if found else None

    def post(self, path, data=None, page=None, token=True, follow=False, headers=None):
        data = dict(data or {})
        if token:
            data['csrf_token'] = self.token(page or path)
        hdr = {**self.headers, **(headers or {})}
        if self.base_url.startswith('https://'):  # browsers send a Referer on https; Flask-WTF checks it
            hdr.setdefault('Referer', self.base_url + (page or path))
        return self.client.post(path, data=data, base_url=self.base_url,
                                headers=hdr, follow_redirects=follow)

    def login(self, username, password, follow=True, **kw):
        return self.post('/login', {'username': username, 'password': password},
                         page='/login', follow=follow, **kw)

    def logout(self):
        return self.post('/logout', page='/dashboard', follow=True)

    def text(self, path):
        return self.get(path).get_data(as_text=True)


def html(response):
    return response.get_data(as_text=True)


def logged_in(module, username='owner1', password='owner123', **kw):
    b = Browser(module, **kw)
    r = b.login(username, password)
    assert r.status_code == 200 and username in html(r), "test setup: login failed"
    return b


def register_shop(module, shop='Shop B', username='ownerb', password='password99', **kw):
    b = Browser(module, **kw)
    r = b.post('/register', {'shop_name': shop, 'location': 'Somewhere', 'username': username,
                             'password': password, 'confirm': password}, follow=True)
    assert 'Welcome' in html(r), "test setup: registration failed: " + html(r)[:300]
    return b


def add_item(browser, name='Bread', price='18.00', stock='10', threshold='3'):
    r = browser.post('/items', {'name': name, 'price': price, 'stock': stock,
                                'threshold': threshold}, page='/items', follow=True)
    assert 'Item added' in html(r), "test setup: add item failed: " + html(r)[:300]


def item_id(module, name, shop_id=None):
    with module.app.app_context():
        q = module.Item.query.filter_by(name=name)
        if shop_id:
            q = q.filter_by(spaza_id=shop_id)
        return q.first().id


def stock_of(module, name, shop_id=None):
    with module.app.app_context():
        q = module.Item.query.filter_by(name=name)
        if shop_id:
            q = q.filter_by(spaza_id=shop_id)
        return q.first().stock_quantity


def audit_actions(module, action=None, shop_id=None):
    with module.app.app_context():
        q = module.AuditLog.query
        if action:
            q = q.filter_by(action=action)
        if shop_id:
            q = q.filter_by(spaza_id=shop_id)
        return q.count()


# ---- helpers for the history / report / export tests ---------------------------------------
def insert_sale(module, lines, when=None, method='cash', status='completed', shop_id=1, user_id=2,
                refund_reason='Customer returned the goods'):
    """Put a sale straight into the database at a chosen time (stock is NOT touched)."""
    with module.app.app_context():
        sale = module.Sale(spaza_id=shop_id, recorded_by=user_id, payment_method=method, total_cents=1,
                           created_at=when or module.naive_utc_now(), status=status)
        total = 0
        for name, qty in lines:
            item = module.Item.query.filter_by(spaza_id=shop_id, name=name).first()
            sale.lines.append(module.SaleItem(item_id=item.id, quantity=qty, price_cents_at_sale=item.price_cents,
                                              cost_cents_at_sale=item.cost_cents))
            total += qty * item.price_cents
        sale.total_cents = total
        if status == 'refunded':
            sale.refunded_by, sale.refunded_at, sale.refund_reason = user_id, sale.created_at, refund_reason
        module.db.session.add(sale)
        module.db.session.commit()
        return sale.id


def stat(page, label):
    """The value shown in a '<span>Label</span><strong>Value</strong>' tile."""
    found = re.search(rf'<span>{re.escape(label)}</span><strong>([^<]+)</strong>', page)
    assert found, f"no tile called {label!r}"
    return found.group(1)


def movements(module, item_name, shop_id=1):
    with module.app.app_context():
        item = module.Item.query.filter_by(spaza_id=shop_id, name=item_name).first()
        rows = (module.StockMovement.query.filter_by(item_id=item.id)
                .order_by(module.StockMovement.id).all())
        return [(m.kind, m.quantity_change, m.stock_after, m.cost_cents, m.note, m.sale_id) for m in rows]


def sa_date(module, days_ago=0):
    from datetime import datetime, timedelta
    return (datetime.now(module.SA_TZ) - timedelta(days=days_ago)).date()


def utc_at(module, day, hour, minute=0):
    """A naive-UTC datetime for a given South African wall-clock time on `day`."""
    from datetime import datetime, time
    return (datetime.combine(day, time(hour, minute), tzinfo=module.SA_TZ)
            .astimezone(UTC).replace(tzinfo=None))
