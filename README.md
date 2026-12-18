# Spaza Stock Tracker

A simple web app for South African spaza shops to record sales and keep track of stock. Cashiers record sales at the till, and the owner can see stock levels, profit, refunds and reports.

**Live site:** https://spaza-stock-tracker.onrender.com

Built with Flask, SQLAlchemy and PostgreSQL (SQLite for local development). It uses no client-side JavaScript, which keeps the strict Content-Security-Policy intact.

## Features

**Staff (cashiers)**
- Record a sale (cash or card). Stock drops automatically in the same database step as the sale.

**Owner**
- **Items:** add, edit, archive/restore, search, "running low" filter. Archiving keeps all past sales and stock history intact.
- **Stock movements:** every change (opening stock, sale, refund, restock, correction) is logged with who, when, why and the balance afterwards.
- **Sales history:** any date range (up to 92 days), filter by completed or refunded, with a detail page for each sale.
- **Refunds:** whole-sale refunds with a reason. Goods return to stock and the sale stops counting as income.
- **Reports:** income (cash and card), refunds, average sale, gross profit and margin, stock spend, best sellers and a day-by-day table (South African days).
- **CSV downloads:** sales, stock movements and inventory. These open in Excel or Google Sheets and double as a simple backup.
- **Staff management, activity log, password change.**

See [FEATURES.md](FEATURES.md) for the reasoning behind the design decisions, and [SECURITY.md](SECURITY.md) for the security measures.

## Run it on your own computer

You need Python 3.12 or newer.

```bash
git clone https://github.com/Onndwelaemukhwakhwa/spaza-stock-tracker.git
cd spaza-stock-tracker

python -m venv env
# Windows:      env\Scripts\activate
# Mac / Linux:  source env/bin/activate

pip install -r requirements.txt
flask --app app run       # no .env needed: the defaults work locally
```

Open http://127.0.0.1:5000.

Locally the app runs in development mode: it uses a SQLite file, creates the tables on start, and creates two demo logins:

| Login | Password | Role |
|---|---|---|
| `owner1` | `owner123` | Owner |
| `staff1` | `staff123` | Cashier |

These known passwords are only ever created in a local SQLite database, never in production.

> Do not put the live site's `DATABASE_URL` in your local `.env`. Development mode refuses to connect to a remote database.

## Deploy to Render (PostgreSQL)

The app refuses to start with unsafe settings, so set these before the first deploy.

### 1. Create a PostgreSQL database on Render
Copy its **Internal Database URL**.

### 2. Environment variables

| Name | Value |
|---|---|
| `APP_ENV` | `production` |
| `SECRET_KEY` | a random 32+ character value: `python -c "import secrets; print(secrets.token_hex(32))"` |
| `DATABASE_URL` | the Internal Database URL from step 1 |
| `ALLOWED_HOSTS` | your domain, e.g. `spaza-stock-tracker.onrender.com` |
| `DEMO_OWNER_PASSWORD` | unique password, 12+ characters (for `owner1`) |
| `DEMO_STAFF_PASSWORD` | unique password, 12+ characters (for `staff1`) |

Optional: `REGISTRATION_CODE` (invite code for new shops), `MAX_NEW_SHOPS_PER_DAY` (default 50), `PROXY_HOPS` (default 1).

Set these in the Render dashboard only. Never commit them to the repository.

### 3. Commands

- **Build command:** `pip install -r requirements.txt`
- **Start command:**
  ```
  flask --app app init-db && flask --app app seed-demo --with-history && gunicorn --bind 0.0.0.0:$PORT app:app
  ```
- **Health check path:** `/healthz`

`init-db` creates or upgrades the tables before the server starts. `seed-demo` creates the demo logins if they do not exist yet (remove `--with-history` for an empty demo shop, or remove the whole `seed-demo` step to skip demo accounts).

### Troubleshooting

**The site shows "Service temporarily unavailable" (503) and the logs say `database_not_initialised`.**
The tables have not been created. Your Start command is missing `flask --app app init-db`. Fix the Start command and redeploy.

**The app will not start.**
Read the first error line in the Render logs. It names the missing or unsafe setting.

See [DEPLOYMENT.md](DEPLOYMENT.md) for the post-deploy security checks.

## Where your data is stored

All data is stored in the database named by `DATABASE_URL`. On the live site that is your Render PostgreSQL database, which survives redeploys.

If `DATABASE_URL` is not set, the app falls back to a local SQLite file on the server's disk. On Render that disk is wiped on every redeploy, so always confirm `DATABASE_URL` is set in production.

To upgrade an existing database after pulling new code, run `flask --app app init-db` again. It only adds missing columns, tables and indexes and never deletes data.

## Command-line tools

| Command | What it does |
|---|---|
| `flask --app app init-db` | Create or upgrade the tables |
| `flask --app app seed-demo [--with-history]` | Create the demo logins (and optional 14 days of sample sales) |
| `flask --app app prune-audit` | Delete audit and rate-limit rows past their retention period |

## Run the tests

```bash
pip install -r requirements-dev.txt
pytest                                        # uses a temporary SQLite database
pytest --cov=app --cov-report=term-missing    # with a coverage report
ruff check app.py tests                       # code-quality check
```

To run the tests against PostgreSQL, set `TEST_DATABASE_URL=postgresql://...` to an **empty, throw-away** database.

## Project layout

```
app.py            Flask app: configuration, models, routes, CLI commands
templates/        Jinja2 HTML templates
static/           CSS and images
tests/            Test suite (security, stock, refunds, reports, exports, ...)
DEPLOYMENT.md     Render deployment guide
FEATURES.md       Feature list and design decisions
SECURITY.md       Security notes
```

## Tech stack

Python, Flask, Flask-SQLAlchemy, Flask-WTF (CSRF protection), PostgreSQL (psycopg 3), gunicorn.
