# CampusPrint
A local-first campus print ordering, multi-shop print operations, and platform administration web application built with Flask and SQLite.

## Roles & Account Creation Instructions
CampusPrint enforces three independent account roles (`STUDENT`, `SHOPKEEPER`, `ADMIN`):

1. **STUDENT (Public Self-Registration):**
   - Open `GET /register` (or click **New student? Create account** on `/login`) to create an active `STUDENT` account with optional `college`, `department`, and `roll_number`.
   - Privilege escalation parameters on `/register` (for example `role=admin` or `role=shop`) are rejected with HTTP `403`.
2. **SHOPKEEPER (Admin-Provisioned or Admin-Approved):**
   - Admins can create an immediately active shopkeeper and assigned print shop via `POST /admin/shopkeepers` on `/admin`.
   - Prospective shopkeepers can also submit a pending request at `GET /register/shopkeeper`; login remains blocked (`403`) until an `ADMIN` approves the account via `/admin/users/<uid>/approve`.
   - Admins create, assign, or deactivate participating shops at `/admin/platform`.
3. **ADMIN (Environment-Configured CLI Bootstrap Only — No Public Registration):**
   - Public `/register/admin` is disabled (`403`). Bootstrap the initial administrator from environment variables:
   ```powershell
   $env:ADMIN_NAME="CampusPrint Admin"
   $env:ADMIN_EMAIL="admin@campus.local"
   $env:ADMIN_PASSWORD="ReplaceWithYourOwnStrongAdminPassword"
   .\.venv\Scripts\python.exe app.py bootstrap-admin
   ```
   - Also available via `flask --app app bootstrap-admin [--reset-password]`. Pass `--reset-password` to rotate an existing admin's password and invalidate prior sessions.

## Role-Specific Login, Dashboard & Logout Routes
| Role | Login Routes | Dashboard & Portal Routes | Account & Logout |
| :--- | :--- | :--- | :--- |
| **ALL (Auto-Redirect)** | `GET/POST /login`, `GET /` | Redirects authenticated users to `/student`, `/shop`, or `/admin` | `POST /logout` (CSRF-protected) |
| **STUDENT** | `GET/POST /login/student` (or `/login`) | `/student`, `/student/complaints`, `/notifications`, `/orders/<oid>/payment`, `/orders/<oid>/receipt` | `/student/account` |
| **SHOPKEEPER** | `GET/POST /login/shopkeeper` (or `/login`) | `/shop`, `/shop/pickup`, `/shop/export.csv`, `/orders/<oid>/receipt` (own shop only) | `/shop/account` |
| **ADMIN** | `GET/POST /login/admin` (or `/login`) | `/admin`, `/admin/platform`, `/admin/export/<orders\|users\|complaints\|audit>.csv` | `/admin/account` |

## Secure Local Demo Account Setup (Development Only)
Run the idempotent demo setup command to provision active local `STUDENT`, `SHOPKEEPER`, and `ADMIN` accounts without overwriting pre-existing passwords:
```powershell
.\.venv\Scripts\python.exe app.py setup-demo-accounts
# or: flask --app app setup-demo-accounts
```
- Reads `DEMO_STUDENT_EMAIL` / `DEMO_STUDENT_PASSWORD`, `DEMO_SHOP_EMAIL` (or `SHOP_EMAIL`) / `DEMO_SHOP_PASSWORD` (or `SHOP_PASSWORD`), and `DEMO_ADMIN_EMAIL` (or `ADMIN_EMAIL`) / `DEMO_ADMIN_PASSWORD` (or `ADMIN_PASSWORD`).
- If password env vars are unset when creating a missing demo account, temporary cryptographic random passwords are generated (`secrets.token_urlsafe(12)`) and printed to stdout without writing credentials to tracked files.
- Disabled automatically when `CAMPUSPRINT_ENV=production` (or `FLASK_ENV=production`).

## Role Permission Matrix
| Capability / Resource | Anonymous | STUDENT | SHOPKEEPER | ADMIN |
| :--- | :---: | :---: | :---: | :---: |
| Public student signup (`/register`) & login (`/login`) | Yes | Yes | Yes | Yes |
| Upload PDFs, customize prints, pay, track own orders & QR (`/student`, `/orders/*`) | No (`302`) | Own orders only (`403` others) | No (`403`) | No (`403`) |
| Own profile, password change, deletion request (`/student/account`) | No (`302`) | Own only | No (`403`) | No (`403`) |
| Submit & track own complaints (`/student/complaints`, `/student/complaints/<cid>`) | No (`302`) | Own only (`403` others) | Update assigned shop (`403` others) | View, escalate & resolve all |
| Assigned shop queue, pricing, hours, printer settings, analytics, CSV (`/shop*`) | No (`302`) | No (`403`) | Assigned shop only (`403` other shops) | No (`403`) |
| Download student PDFs (`/shop/<oid>/pdf`, `/shop/<oid>/documents/<id>/pdf`) | No (`302`) | No (`403`) | Assigned shop active jobs only (`403` others) | **Never (`403`)** |
| View/download order receipt (`/orders/<oid>/receipt`) | No (`302`) | Own verified orders | Assigned shop verified orders | **Never (`403`)** |
| Verify manual UPI, accept/settle cash, confirm pickup QR, issue refunds | No (`302`) | No (`403`) | Assigned shop only | **Never (`403`)** |
| Manage users, approve shopkeepers, assign/toggle shops, announcements, global settings (`/admin*`) | No (`302`) | No (`403`) | No (`403`) | Yes (cannot suspend self or last active admin) |

## Backward-Compatible Database Migrations
`init()` inside [`app.py`](app.py) inspects existing SQLite tables on startup via `PRAGMA table_info(...)` and upgrades older databases non-destructively without wiping rows:
- **`users`:** `role`, `status`, `created`, `approved_by`, `approved_at`, `suspended_reason`, `college`, `department`, `roll_number`, `deletion_status`, `deletion_reason`, `deletion_requested_at`, `deletion_decided_at`, `deletion_decision_note`, `password_changed_at`. Existing accounts keep their hashed passwords and default to `status='active'`.
- **`orders`:** `shop_id`, `paper_size`, `sidedness`, `instructions`, `selected_pages`, `total_paise`, `page_charge_paise`, `binding_charge_paise`, `payment_method`, `cash_accepted`, `payment_verified_at`, `payment_amount_paise`, `payment_verified_by`, `cash_received_paise`, `cash_change_paise`, pickup token columns, cancellation/refund columns, `reordered_from_id`, `files_deleted_at`, and Razorpay gateway columns. Pre-existing `orders` with `shop_id IS NULL` are backfilled to the default print shop.
- **`shops`, `shop_settings`, `shop_audit_logs`, `complaints`, `announcements`, `account_audit_logs`, `order_audit_logs`, `order_documents`, `print_queue`, `queue_priority_audit`, `notifications`, `rate_limits`, `gateway_payments`, `gateway_webhook_events`, `app_settings`:** Created idempotently with indexes (`COALESCE` / backfills preserve all pre-existing data).

## Implemented Feature Checklist (Audited & Verified)
- **Authentication, Account Lifecycle & RBAC:** Student registration, role-aware login (`/login`, `/login/student`, `/login/shopkeeper`, `/login/admin`), profile editing (`college`, `department`, `roll_number`), password changes with session invalidation, account suspension/reactivation, student deletion-request anonymization, CSRF/rate limiting, and cross-student / cross-shop / cross-role isolation.
- **PDF Processing & Authoritative Pricing:** Single and multi-PDF upload with drag-and-drop and browser preview, invalid/corrupted/encrypted/active-JS PDF rejection, automatic page counting, explicit `All`, `First N`, and `Custom` page ranges, B&W/color/A4/A3/duplex/spiral/instructions options, live `/orders/quote` breakdown, server-side pricing preserving historical rates, and exact per-page duplex calculations.
- **Razorpay & Cash Payments:** Environment-configured Razorpay Standard Checkout + webhook signature verification, Test Mode vs Live Mode separation (checkout, webhook, refund, and revenue analytics), atomic duplicate-payment and duplicate-webhook guards, safe payment retries, authorized refunds, Cash at Pickup acceptance/settlement/change calculation, insufficient-cash rejection, and printable/downloadable receipts.
- **Multi-Printer Management, Location Maps & Intelligent Queue:** Per-shop multiple printers (`supports_bw`, `supports_color`, `supports_a4`, `supports_a3`, `supports_duplex`, speeds, `available`/`busy`/`offline`/`maintenance`), compatible printer enforcement, synced Leaflet maps & geocoding (`nominatim`/`photon`/`locationiq`/`custom`/`disabled`) with stale-request guards, student nearby discovery (`/orders/compare`, Haversine distance, ETA & nearest/cheapest/fastest/recommended sorting), FIFO queue ETAs, priority adjustments with audit logs, and automatic printer/queue recovery on cancellation or full refund.
- **Camera QR, 6-Digit Pickup & Delivery Confirmation:** Registered Shop ID QRs, student single-use pickup QRs, shopkeeper-authorized collection QRs, self-hosted `html5-qrcode` camera scanning + image upload fallback, cryptographic 6-digit pickup codes (preserving leading zeros), atomic single-use delivery confirmation, QR/code cross-redemption blocking, and rate-limited invalid attempt tracking.
- **Notifications, PWA & Operational Dashboards:** Persistent in-app notifications, unread polling, optional VAPID Web Push with lock-screen privacy, installable PWA (`/manifest.webmanifest`, `/sw.js`, `/offline`) excluding authenticated/sensitive routes from cache, shopkeeper analytics & CSV exports, student eco-savings/reorder/cancellation/complaints, and admin platform governance & security audit logs.

### External Configuration Blockers (Environment / Hardware)
- **Live Razorpay Production Payments:** Automated checkout and webhooks operate in Test Mode when sandbox keys are configured; real production settlements require live `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, and `RAZORPAY_WEBHOOK_SECRET` merchant credentials in `.env`.
- **Optional Background Web Push:** Delivery to push services requires installing `pywebpush` and setting `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, and `VAPID_SUBJECT` in `.env` (in-app notifications remain active without them).
- **Physical Mobile Hardware & HTTPS:** Real smartphone rear/front camera autofocus QR scanning, GPS geolocation dialogs, and iOS `16.4+` Home Screen standalone PWA launch/Web Push require physical Android/iOS devices over HTTPS.

## Local Setup (Windows PowerShell)
```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:SECRET_KEY="ReplaceWithALongRandomSecret"
.\.venv\Scripts\python.exe app.py setup-demo-accounts
.\.venv\Scripts\python.exe app.py
```
Open http://127.0.0.1:5000. For macOS/Linux use `python3 -m venv .venv`, `source .venv/bin/activate`, `pip install -r requirements.txt`, `export` for env vars, and `python app.py`.

## Progressive Web App (PWA) Installation & HTTPS Guide
CampusPrint ships as an installable Progressive Web App (`/manifest.webmanifest`, root-scoped `/sw.js`, and branded `/offline` fallback) while remaining a normal server-rendered website:
- **Localhost development testing (PC):** `http://127.0.0.1:5000` and `http://localhost:5000` are treated as secure contexts by Chromium/Edge/Firefox/Safari, enabling service worker registration, offline fallback testing, and the **Install CampusPrint** button on the development machine.
- **Mobile devices & LAN / Production access (HTTPS required):** Browsers require a valid **HTTPS** certificate for service workers and PWA installation on any non-localhost origin (such as a phone accessing your LAN IP or a public domain). Terminate TLS at a reverse proxy (Nginx/Caddy/Cloudflare) or local HTTPS tunnel in front of `wsgi:application`, and set `SESSION_COOKIE_SECURE=1` and `TRUST_PROXY_HEADERS=1`.
- **Browser installation:**
  - **Chrome / Edge (Desktop & Android):** Click **Install CampusPrint** in the top navigation bar (or the address-bar install icon -> **Install**).
  - **iOS / iPadOS Safari:** Open Share menu -> **Add to Home Screen**.
  - **macOS Safari:** File -> **Add to Dock**.
  - **Standalone mode:** When launched as an installed app, install buttons and guides are hidden automatically.
- **Security & cache boundaries:** The service worker (`static/sw.js`) caches only explicitly allowlisted public static assets (`style.css`, JS scripts, app icons, `/manifest.webmanifest`) and the static `/offline` fallback. Authenticated HTML, PDFs, student records, 6-digit/QR pickup codes, Razorpay Checkout requests, and state-changing POST requests are never cached or queued offline; orders, payments, and pickup confirmations require an active server connection.
- **Camera QR Scanner (`html5-qrcode` + Fallbacks):**
  - Shopkeepers (**Scan Student QR** on `/shop` and `/shop/pickup`) and students (**Scan Shop QR** on `/student`) trigger camera permission on demand, prefer the rear camera, support switching cameras, allow QR image upload fallback, and release camera tracks on close/navigation.
  - Three distinct QR formats prevent cross-purpose confusion or arbitrary URL/payment QR execution: registered shop IDs (`CAMPUSPRINT:SHOP:v1:<code>`), single-use student pickup tokens (`CAMPUSPRINT:PICKUP:v1:<token>`), and shopkeeper-authorized collection QRs (`CAMPUSPRINT:COLLECT:v1:<token>`).
  - Mobile browsers and installed PWAs require **HTTPS** (or `localhost` on the development PC) and granted camera permissions for live camera streaming; QR image upload and manual 6-digit pickup codes remain available as fallbacks. Note: live physical rear/front camera hardware focus and iOS/Android Safari camera permission dialogs require verification on physical devices rather than automated headless tests.
- **Searchable Addresses & Synchronized Leaflet Maps:**
  - Student (`/student`) and Shopkeeper (`/shop`, `/shop/account`) location pickers use self-hosted Leaflet (`static/vendor/leaflet/`) with two-way synchronized draggable markers, OpenStreetMap attribution, and instant database-backed registered shop autocomplete (`/api/locations/shops`).
  - External address search (`/api/locations/search`) and reverse geocoding (`/api/locations/reverse`) support configurable providers (`GEOCODING_PROVIDER`: `nominatim`, `photon`, `locationiq`, `custom`, or `disabled`), request throttling (`GEOCODING_MIN_INTERVAL_MS`), response caching, and explicit `User-Agent` / `GEOCODING_CONTACT_EMAIL` headers. Public Nominatim is restricted to explicit user-triggered searches only (external autocomplete is disabled when `GEOCODING_PROVIDER=nominatim`); autocomplete against external providers requires configuring a permitting provider (`photon`, `locationiq`, or `custom`) and setting `GEOCODING_ALLOW_AUTOCOMPLETE=1`.
  - All API secrets stay on the backend; student reference coordinates remain ephemeral in-memory; manual map plotting and direct coordinates remain functional if geocoding is disabled or unreachable.
- **Optional VAPID Web Push Notifications:**
  - Persistent in-app notifications (`/notifications`) always remain active regardless of browser permission or Web Push configuration.
  - To enable background device Web Push alerts, install `pywebpush` (`pip install pywebpush`) and set `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, and `VAPID_SUBJECT` (e.g. `mailto:admin@campus.local`) in `.env` (never commit `VAPID_PRIVATE_KEY`).
  - Permission is requested only when clicking **Enable device notifications** on `/notifications`. Subscriptions deactivate on logout and are removed on account suspension or unsubscribe.
  - **Privacy:** Lock-screen / Web Push payloads intentionally omit 6-digit pickup codes, QR tokens, PDF filenames, and payment references; pickup codes appear only inside the authenticated CampusPrint portal.
  - **iOS Web Push requirement:** Apple iOS/iPadOS (`16.4+`) supports Web Push notifications **only** after installing CampusPrint via **Share -> Add to Home Screen** and launching it in standalone mode.
- **Mobile & Physical-Device Integration Checklist:**
  - Because headless test environments lack physical cameras, mobile OS Home Screen launchers, iOS Safari standalone shells, and live push-service endpoints, verify the following on physical Android (Chrome/Edge) and iOS (Safari 16.4+) devices over **HTTPS**: (1) install prompt / Add to Home Screen standalone launch, (2) rear/front camera permission prompt and autofocus QR decode, (3) GPS location permission prompt & denial fallback, and (4) lock-screen Web Push notification receipt & click navigation.

## Production Deployment, Storage, Cleanup & Backups
- **Vercel + Neon PostgreSQL + Supabase Storage:** See **[DEPLOYMENT.md](DEPLOYMENT.md)** for full instructions covering:
  - Vercel Python Fluid Compute (`"framework": "flask"`, `app.py`, `vercel.json`, `pyproject.toml`) and CDN static build (`scripts/build_static.py`).
  - Managed Neon PostgreSQL (`DATABASE_URL`, `app.py migrate-db`, `scripts/migrate_sqlite_to_postgres.py`).
  - Private Supabase Storage (`STORAGE_PROVIDER=supabase`, browser direct upload presigning `/api/uploads/presign`, server validation `/api/uploads/validate`, short-lived signed downloads).
  - Scheduled Vercel Cron PDF cleanup (`/api/cron/cleanup-pdfs`, `CRON_SECRET`), Razorpay Live webhooks, and admin bootstrap.
  - Run pre-deploy validation with `.\.venv\Scripts\python.exe app.py check-config`.
- **Self-hosted / Local Configuration:** Copy [`.env.example`](.env.example) to `.env` (never commit `.env` or real secrets). For single-server local/VM WSGI hosting, run `wsgi:application` (`gunicorn -c gunicorn.conf.py wsgi:application` on Linux, or `waitress-serve --host=127.0.0.1 --port=8000 wsgi:application` on Windows), set `CAMPUSPRINT_INSTANCE_DIR`, and probe `GET /health` or `GET /healthz`.
- **Scheduled PDF cleanup (local):** Run `.\.venv\Scripts\python.exe app.py cleanup-pdfs` (or `--dry-run`).
- **Online SQLite backup & recovery (local SQLite only):**
  ```powershell
  .\.venv\Scripts\python.exe app.py backup-db C:\backups\campus-backup.db
  ```
  `backup-db` uses SQLite's online backup API and runs `PRAGMA quick_check`. To restore, stop the server, replace `campus.db` inside `CAMPUSPRINT_INSTANCE_DIR` (removing any stale `-wal`/`-shm` files), and restart.

## Automated Tests
```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_app
```
`tests/test_app.py` executes end-to-end tests across isolated temporary SQLite databases/upload folders and mocked Razorpay API responses (no real customer PDFs or live credentials).
