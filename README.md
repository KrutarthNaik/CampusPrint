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
Set SHOP_UPI_ID to the actual merchant UPI ID before launch to enable a UPI deep link on supported devices. A reference is not proof of payment: verify amount and receipt independently. For a real deployment integrate an approved payment provider with server-created payment orders and verified webhooks; do not auto-verify based on client claims. Add HTTPS, production WSGI hosting, secure cookies, rate limits, email verification, malware scanning and isolated PDF processing, upload retention/deletion, audit logs, backups, and access control reviews. SQLite and files are local in instance/ and excluded from Git. Never commit student documents or credentials. Separate administrator role, automatic notifications, pricing management, multi-shop and live queue estimates are future work. No real payment or printer operation is performed in demo mode.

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
