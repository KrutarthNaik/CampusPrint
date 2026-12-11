# CampusPrint
A local-first campus print ordering and shop operations web application built with Flask and SQLite.

## Implemented Feature Status
- **Authentication & RBAC:** Three independent roles (`STUDENT`, `SHOPKEEPER`, `ADMIN`) with student-only public registration (`/register`), admin-only shopkeeper creation/approval (`/admin`, `/register/shopkeeper` pending approval), environment-configured admin bootstrap (`bootstrap-admin`), role-aware login redirects (`/login`, `/login/student`, `/login/shopkeeper`, `/login/admin`), active/suspended account enforcement with immediate session invalidation, Werkzeug password hashing, hardened cookies (`HttpOnly`, `SameSite=Lax`, configurable `Secure`), and SQLite-backed login/upload/pickup rate limiting.
- **PDF Upload & Print Customization:** Drag-and-drop multi-PDF upload (up to 10 PDFs, 20 MB total, 500 pages/PDF), browser-native preview, PDF header and active-script/encryption validation, B&W/color, single/double-sided, A4/A3 sizes, copies, custom page ranges, spiral binding, instructions, dynamic quote breakdown, server-authoritative pricing, and historical order price preservation.
- **Payments & Refunds:** Cash at Pickup (acceptance/rejection, open cash limits, cash settlement & change calculation, unpaid collection guard), manual UPI deep links and reference verification, automated Razorpay UPI checkout (`POST /v1/orders`, HMAC signature + `GET /v1/payments/{id}`, `POST /webhooks/razorpay`, `POST /v1/payments/{id}/refund`), duplicate-payment protection, payment audit logs, and digital receipts. *(Note: Automated Razorpay checkout/webhooks remain disabled with `503` until `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, and `RAZORPAY_WEBHOOK_SECRET` are set in the environment.)*
- **Intelligent Queue & Live Tracking:** Automatic queuing after verified UPI or accepted Cash, FIFO + priority adjustment with audit log, per-order delay, printer speeds/downtime/availability controls, live `/queue/status` and `/notifications/status` polling (pausing when hidden), notification center with browser notifications, and eco-friendly double-sided paper/cost-saving recommendations.
- **Secure QR Pickup:** Cryptographic 15-minute single-use pickup tokens, SVG QR generation, shopkeeper camera QR scanner (`BarcodeDetector` where browser/hardware-supported) with manual code fallback, atomic collection, and final receipts.
- **Admin Portal & Platform Governance:** Dedicated `/admin` dashboard (students, active/pending shopkeepers, registered/active shops, orders summary, aggregate confirmed net revenue & UPI/Cash/refund breakdown, complaints, pending refunds), user search/filtering, shopkeeper creation/approval, print shop creation/assignment/activation (`/admin/platform`), password recovery reset, student deletion review, escalated complaints, global announcements, upload/retention policy configuration, platform CSV exports (`/admin/export/<report>.csv`), security audit logs, and admin profile/password controls (`/admin/account`).
- **Shopkeeper Dashboard & Student Portal:** Multi-shop ownership and strict per-shop data isolation (`shops`, `shop_settings`, `shop_audit_logs`), shopkeeper profile/business contact/password management (`/shop/account`), stage-grouped shop queues, search/filter controls, configurable pricing/hours/closure/printer availability/retention policy, daily/weekly/monthly net revenue, UPI vs. Cash revenue, outstanding cash, processing time, peak hours, popular services, aggregate paper savings, CSV export (`/shop/export.csv`), student profile management (`/student/account`: college, department, roll number, password change, account deletion requests), student complaint submission & status tracking (`/student/complaints`), student order search/date/payment/status filters, one-click reorder at current rates (with fresh upload fallback if PDFs were purged), cancellation approval flow, and printable/downloadable receipts.
- **Security, Document Privacy & Production Readiness:** CSP and security headers, CSRF validation, path-traversal-proof private `instance/uploads/` storage, `order_audit_logs`, configurable automatic PDF retention & deletion (`cleanup-pdfs`), WSGI entrypoint (`wsgi.py`, `gunicorn.conf.py`), `/health` / `/healthz` checks, and online SQLite backup (`backup-db`).

## Local Setup (Windows PowerShell)
```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:SHOP_EMAIL="shop@campus.local"
$env:SHOP_PASSWORD="ReplaceWithYourOwnStrongPassword"
$env:SECRET_KEY="ReplaceWithALongRandomSecret"
.\.venv\Scripts\python.exe app.py
```
Open http://127.0.0.1:5000. Public `/register` creates `STUDENT` accounts. To bootstrap an `ADMIN` account securely or provision idempotent local demo accounts across all three roles (`STUDENT`, `SHOPKEEPER`, `ADMIN`):
```powershell
$env:ADMIN_EMAIL="admin@campus.local"
$env:ADMIN_PASSWORD="ReplaceWithYourOwnStrongAdminPassword"
.\.venv\Scripts\python.exe app.py bootstrap-admin
.\.venv\Scripts\python.exe app.py setup-demo-accounts
```
(`flask --app app bootstrap-admin` and `flask --app app setup-demo-accounts` are also available; `setup-demo-accounts` is disabled when `CAMPUSPRINT_ENV=production` and generates temporary random passwords if demo password env vars are unset.) For macOS/Linux use `python3 -m venv .venv`, `source .venv/bin/activate`, `pip install -r requirements.txt`, `export` for env vars, and `python app.py`.

## Environment & Payment Gateway Configuration
Copy `.env.example` to `.env` (never commit `.env` or actual secrets):
- **Production security:** Set `CAMPUSPRINT_ENV=production`, `SECRET_KEY` (>= 32 chars), `SESSION_COOKIE_SECURE=1`, and `TRUST_PROXY_HEADERS=1` behind an HTTPS reverse proxy.
- **Razorpay UPI Gateway:** Set `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, and `RAZORPAY_API_BASE=https://api.razorpay.com/v1`. Point Razorpay webhooks to `POST /webhooks/razorpay` for `payment.captured`, `order.paid`, `payment.authorized`, `payment.failed`, `refund.processed`, and `refund.failed`.
- **Manual UPI fallback:** Set `SHOP_UPI_ID` for UPI deep-link payments without Razorpay credentials.

## Production Deployment & Persistent Storage
- **WSGI entrypoint:** Use `wsgi:application` (for example `gunicorn -c gunicorn.conf.py wsgi:application` on Linux, or Waitress `waitress-serve --host=127.0.0.1 --port=8000 wsgi:application` on Windows).
- **Persistent storage:** Set `CAMPUSPRINT_INSTANCE_DIR` to a persistent, private (`0700`) volume outside the container/app build directory so `campus.db` and `uploads/` survive restarts/redeploys. Set `SQLITE_WAL=1` (enabled automatically in production) for concurrent read/write safety.
- **Health checks:** Configure load balancer or monitor probes against `GET /health` (or `/healthz`), which verifies SQLite connectivity and writable upload storage.

## Maintenance: Privacy Cleanup & Database Backups
- **PDF retention cleanup:** Run `.\.venv\Scripts\python.exe app.py cleanup-pdfs` (or `--dry-run`) on a recurring schedule (Task Scheduler / cron) to purge expired terminal or abandoned unpaid PDFs while preserving order metadata and receipts.
- **Online SQLite backup & recovery:**
  ```powershell
  .\.venv\Scripts\python.exe app.py backup-db C:\backups\campus-backup.db
  ```
  `backup-db` uses SQLite's online backup API and verifies `PRAGMA quick_check`. To restore, stop the app server, replace `campus.db` inside `CAMPUSPRINT_INSTANCE_DIR` (or `instance/`) with the verified backup file (removing any stale `-wal`/`-shm` files), and restart the server.

## Automated Tests
```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_app
```
`tests/test_app.py` uses isolated temporary databases/upload directories and mocked Razorpay provider responses (no real customer PDFs or payment credentials).
