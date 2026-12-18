"""
Test set-up.

Every test gets a brand-new copy of app.py with its own empty database, so tests
cannot affect each other. By default the database is a temporary SQLite file.
To run the whole suite against PostgreSQL instead:

    TEST_DATABASE_URL=postgresql://user:pass@host/dbname pytest
"""
import importlib
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEST_DB = os.getenv('TEST_DATABASE_URL')

# Every setting the app reads. We set all of them explicitly for each test (empty = unset),
# so a developer's real .env file can never change a test result.
MANAGED = ['APP_ENV', 'SECRET_KEY', 'DATABASE_URL', 'ALLOWED_HOSTS', 'PROXY_HOPS',
           'REGISTRATION_CODE', 'MAX_NEW_SHOPS_PER_DAY', 'AUTO_INIT_DB',
           'DEMO_OWNER_PASSWORD', 'DEMO_STAFF_PASSWORD', 'RENDER_EXTERNAL_HOSTNAME',
           'RENDER', 'DYNO', 'RAILWAY_ENVIRONMENT', 'FLY_APP_NAME', 'K_SERVICE',
           'WEBSITE_SITE_NAME', 'VERCEL']

PROD_ENV = {'APP_ENV': 'production', 'SECRET_KEY': 'k' * 64, 'ALLOWED_HOSTS': 'example.test'}
PROD_URL = 'https://example.test'


def wipe_database(url):
    """Drop every table in the TEST database. Point TEST_DATABASE_URL only at a throw-away database."""
    from sqlalchemy import MetaData, create_engine
    if url.startswith('postgresql://'):
        url = 'postgresql+psycopg://' + url[len('postgresql://'):]
    engine = create_engine(url)
    try:
        meta = MetaData()
        meta.reflect(bind=engine)
        meta.drop_all(bind=engine)
    finally:
        engine.dispose()


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    """Returns make(env=None, init=True, seed=True) -> a freshly imported app module."""
    created = []
    counter = {'n': 0}

    def make(env=None, init=True, seed=True, db=None, empty=False):
        """empty=True: guarantee there are no tables before the app is imported.
        init=False without empty=True: reuse whatever is already in the database
        (used to simulate a second server process sharing one database)."""
        if TEST_DB and (init or empty):
            wipe_database(TEST_DB)          # PostgreSQL runs reuse one database: start clean
        for key in MANAGED:
            monkeypatch.setenv(key, '')
        counter['n'] += 1
        default_db = TEST_DB or f"sqlite:///{tmp_path / 'test.db'}"
        settings = {'APP_ENV': 'development',
                    'SECRET_KEY': 'test-secret-key-' + 'x' * 40,
                    'DATABASE_URL': db or default_db,
                    'AUTO_INIT_DB': 'false'}
        settings.update(env or {})
        for key, value in settings.items():
            monkeypatch.setenv(key, str(value))
        sys.modules.pop('app', None)
        module = importlib.import_module('app')
        module.app.config['TESTING'] = True
        created.append(module)
        if init:
            with module.app.app_context():
                module.db.drop_all()          # clean slate (PostgreSQL runs reuse one database)
                module.ensure_schema()
                if seed:
                    module.seed_demo('owner123', 'staff123')
        return module

    yield make

    for module in created:
        try:
            module.db.session.remove()
            module.db.engine.dispose()
        except Exception:
            pass
    sys.modules.pop('app', None)


@pytest.fixture
def dev(make_app):
    """Development-mode app with the demo shop (owner1 / staff1)."""
    return make_app()


@pytest.fixture
def prod(make_app):
    """Production-mode app (HTTPS, strict cookies, allowed host example.test), demo shop seeded."""
    return make_app(PROD_ENV)
