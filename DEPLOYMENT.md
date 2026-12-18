# CampusPrint Production Deployment Guide (Vercel + Neon PostgreSQL + Supabase Storage)

This guide covers deploying CampusPrint to **Vercel Python Serverless (Fluid Compute)** using Vercel's native Flask preset (`app.py`) backed by **Neon PostgreSQL** and private **Supabase Storage** for uploaded PDFs, while keeping local SQLite development intact.

---

## 1. Architecture Overview

| Concern | Local Development | Production (Vercel) |
| :--- | :--- | :--- |
| **Runtime** | `python app.py` / `wsgi:application` | `app.py` (`"framework": "flask"`, `[tool.vercel] entrypoint = "app:app"`, Fluid Compute, Python `>=3.12,<3.14`) |
| **Database** | SQLite in `instance/campus.db` | Managed **Neon PostgreSQL** via `DATABASE_URL` (`psycopg` + `psycopg_pool`) |
| **PDF Storage** | Private local directory `instance/uploads/` | Private **Supabase Storage** bucket (`campusprint-pdfs`) via short-lived signed URLs |
| **Static Assets** | Flask `/static/...` | `scripts/build_static.py` -> `public/static/` served on Vercel CDN (`/sw.js` stays on Flask for `Service-Worker-Allowed: /` & `no-store`) |
| **Scheduled Cleanup** | `python app.py cleanup-pdfs` | Vercel Cron -> `GET /api/cron/cleanup-pdfs` with `Authorization: Bearer <CRON_SECRET>` |

> In production (`CAMPUSPRINT_ENV=production` or `VERCEL_ENV=production`), CampusPrint **refuses** to start or accept requests if PostgreSQL (`DATABASE_URL`) or private Supabase Storage (`STORAGE_PROVIDER=supabase`) is missing—it never falls back silently to ephemeral `/tmp` storage or SQLite.

---

## 2. Environment Variables Matrix

Copy `.env.example` for reference. Configure secrets exclusively in **Vercel Project Settings -> Environment Variables** (never commit `.env`).

| Variable | Local | Vercel Preview | Vercel Production | Notes |
| :--- | :--- | :--- | :--- | :--- |
| `CAMPUSPRINT_ENV` | `development` | `production` (or omit if `VERCEL_ENV` used) | `production` | Activates fail-closed DB/storage checks, HSTS, Secure cookies |
| `SECRET_KEY` | Any dev string | Random `>=32` chars | Random `>=32` chars | Separate secrets per environment |
| `DATABASE_URL` | Unset (SQLite) | Neon Preview branch URL | Neon Production URL | Use pooled `?sslmode=require` connection string |
| `AUTO_RUN_MIGRATIONS` | `1` | `0` | `0` | Run migrations explicitly before/during release (`migrate-db`) |
| `STORAGE_PROVIDER` | `local` | `supabase` | `supabase` | Disallows ephemeral local disk in production |
| `SUPABASE_URL` | Unset | Staging/Dev project URL | Production project URL | e.g. `https://<project-ref>.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | Unset | Staging service key | Production service key | Keep server-only; never expose to browser |
| `SUPABASE_STORAGE_BUCKET` | `campusprint-pdfs` | `campusprint-pdfs` | `campusprint-pdfs` | **Private** bucket (Public access OFF) |
| `SUPABASE_SIGNED_URL_TTL` | `60` | `60` | `60` | Short-lived download redirect TTL (`15`–`600` seconds) |
| `CRON_SECRET` | Optional | Random `>=24` chars | Random `>=24` chars | Required `Bearer` token for `/api/cron/cleanup-pdfs` |
| `RAZORPAY_KEY_ID` | Test `rzp_test_...` | Test `rzp_test_...` | Live `rzp_live_...` | Separate Test vs Live keys; leave unset for manual UPI fallback |
| `RAZORPAY_KEY_SECRET` | Test secret | Test secret | Live secret | Server-side signature & payment capture verification |
| `RAZORPAY_WEBHOOK_SECRET` | Webhook secret | Test webhook secret | Live webhook secret | HMAC-SHA256 verification on `/webhooks/razorpay` |
| `TRUST_PROXY_HEADERS` | `0` | Automatic on Vercel | Automatic on Vercel | `ProxyFix` enables automatically when `VERCEL` or `1` |
| `VAPID_PUBLIC_KEY` / `PRIVATE_KEY` | Optional | Optional | Optional | Optional Web Push (`pywebpush`) |

---

## 3. Managed PostgreSQL Setup (Neon via Vercel Marketplace)

1. In the Vercel Dashboard, add the **Neon PostgreSQL** integration to your project (or provision a Neon database externally and copy its **pooled** `DATABASE_URL` with `sslmode=require`).
2. Pull environment variables locally (`vercel env pull .env.local` or export `DATABASE_URL` in your shell) without committing them.
3. Run the explicit, versioned, idempotent schema migrations against PostgreSQL:
   ```powershell
   .\.venv\Scripts\python.exe app.py migrate-db
   ```
4. **Migrating existing local SQLite data (optional):**
   If moving existing users, shops, printers, orders, payments, or audit logs from `instance/campus.db` to Neon:
   ```powershell
   $env:DATABASE_URL="postgresql://..."
   .\.venv\Scripts\python.exe scripts\migrate_sqlite_to_postgres.py --sqlite instance\campus.db
   ```
   The script verifies target tables, inserts rows idempotently (`ON CONFLICT DO NOTHING`), and resets PostgreSQL identity sequences (`setval`).
5. **Backups & recovery:** Use Neon Point-in-Time Restore (PITR) / automated snapshots in production, or export logical backups with `pg_dump "$DATABASE_URL" > backup.sql` (do not use SQLite `backup-db` against PostgreSQL).

---

## 4. Private PDF Storage Setup (Supabase Storage)

Large PDFs bypass Vercel Functions' 4.5 MB request/response limit using authenticated presigned direct uploads and short-lived signed downloads:

1. In your Supabase project, create a storage bucket named `campusprint-pdfs` (or your `SUPABASE_STORAGE_BUCKET` value) with **Public bucket OFF (Private)**.
2. Do **not** grant anonymous/public SELECT policies on this bucket; all reads and uploads go through backend-minted short-lived signed URLs (`SUPABASE_SERVICE_ROLE_KEY` remains strictly server-side).
3. Configure **CORS** on Supabase Storage (if custom origins are restricted) to allow browser `PUT` requests from your Vercel domain and localhost during staging.
4. Set `STORAGE_PROVIDER=supabase`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, and `SUPABASE_STORAGE_BUCKET` in Vercel.

**How the upload & download flow stays secure:**
- `POST /api/uploads/presign` (student + CSRF + upload rate-limit) creates a `pending` row in `staged_uploads` and returns a short-lived signed PUT URL.
- Browser uploads the PDF bytes directly to Supabase Storage without hitting Vercel Function payload limits.
- `POST /api/uploads/validate` fetches the object server-side via `SUPABASE_SERVICE_ROLE_KEY`, enforces size/page/header/encrypted/`/JavaScript` rules via `validate_pdf_bytes()`, deletes invalid objects immediately, and marks valid uploads `validated`.
- `POST /orders` consumes `staged_upload_ids` authoritatively, recalculating page counts and pricing server-side inside a database transaction (`acquire_tx_lock()`).
- Shopkeeper downloads (`/shop/<oid>/pdf` and `/shop/<oid>/documents/<doc_id>/pdf`) authorize shop ownership + payment/status eligibility and return `302` to a short-lived signed download URL (`Cache-Control: private, no-store`, `Referrer-Policy: no-referrer`).

---

## 5. Razorpay & Webhook Setup

1. Create Test Mode API keys in the Razorpay Dashboard for staging/Preview deployments and Live Mode keys for Production.
2. In Razorpay Dashboard -> **Webhooks**, add:
   - **URL:** `https://<your-production-domain>/webhooks/razorpay`
   - **Secret:** Same random string set as `RAZORPAY_WEBHOOK_SECRET`
   - **Events:** `payment.captured`, `payment.failed`, `refund.processed`
3. Verify the CSP header in `app.py` permits `checkout.razorpay.com` and `api.razorpay.com` (and dynamically includes your configured `SUPABASE_URL` origin).

---

## 6. Initial Admin Account Bootstrap

Public `/register/admin` is permanently disabled (`403`). Seed the initial administrator securely using environment variables (remove `ADMIN_PASSWORD` after running if desired):

```powershell
$env:DATABASE_URL="postgresql://..."
$env:ADMIN_EMAIL="admin@yourdomain.edu"
$env:ADMIN_PASSWORD="ReplaceWithStrongUniquePassword"
$env:ADMIN_NAME="CampusPrint Admin"
.\.venv\Scripts\python.exe app.py bootstrap-admin
```

Only administrators can approve or create shopkeeper accounts from `/admin`.

---

## 7. Scheduled PDF Retention & Cleanup (Vercel Cron)

`vercel.json` defines a daily cron schedule (`0 3 * * *`) hitting `/api/cron/cleanup-pdfs`:
- Set `CRON_SECRET` (`>=24` random chars) in Vercel Production Environment Variables. Vercel automatically sends `Authorization: Bearer <CRON_SECRET>`.
- Manual trigger / verification:
  ```bash
  curl -i -H "Authorization: Bearer $CRON_SECRET" "https://<your-domain>/api/cron/cleanup-pdfs?dry_run=1"
  ```
- Unauthenticated or malformed bearer headers return `401` (`503` if `CRON_SECRET` is missing). Note: Vercel Hobby limits crons to once per day; Pro plans support higher-frequency schedules if stricter retention windows are configured.

---

## 8. Vercel Dashboard Settings, Validation, Promotion & Rollback

1. **Vercel Project Settings -> Build and Deployment:**
   - **Framework Preset:** `Flask` (or auto-detected from `"framework": "flask"` in `vercel.json`)
   - **Root Directory:** `./` (or `CampusPrint` if `CampusPrint` sits inside a parent folder in your Git repo)
   - **Build Command Override:** Leave OFF/default (uses `[tool.vercel.scripts].build = "python3 scripts/build_static.py"` in `pyproject.toml`)
   - **Output Directory Override:** Leave OFF/default (Vercel serves `public/**` automatically for Flask static assets while routing Flask endpoints directly to `app:app`)
   - **Fluid Compute:** Enabled (`"fluid": true` in `vercel.json`)
2. **Validate production config locally before deploying:**
   ```powershell
   .\.venv\Scripts\python.exe app.py check-config
   .\.venv\Scripts\python.exe scripts\build_static.py
   .\.venv\Scripts\python.exe -m unittest tests.test_app
   ```
3. **Deploy Preview first:**
   - Push to a feature branch or deploy a Vercel Preview (`vercel`).
   - Run smoke checks on the Preview URL: `GET /healthz`, student signup/login, direct PDF upload + quote, Cash at Pickup & Razorpay Test Mode checkout, shopkeeper PDF download redirect, 6-digit + QR collection, and admin dashboard.
4. **Promote / Deploy Production & Rollback:**
   - Run `app.py migrate-db` against the production Neon database (`001`–`003` are backward-compatible and additive).
   - Deploy to production (`vercel --prod` or merge to `main` via Vercel Git integration).
   - Verify **HTTPS & Custom Domain** (`https://...`), HSTS header, PWA manifest (`/manifest.webmanifest`), service worker (`/sw.js`), camera QR scanner permissions, geolocation, and iOS standalone Web Push.
   - **Rollback:** Promote the previous healthy deployment immediately in Vercel Deployments (`vercel rollback` / Dashboard) if any runtime regression occurs; additive migrations remain compatible with the prior release.
