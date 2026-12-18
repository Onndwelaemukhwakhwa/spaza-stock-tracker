# Deploying (Render + PostgreSQL)

The app now refuses to start with unsafe settings, so set these **before** the first deploy.

## 1. Environment variables (Render dashboard, Environment tab)

| Name | Value |
|---|---|
| `APP_ENV` | `production` (exactly this, lowercase) |
| `SECRET_KEY` | a NEW random value: `python -c "import secrets; print(secrets.token_hex(32))"`. Never reuse a key you have pasted anywhere. |
| `DATABASE_URL` | the *Internal Database URL* of your Render PostgreSQL database |
| `DEMO_OWNER_PASSWORD` | a unique password, 12+ characters, for the `owner1` test login |
| `DEMO_STAFF_PASSWORD` | a unique password, 12+ characters, for the `staff1` test login |
| `ALLOWED_HOSTS` | your site's domain, e.g. `spaza.onrender.com` (Render's own hostname is added automatically; add a custom domain here if you use one) |

Optional: `REGISTRATION_CODE` (invite code for new shops), `MAX_NEW_SHOPS_PER_DAY` (default 50), `PROXY_HOPS` (default 1).

## 2. Commands

* **Build command:** `pip install -r requirements.txt`
* **Start command:**
  `flask --app app init-db && flask --app app seed-demo --with-history && gunicorn --workers 2 --bind 0.0.0.0:$PORT app:app`
* **Health check path:** `/healthz`

`init-db` creates/upgrades the tables once, *before* the workers start, so workers never race each other.
`seed-demo` creates `owner1` / `staff1` only if they do not exist, using the passwords above. It never uses a built-in password in production. `--with-history` also loads 14 days of made-up sales, one refund and one stock delivery so that the sales history and reports have something to show. Remove the flag if you want an empty demo shop.

## 3. After the first deploy: check it is really in production mode

1. `http://your-site` redirects to `https://your-site`.
2. Browser developer tools, Application tab, Cookies: the `session` cookie shows **Secure** and **HttpOnly**.
3. The response headers include `Strict-Transport-Security` and `Content-Security-Policy`.
4. Log in as `owner1` with your `DEMO_OWNER_PASSWORD`; the password `owner123` must be refused.
5. Open Activity: your own login should appear with a real client IP (if it shows an internal address, adjust `PROXY_HOPS`).

If the app does not start, read the first error line in the Render logs: it names the missing or unsafe setting.

## 4. Running the tests

```
pip install -r requirements-dev.txt
pytest                                   # uses a temporary SQLite database
pytest --cov=app --cov-report=term-missing   # with a coverage report (about 95%)
TEST_DATABASE_URL=postgresql://... pytest   # same tests on PostgreSQL (use an empty throw-away database!)
ruff check app.py tests                  # code-quality check
```

## 5. Upgrading an existing database
Run `flask --app app init-db` again after copying new code. It adds any new columns, tables and indexes and never deletes data. (SQLite cannot add the new CHECK constraints to an old table, so a very old local file keeps working but a fresh PostgreSQL database gets every constraint.)
