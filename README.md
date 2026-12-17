# Lemon — Indian D2C Tax, Books & GST Monthly Close on Your PC

Lemon is a calm, local-first accounting and GST workspace built for Indian D2C brand founders.
Everything runs on your Windows PC and opens in your browser at `http://127.0.0.1:8000`
(loopback-only, so your books never leave your computer). You can use Lemon completely
offline at ₹0; optional online connectors turn on only when you add your own keys.

---

## What Lemon Does

- Keeps your purchase bills, sales, and GST working papers in one local SQLite database.
- Reconciles Shopify, Shiprocket, Razorpay, Amazon, Flipkart, and bank statement CSVs.
- Checks GSTR-2B against your books, flags ITC leaks, and prepares GSTR-1 / GSTR-3B files.
- Gives you a plain-English To-Do list each month and a 1-click CA Audit Pack ZIP.

---

## 1-Click Install & Startup (Windows)

**Option 1 — Packaged Windows app (recommended for founders)**

1. Download `LemonSetup.exe` (or the portable `Lemon-Windows-x64.zip`) after building the
   package, or ask whoever built it for the file.
2. Double-click `LemonSetup.exe` and follow the prompts. No admin password is needed; it
   installs under `%LOCALAPPDATA%\Programs\Lemon`.
3. Launch **Lemon** from the Desktop or Start Menu shortcut. It opens
   `http://127.0.0.1:8000` in your default browser automatically.
4. For the portable ZIP, extract it and double-click `Lemon.exe` inside the `Lemon` folder.

**Option 2 — Run from this project folder**

1. Double-click `Start-Lemon.bat`.
2. The first time, run `uv sync` once in a terminal if `uv` asks for packages.
3. Lemon opens `http://127.0.0.1:8000` automatically; keep the terminal window open while
   you work, and press `Ctrl+C` to stop.

Lemon only listens on `127.0.0.1` (your own computer). It refuses to bind to public network
addresses.

---

## Optional API Keys (Stored Safely in Windows Credential Manager)

Lemon works offline at ₹0 by default. Optional features such as Gemini-powered bill reading,
direct Gmail/IMAP bill sync, GSP sandbox filing, Shopify sync, or connected banking stay off
until you add the matching key.

Never keep live keys in a plaintext `.env` file or commit them to git. Store them safely with
the built-in secrets command:

```powershell
lemon secrets set GEMINI_API_KEY
lemon secrets status
lemon secrets migrate-env --scrub
```

- On Windows, secrets are stored in **Windows Credential Manager** via `keyring`.
- If a credential vault is unavailable, Lemon falls back atomically to
  `%LOCALAPPDATA%\Lemon\config.json`, which is outside this project folder.
- `lemon secrets status` shows only masked previews such as `••••1234`; it never prints a
  full key.
- To remove a key later: `lemon secrets delete GEMINI_API_KEY`.
- After running `migrate-env --scrub`, your old `.env` secret lines are blanked while comments
  and non-secret settings are kept.

Supported secret keys: `GEMINI_API_KEY`, `AI_FALLBACK_API_KEY`, `COMPOSIO_API_KEY`,
`LEMON_IMAP_APP_PASSWORD`, `GSP_API_KEY`, `GSP_API_SECRET`, `SHOPIFY_ADMIN_TOKEN`,
`LEMON_BANKING_API_KEY`, and `LEMON_BANKING_API_SECRET`.

---

## Backup & Restore Your Books

Your local books live at:

```text
%LOCALAPPDATA%\Lemon\lemon.db
```

To take a safe backup:

1. Open Lemon and go to **Setup -> Backup, Appearance & Sample**.
2. Click **Download Backup (.zip)**. Lemon builds a verified ZIP with SHA-256 checksums for
   both the ZIP file and the database inside it.
3. Keep the ZIP somewhere safe (for example an encrypted drive or your cloud backup folder).

To restore on this PC or a new laptop:

1. Install and open Lemon on the new computer.
2. Go to **Setup -> Backup, Appearance & Sample**, paste the backup ZIP's SHA-256 checksum
   into the optional field, and click **Restore from Backup (.zip)**.
3. Choose the backup ZIP and confirm. Lemon checks the checksum and replaces your local
   books only when the backup is valid.

---

## Monthly Close Checklist

Follow these five quiet steps at the start of every month:

1. **Add or sync purchase bills** — upload PDFs/photos in Ask Lemon, or sync bills from your
   Gmail/IMAP inbox, and approve anything waiting in **To-Do**.
2. **Upload sales and settlement CSVs** — drop your Shopify, Shiprocket, Razorpay, Amazon,
   or Flipkart exports so Lemon matches every rupee and flags missing settlements.
3. **Upload GSTN GSTR-2B JSON** — compare portal credit with your saved bills and hold or
   reject mismatched invoices before claiming ITC.
4. **Clear To-Do items** — review each plain-English reminder in **To-Do** until nothing
   needs attention.
5. **Export for your CA** — open **Money & Tax -> Monthly Filing**, prepare your GSTR-1 /
   GSTR-3B offline JSONs, and click **Download Complete CA Audit Pack (.zip)** for your CA.

---

## Building the Windows Installer & Developer Quick Reference

Run these commands from the project root in Windows PowerShell:

```powershell
# Build the desktop app, smoke tests, portable ZIP, and installer (if Inno Setup is installed)
powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1

# Skip rebuilding the frontend bundle
powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1 -SkipFrontend

# Full quality gate (lint, types, sensors, schemas, frontend build, tests, evals, acceptance)
uv run python -m checks.gate

# Frontend only
cd frontend
npm run build
npx astryx doctor --built ../src/api/static
```

Build outputs:

- `dist\Lemon\Lemon.exe` — frozen desktop app (PyInstaller onedir)
- `dist\Lemon\Lemon-SHA256.txt` — SHA-256 checksum of `Lemon.exe`
- `dist\Lemon-Windows-x64.zip` — portable package
- `dist\LemonSetup.exe` — per-user installer created when Inno Setup (`iscc.exe`) is available
