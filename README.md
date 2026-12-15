# Medical Store Management System

Complete medical store software: Dashboard, POS sale with FEFO (earliest-expiry
first) batch allocation, batch/expiry stock, purchases & suppliers, customer
udhaar ledger, sale returns, expenses, profit/expiry/low-stock reports,
CSV exports and JSON backup. Admin + Cashier roles.

**Stack:** Python Flask + Jinja · SQLite locally · Postgres (Neon) on Vercel
via `DATABASE_URL` (psycopg). English UI, teal + deep navy, responsive.

## Run locally

```bash
cd medical-store-system
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
# open http://127.0.0.1:5095
```

Demo data is seeded automatically on first run (empty database only).

## Demo logins — CHANGE THESE

| Role    | Username  | Password     |
|---------|-----------|--------------|
| Admin   | `admin`   | `admin123`   |
| Cashier | `cashier` | `cashier123` |

Change passwords in **Settings & Users** after first login.
Cashier can use POS, view sales, manage customers/udhaar and returns.
Admin has full access (purchases, suppliers, expenses, reports, settings,
users, backup).

## Demo data

Store name placeholder **"City Medical Store"** (edit in Settings).
Seeded: 15 Pakistani medicines (Panadol Extra, Brufen, Augmentin, Flagyl,
Risek, Arinac, Calpol, Disprin, Hydryllin, Surbex-Z, …) with batches
including one expired, one expiring within 30 days, one within 90 days and
one low-stock; 3 suppliers, 4 customers (one with udhaar), demo purchases,
recent sales and expenses. **All seeded data is demo data** — delete/replace
it before real use. To start completely fresh, delete `medical-store.db`
(or use a fresh Neon database) and restart; set `MEDICAL_SEED=0` to skip
demo seeding (note: then no users exist — seed once, change passwords,
then clear demo records from the UI).

## Key rules built in

- Stock is tracked **by batch** (batch no + expiry). POS sells
  earliest-expiry first (FEFO); **expired stock can never be sold**;
  insufficient stock is blocked.
- Quantities in smallest units; POS/purchase accept Unit / Strip / Pack
  and convert using each medicine's strip/pack sizes.
- Prices are per smallest unit (per tablet / per bottle).
- Walk-in customers must pay in full; udhaar requires a selected customer.
- Sale returns restock the original batch; refund adjusts udhaar first,
  remainder is cash refund.
- Profit = net sales − cost of medicines (batch purchase price) − returns;
  reports also deduct expenses for net profit.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

12 tests: FEFO order, expired blocked, insufficient stock blocked,
walk-in udhaar rejected vs customer udhaar recorded, strip/pack conversion
+ % discount, purchase stock + supplier balance, return restock + balance
adjustment, return-over-sold blocked, profit calculation, cashier blocked
from admin routes, admin dashboard + POS checkout + receipt, login required.

## Deploy (GitHub → Vercel → Neon)

1. Create GitHub repo **`medical-store-system`** and push this folder
   (`.venv/`, `medical-store.db` are git-ignored).
2. Vercel → Add New Project → import the repo.
   **Framework Preset: Flask**, root directory = repo root.
3. Vercel project → Storage → create/connect **Neon Postgres**
   (this sets `DATABASE_URL` automatically), or set `DATABASE_URL`
   manually in Environment Variables.
4. Add environment variable **`SECRET_KEY`** (long random string).
5. Deploy, open the production URL, log in as admin, **change both
   passwords immediately**, set real store name/address/phone in Settings.

Note: GitHub-API pushes do not always auto-trigger Vercel — if the live
site does not update, redeploy from the Vercel dashboard and verify the
deployed site itself.

## Known limitations

- JSON backup is download-only (no restore UI yet); keep copies safe.
- No SMS/WhatsApp reminders, no multi-branch, no FBR/PRA tax invoicing.
- Receipt printing uses the browser print dialog (80mm thermal CSS + A4).
- Barcode support is keyboard-wedge scanner friendly (scan into POS search;
  exact barcode match auto-adds to cart).
