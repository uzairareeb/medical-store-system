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
recent sales and expenses. **All seeded data is demo data** — clear it
before real use with **Settings → Danger Zone → Clear All Business Data**
(see below), then import the real medicines. Set `MEDICAL_SEED=0` to skip
demo seeding on a brand-new database (note: then no users exist — seed
once, change passwords, then clear demo data from Settings).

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
- **Purchase Edit/Delete (Admin):** Purchases list/detail have Edit and
  Delete. Editing (supplier, date, paid, items) reverses the old stock and
  applies the new in one transaction; supplier balance is computed from
  purchases, so it stays exact (supplier payments are supplier-level and
  are never touched). If stock from the purchase has already been sold,
  quantity cannot be reduced below the sold amount and Delete is blocked —
  with a clear message and nothing changed. Purchase-price changes apply
  only to a batch belonging solely to that purchase with nothing sold from
  it; shared/sold batches keep their original purchase price (use a new
  batch number for corrected stock). Sale price can always be updated.
  The invoice number never changes.

## Import medicines (Excel / CSV, Admin only)

**Medicines → Import Excel/CSV** (`/medicines/import`). Upload `.xlsx`
(data in the **Medicines** sheet) or `.csv` in the template format —
**Download template (CSV)** on that page gives the exact columns:
Medicine Name*, Type (Medical/Vet), Generic Name, Strength, Form, Company,
Category, Barcode, Rack, Pack Size, Strip Size, Reorder Level, Batch No,
Expiry, Stock Qty, Purchase Price, Sale Price.

- Only **Medicine Name** is required. Rows starting with **EXAMPLE** are
  skipped. Header matching is tolerant (case/spacing).
- **Type** Medical/Vet is stored per medicine and can be filtered on the
  Medicines page and at POS. Existing medicines default to Medical
  (automatic DB migration on startup).
- Stock Qty is in smallest units; with stock, Expiry is required
  (`YYYY-MM-DD` or `DD/MM/YYYY`) and a batch is created (Batch No defaults
  to `OPENING`). Prices are per smallest unit; commas/`Rs` are tolerated.
- A plain medicines list also imports — `Name, Type, Generic, Strength,
  Form, Company, Category, Barcode, Rack, Pack Size, Strip Size, Reorder
  Level, Stock (units)` with no prices/expiry columns. Stock becomes a
  no-expiry `OPENING` batch at price Rs 0 (sellable, sells last in FEFO);
  add real prices later via a purchase. Import such a list only once —
  re-importing adds the stock again (medicines themselves are not
  duplicated).
- New companies/categories are created automatically. A medicine that
  already exists (barcode + same name/strength, else name + strength +
  company, else name + strength + form) is reused and updated; same name
  with a different strength/barcode stays a separate medicine, and a
  barcode shared by different medicines never merges them.
- **All-or-nothing:** every row is validated first; if any row is invalid,
  nothing is imported and the page lists row numbers + reasons.
  Max file size 5 MB / 5,000 rows.

## Sales / Purchases Excel auto-import (Admin only)

**Sales → Import Sales (Excel)** (`/sales/import`) and **Purchases →
Import Purchases (Excel)** (`/purchases/import`). Each page downloads an
`.xlsx` template (headers + EXAMPLE rows + Instructions sheet; EXAMPLE
rows are skipped) and accepts `.xlsx`/`.csv` with tolerant header aliases.

- **Sales columns:** Bill No (optional), Date, Customer, Medicine, Qty,
  Unit (tablet/strip/pack), Price (per that unit; blank = normal sale
  price), Discount, Paid. Same Bill No = one bill; without it,
  Date + Customer = one bill. Medicine must already exist (exact name or
  barcode) — unknown rows are reported, never created. New customers are
  created; blank customer = walk-in. Stock deducts FEFO, expired blocked.
- **Purchases columns:** Bill No (optional), Date, Supplier, Medicine,
  Qty (smallest units), Purchase Price, Sale Price, Batch, Expiry, Paid.
  Same Bill No = one bill; without it, Date + Supplier = one bill. New
  suppliers/medicines are created (medicine type Medical); batch stock
  with expiry and the supplier ledger update together.
- Discount/Paid are **bill totals** — write once per bill (first row).
  Blank Paid: sale = paid in full, purchase = nothing paid. Blank Date =
  today.
- **Per-bill transaction:** a failing bill (insufficient/expired stock,
  walk-in udhaar, paid over purchase total) imports nothing; other bills
  import. The report lists bills created, rows ok and every problem with
  its row number. The identical file cannot be imported twice unless
  "Import again anyway" is ticked (file-hash guard).

## Bill Edit (Admin + Cashier)

**Sales list / Receipt → Edit Bill** (`/sales/<id>/edit`). Change item
price (price less), qty, remove/add items (POS medicine search),
discount, paid amount and customer. On save, old quantities return to
their original batches and new quantities deduct FEFO; totals, profit
and customer udhaar recalculate; invoice number/date never change;
`edited_at`/`edited_by` are recorded (auto-migrated on existing DBs).
Blocked with a clear message when a sale return exists on the bill, or
when stock is insufficient — nothing is half-saved.

## Clear all business data (Admin only)

**Settings → Danger Zone — Clear All Business Data.** Permanently deletes
medicines, batches/stock, sales, returns, purchases, suppliers, customers,
expenses, companies and categories (demo or real). **Users and store
settings are kept**, so the demo seed never re-runs. Requires typing
`RESET` to confirm — download the JSON backup first. Intended flow for
going live: backup → clear demo data → import real medicines.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

61 tests: FEFO order, expired blocked, insufficient stock blocked,
walk-in udhaar rejected vs customer udhaar recorded, strip/pack conversion
+ % discount, purchase stock + supplier balance, return restock + balance
adjustment, return-over-sold blocked, profit calculation, cashier blocked
from admin routes, admin dashboard + POS checkout + receipt, login required,
xlsx import (EXAMPLE skip, Vet type, duplicate-medicine batch merge), CSV
import (tolerant headers/numbers), invalid row imports nothing, template
download, cashier blocked from import/clear, clear-data wrong-confirm vs
RESET (keeps users/settings, seed does not re-run, pages load empty),
purchase edit qty up/down + item add/remove, edit price/total/paid,
supplier-change balances, edit blocked when stock sold, purchase-price
change blocked on shared/sold batch, delete reverses stock + balance and
keeps supplier payments, delete blocked when stock sold, purchase
edit/delete routes + cashier 403, welcome splash after login (admin +
cashier land on /welcome once per session, Open Software enters dashboard,
unauthenticated/wrong-password never reach it, deep-link next honoured
after the splash), supplier/customer gross ledgers (total purchased/sales,
paid/cash received, running baqi = balance), ledger list grand totals,
company stock-purchased/value totals, empty-party ledger zeros + cashier
blocked from suppliers/masters, POS same-window receipt autoprint (no
popup), thermal receipt print page 80mm auto / 72mm print width (no
blank-paper feed) + desktop shell dynamic-height silent print, plain
medicines-list import (Stock (units) no-expiry OPENING batch, duplicate
strengths separate, shared barcode never merges, exact-duplicate rows
merged), sales Excel import (Bill-No and date+customer grouping, FEFO,
discount/paid/udhaar, customer auto-create, unknown-medicine row error,
insufficient/expired bill fails while others import, duplicate-file hash
guard + explicit re-import, header aliases/barcode, xlsx template +
EXAMPLE skip), purchases Excel import (batch+expiry, supplier ledger +
paid, new supplier/medicine, defaults, duplicate guard, row/bill errors),
bill edit (price-less + qty stock/balance, add/remove item, blocked with
returns, insufficient stock changes nothing), import/edit role access
(cashier cannot import, can edit bill) + template downloads.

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
