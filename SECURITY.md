# Security measures

| Area | What is done | Where |
|---|---|---|
| Output encoding | Jinja2 auto-escapes every value; no `\|safe` anywhere; tested with `<script>` and attribute-breaking payloads, including on the activity log. | `templates/`, `tests/test_input_validation.py` |
| Security headers / CSP | CSP (`default-src 'self'`, no inline script or style), nosniff, no framing, referrer and permissions policies, `no-store` on shop data. | `set_security_headers()` |
| HTTPS | Production redirects HTTP to the **configured** domain (never the incoming `Host` header), sends HSTS, uses Secure cookies. | `force_https()`, `ALLOWED_HOSTS` |
| Cookies and sessions | HttpOnly, SameSite=Lax, Secure in production, 8-hour expiry, new session at login, instant invalidation when an account is removed or its password changes. | `current_user()`, `session_version` |
| Input validation | Cleaned text, strict usernames, whole numbers with ranges, money with at most 2 decimals parsed by `Decimal`, CSRF token on every POST, 1 MB body limit, ORM queries only. | helpers at the top of `app.py` |
| Passwords and keys | Salted scrypt hashes; `SECRET_KEY` from the environment; production refuses to start with a missing, short or well-known key. | `User.set_password`, configuration block |
| Permission control | One permission table; every query filtered by shop; denials are logged. | `PERMISSIONS`, `permission_required()` |
| Stock integrity | Stock is changed by single atomic database statements (cannot oversell or lose a restock, even with many workers); a sale is all-or-nothing; the database itself refuses negative stock and bad prices. | `deduct_stock()`, `add_stock()`, `CheckConstraint`s |
| Rate limiting | Stored in the database, so it is shared by every worker, survives restarts, expires old rows and cannot fill memory. Keys are hashed. | `too_many()`, `RateLimitHit` |
| Refunds and stock history | A refund claims the sale with one conditional database update, so only one request can win; stock and the movement log change in the same transaction; every movement records who, why and the balance after. | `refund_sale()`, `apply_stock_change()` |
| Exports | Owner-only, per shop, date range capped at 92 days and 50 000 rows, every download is logged, spreadsheet-formula injection is neutralised. | `csv_safe()`, `csv_download()` |
| Logging | Console + rotating file + `audit_log` table (180 days), per-shop Activity page, log-injection protection, failures of the audit writer are logged with a traceback. | `audit()` |

## Response to the external review

| # | Finding | Status |
|---|---|---|
| 1 | Default accounts | **Fixed.** Production never seeds. `flask --app app seed-demo` is explicit and needs unique 12+ character passwords from the environment (the assignment still needs working test logins). Development seeding uses the documented demo passwords on a developer's own machine only. |
| 2 | Exposed `SECRET_KEY` | **Process fix.** `.env` was never committed to Git (checked), it was only inside a zip. Rotate the key for the live site; production now rejects short or well-known keys. `.env.example` added. |
| 3 | Production fails open | **Fixed.** Invalid `APP_ENV` stops the app; hosting-platform variables without `APP_ENV=production` stop the app; `SECRET_KEY` and `ALLOWED_HOSTS` are required in production. |
| 4 | Host header redirect | **Fixed.** Redirects go to the configured domain; other hosts get 400 (the health check path is exempt); `X-Forwarded-Host` is not trusted. |
| 5 | Concurrent sales | **Fixed and proven** with real simultaneous requests on PostgreSQL (40 sales for 10 units sold exactly 10). |
| 6, 7 | In-memory rate limiter | **Fixed without Redis.** Database-backed, shared across workers, time-expiring, hashed keys. Redis would be faster but needs another service. |
| 8 | Sensitive files in the zip | **Process.** Do not share zips; submit via GitHub. `.gitignore` extended. |
| 9 | Proxy trust | **Fixed.** Exactly `PROXY_HOPS` proxies are trusted for address and scheme; host header not trusted; addresses are validated before use. |
| 10 | Case-insensitive usernames | **Fixed.** Unique index on `lower(username)` created on new and existing databases. |
| 11 | Money precision | **Fixed.** More than 2 decimals is rejected. |
| 12 | Registration abuse | **Reduced.** Honeypot, optional invite code, persistent per-address limit, daily cap. Not built: CAPTCHA (needs third-party scripts, which the strict CSP forbids) and email verification (needs a mail service). |
| 13 | Audit failures | **Improved.** Failures are logged with a traceback and counted. Alerting is an operations step: set a log alert on `audit_write_failed` at the host. |
| 14 | Restock race | **Fixed**, same atomic approach as sales. |
| 15 | Missing DB constraints | **Fixed for new databases** (CheckConstraints on prices, stock, quantities, roles, payment method). SQLite cannot add constraints to an existing table, so an old local file needs to be recreated; a new PostgreSQL database gets them automatically. |
| 16 | Migrations / startup schema changes | **Partly.** Schema work moved out of request handling and worker start-up into `flask --app app init-db`. Alembic was deliberately not added this close to the deadline. |

## Known limits
- No two-factor login and no email password reset; owners cannot recover a forgotten password without help.
- Alerts appear on the dashboard only; nothing is emailed or texted.
- Refunds are whole-sale only; there are no partial refunds.
- Public registration remains open by default (set `REGISTRATION_CODE` to close it).
- The public demo logins exist by design for the assessors; change or remove them afterwards.
