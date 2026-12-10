# CampusPrint
A local-first campus print ordering MVP. Student and shop roles, PDF validation/page counting, server-side price calculation, UPI deep link (optional), manual payment verification, sequential queue and student status view, shop summary metrics.

## Windows PowerShell setup
```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:SHOP_EMAIL="shop@campus.local"
$env:SHOP_PASSWORD="ReplaceWithYourOwnStrongPassword"
$env:SECRET_KEY="ReplaceWithALongRandomSecret"
.\.venv\Scripts\python.exe app.py
```
Open http://127.0.0.1:5000. Register a student. Use another browser/private window to sign into the shop account. Shop account is created on first launch; changing the environment password later does not reset an existing account. For macOS/Linux use `python3 -m venv .venv`, `source .venv/bin/activate`, `pip install -r requirements.txt`, `export` for environment variables and `python app.py`.

## Demo flow
Upload an unencrypted PDF (1–500 pages, total request <=20 MB), choose copies, print type and binding. Price: ₹2 B&W/page, ₹8 color/page, ₹30 spiral/copy. Submit a unique fictional reference of at least 6 characters in demo mode. In shop dashboard verify the test reference, download the PDF, advance Queued → Printing → Ready → Collected. Refresh student dashboard to see changes. Print manually using a PDF reader and selected settings. No printer driver integration.

## Real payment and deployment
Set `SHOP_UPI_ID` for manual UPI deep links, or configure Razorpay sandbox/live credentials exclusively via environment variables (`RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, optional `RAZORPAY_API_BASE=https://api.razorpay.com/v1` — see `.env.example`). Razorpay orders are created server-side via `POST /v1/orders`, verified via HMAC-SHA256 signature + `GET /v1/payments/{id}`, reconciled asynchronously via `POST /webhooks/razorpay` (`X-Razorpay-Signature`), and refunded via `POST /v1/payments/{id}/refund`. Never rely on frontend callbacks alone. Add HTTPS, production WSGI hosting (`CAMPUSPRINT_ENV=production` and `SECRET_KEY` >= 32 chars), rate limits, backups, and access control reviews. SQLite and uploaded PDFs live in `instance/` and are excluded from Git. Never commit student documents or `.env` credentials.

## Git
```sh
git init
git add .
git commit -m "feat: initial CampusPrint MVP"
git branch -M main
git remote add origin YOUR_REPOSITORY_URL
git push -u origin main
```
Create an empty GitHub repository first. For later changes use `git status`, review diffs, stage relevant files, commit and push.
