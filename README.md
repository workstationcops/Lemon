# Lemon — Indian D2C Tax, Books & GST Monthly Close on Your PC

Lemon is a calm, local-first accounting and GST workspace for Indian D2C brand founders.
It runs on your Windows PC and opens in your browser at `http://127.0.0.1:8000` (or the
next free loopback port in `8001–8020`). Lemon only binds to loopback
(`127.0.0.1`, `localhost`, or `::1`) and refuses public network addresses.

---

## What Stays on Your Computer vs What Leaves It

- Your local SQLite books live at `%LOCALAPPDATA%\Lemon\lemon.db` and stay on your PC.
- **Gemini and Datalab stay on natively every time Lemon starts.** Without any saved key,
  Lemon works fully by hand at ₹0. Once you save your own Gemini key or Datalab key in Setup
  (or via the command line), they stay on automatically whenever Lemon opens — and you can
  switch AI off at any time in Setup.
- **When Gemini is on, this goes to Google (Gemini) under your own key:**
  - bills you give Lemon (photos, PDFs and text, also ones from your email), with supplier
    names, GSTINs and amounts, plus your business name and GSTIN;
  - your questions, with a summary of your books: your business name and GSTIN, totals, supplier
    names with their invoice numbers and amounts, and numbers of orders with a refund or an open
    point, but no names or addresses of your customers;
  - the sender, subject, first words and file names of emails that may hold a bill, so that Lemon
    can leave the others alone;
  - bank statement lines Lemon could not match, product names that need an HSN code, and
    supplier invoices that nearly match your GST records;
  - in the government website helper, your question and the visible text of the page.

  On Google's free tier, Google may use what you send to improve its products. On the paid
  tier it does not. Your passwords, logins and the books database itself are never sent.
- **Datalab (optional).** If you add a Datalab key and AI is on, photos, scans and PDF bills that
  Lemon cannot read by itself go to Datalab. Lemon asks Datalab to delete its copy after reading.
- **Exchange rates.** For a bill in a foreign currency, Lemon asks two public rate services
  (`api.frankfurter.dev` and `cdn.jsdelivr.net`) for the rate of that day. They see the
  currency and the date, nothing else about the bill.
- **Email and Shopify.** The app-password connection and Shopify talk only to the accounts
  you connect. "Google sign-in" goes through Composio, an outside service that can read the
  emails Lemon asks for.

---

## What Lemon Does

- Keeps your purchase bills, sales, and GST working papers in one local SQLite database.
- Reconciles Shopify, Shiprocket, Razorpay, and bank statement CSV files, plus marketplace
  sales reports from Amazon and Flipkart.
- Checks GSTR-2B against your books, flags ITC leaks and bill dates that differ, and prepares
  GSTR-1 / GSTR-3B files.
- Gives you a plain-English To-Do list each month and a 1-click CA Audit Pack ZIP.

---

## How GST Filing Works

Lemon prepares official GSTR-1 and GSTR-3B offline JSON files and CA working papers for
you. You or your CA upload those files on `gst.gov.in`. Everything needed to prepare them
works offline; Lemon never needs your portal password.

## What Lemon Does Not Do

- Lemon does not file or stage returns on `gst.gov.in`. You or your CA upload the offline
  JSON files yourself.
- Lemon does not sync bank accounts automatically; it uses CSV upload (bank statement CSVs).
- Lemon does not replace a Chartered Accountant for statutory sign-off.

---

## 1-Click Install & Startup (Windows)

**Option 1 — Packaged Windows app (recommended for founders)**

1. Run `LemonSetup.exe` and follow the prompts. No admin password is needed; it installs
   under `%LOCALAPPDATA%\Programs\Lemon`.
2. Launch **Lemon** from the Desktop or Start Menu shortcut. `Lemon.exe` opens with no
   console window and picks port `8000` or the next free port in `8001–8020`
   automatically. If Lemon is already running, it reuses that copy and opens its browser
   tab instead of starting a second server.
3. For the portable ZIP, extract `Lemon-Windows-x64.zip` and double-click `Lemon.exe`
   inside the `Lemon` folder.

**Option 2 — Run from this project folder**

1. Double-click `Start-Lemon.bat`.
2. The first time, run `uv sync` once in a terminal if `uv` asks for packages.
3. Lemon opens the browser automatically; keep the terminal window open while you work,
   and press `Ctrl+C` to stop.

---

## Start, Quit & Logs (Windows)

- **Quit Lemon** from **Setup -> Quit Lemon**, or run `Lemon.exe --stop`.
- In the packaged app, use `lemon-cli.exe` (in the same folder as `Lemon.exe`) for command
  line tools:

```powershell
lemon-cli.exe secrets set GEMINI_API_KEY
lemon-cli.exe secrets status
lemon-cli.exe ai status
```

- Error log path:

```text
%LOCALAPPDATA%\Lemon\logs\lemon.log
```

  The log rotates automatically (about 1 MB per file, 5 older copies). API keys, tokens,
  passwords, GSTINs, and PANs are masked automatically before anything is written.

- Builders: `packaging\build_windows.ps1` can optionally sign `Lemon.exe`,
  `lemon-cli.exe`, and `LemonSetup.exe` with `signtool` on Windows. Set
  `$env:LEMON_SIGN_CERT_THUMBPRINT` (a certificate in the Windows store) or
  `$env:LEMON_SIGN_PFX_PATH` plus `$env:LEMON_SIGN_PFX_PASSWORD` (a PFX file), and
  optionally `$env:LEMON_SIGN_TIMESTAMP_URL` (default RFC 3161 timestamp
  `http://timestamp.digicert.com`). The script never prints the signing password and warns
  `NOT SIGNED` when no certificate is configured. Never paste secret values into logs.

---

## Optional API Keys (Stored Safely in Windows Credential Manager)

Lemon works offline at ₹0 by default. Optional online features such as Gemini-powered bill
reading, direct Gmail/IMAP bill sync, or Shopify sync stay off until you add the matching
key.

**AI:** open **Setup -> AI Assistant**, paste your Gemini key, read what is sent to
Google and switch AI on. A saved key alone does not switch it on. You set a monthly budget
there and see what you have spent. From a terminal: `lemon-cli.exe ai on`,
`lemon-cli.exe ai budget`.

**Photos and scans:** Gemini reads them. For cheaper and more exact reading, add a Datalab key in
the same place, or with `lemon-cli.exe secrets set DATALAB_API_KEY`. Lemon uses Datalab's fast mode
(about ₹0.20 a page), and its balanced mode (about ₹0.65 more) only when a figure is missing, does
not add up or is not printed on the page. Both count in the same monthly budget.

**How AI is used, and what it costs:** [docs/HOW_AI_IS_USED.md](docs/HOW_AI_IS_USED.md).

**Bills from Gmail:** ask for a kind and a month, for example "fetch purchase invoices for
December from my Gmail". Lemon adds only bills with your company's name or GST number on them.
Logos, other companies, other months and files it could not read stay out of the books, and
the answer says how many and why.

Never keep live keys in a plaintext `.env` file or commit them to git. Store them safely:

```powershell
lemon-cli.exe secrets set GEMINI_API_KEY
lemon-cli.exe secrets status
lemon-cli.exe secrets migrate-env --scrub
```

From a source checkout, `lemon ...` works the same way as `lemon-cli.exe ...`.

- On Windows, secrets are stored in **Windows Credential Manager** via `keyring`.
- If a credential vault is unavailable, Lemon falls back atomically to
  `%LOCALAPPDATA%\Lemon\config.json`, which is outside this project folder.
- `lemon-cli.exe secrets status` shows only masked previews such as `••••1234`; it never
  prints a full key.
- To remove a key later: `lemon-cli.exe secrets delete GEMINI_API_KEY`.
- After running `migrate-env --scrub`, your old `.env` secret lines are blanked while
  comments and non-secret settings are kept.

Supported secret keys: `GEMINI_API_KEY`, `AI_FALLBACK_API_KEY`, `DATALAB_API_KEY`, `COMPOSIO_API_KEY`,
`LEMON_IMAP_APP_PASSWORD`, `SHOPIFY_ADMIN_TOKEN`, `LEMON_BANKING_API_KEY`, and
`LEMON_BANKING_API_SECRET`.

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
3. Type a **Backup password** before you download to encrypt the file. Lemon does not store
   the password: without it, nobody can open that backup, not even you. Without a password,
   keep the ZIP on an encrypted drive or in an encrypted cloud folder.

To restore on this PC or a new laptop:

1. Install and open Lemon on the new computer.
2. Go to **Setup -> Backup, Appearance & Sample** and click **Restore from Backup (.zip)**.
   To check the file first, open **More restore options** and paste its SHA-256 checksum.
3. Choose the backup ZIP and confirm. Lemon checks the checksum and replaces your local
   books only when the backup is valid.

---

## Monthly Close Checklist

Follow these five quiet steps at the start of every month:

1. **Add or sync purchase bills** — press **Add bill or file** on **Home**, or sync bills from
   your Gmail/IMAP inbox, and approve anything waiting in **To-Do**.
2. **Upload sales and settlement CSVs** — drop your Shopify, Shiprocket, Razorpay, Amazon,
   or Flipkart exports (plus bank statement CSVs) so Lemon matches every rupee and flags
   missing settlements or marketplace sales reports.
3. **Upload GSTR-2B from the GST portal (Excel or JSON)** — compare portal credit with your saved bills and hold or
   reject mismatched invoices before claiming ITC.
4. **Clear To-Do items** — review each plain-English reminder in **To-Do** until nothing
   needs attention.
5. **Export for your CA** — open **Money & Tax -> Monthly Filing**, prepare your GSTR-1 /
   GSTR-3B offline JSON files, and click **Download Complete CA Audit Pack (.zip)** for
   your CA.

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

- `dist\Lemon\Lemon.exe` — frozen desktop app (PyInstaller onedir, no console window)
- `dist\Lemon\lemon-cli.exe` — console companion for `secrets`, `ai status`, and `--stop`
- `dist\Lemon\Lemon-SHA256.txt` — SHA-256 checksums of the built programs
- `dist\Lemon-Windows-x64.zip` — portable package
- `dist\LemonSetup.exe` — per-user installer created when Inno Setup (`iscc.exe`) is available
