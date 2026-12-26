"""Medicines Excel/CSV import + clear-business-data helpers.

Import format matches the prepared template (sheet "Medicines"):
Medicine Name* | Type (Medical/Vet) | Generic Name | Strength |
Form (Tablet/Syrup/Injection/etc) | Company | Category | Barcode | Rack |
Pack Size (units) | Strip Size (units) | Reorder Level (units) | Batch No |
Expiry (YYYY-MM-DD) | Stock Qty (units) | Purchase Price (per unit Rs) |
Sale Price (per unit Rs)

Rules: header matching is tolerant (case/space/punctuation-insensitive,
trailing * ignored); rows whose name starts with EXAMPLE are skipped;
every row is validated before anything is written, so an invalid file
imports nothing (all-or-nothing).
"""
import csv
import datetime as _dt
import hashlib
import io
import re

from medical.core import (SaleError, create_purchase, create_sale, money,
                          now_iso, today_iso)

TEMPLATE_HEADERS = [
    "Medicine Name*", "Type (Medical/Vet)", "Generic Name", "Strength",
    "Form (Tablet/Syrup/Injection/etc)", "Company", "Category", "Barcode",
    "Rack", "Pack Size (units)", "Strip Size (units)",
    "Reorder Level (units)", "Batch No", "Expiry (YYYY-MM-DD)",
    "Stock Qty (units)", "Purchase Price (per unit Rs)",
    "Sale Price (per unit Rs)",
]

EXAMPLE_ROW = [
    "EXAMPLE - Panadol Extra", "Medical", "Paracetamol + Caffeine", "500mg",
    "Tablet", "GSK", "Pain Relief", "", "A1", 100, 10, 200, "B-001",
    "2027-06-30", 1000, 2.80, 3.50,
]

MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_ROWS = 5000

# normalized header (lowercase alphanumerics only) -> record field
_HEADER_MAP = {
    "medicinename": "name", "name": "name", "medicine": "name",
    "type": "med_type", "typemedicalvet": "med_type",
    "genericname": "generic_name", "generic": "generic_name",
    "strength": "strength",
    "form": "dosage_form", "formtabletsyrupinjectionetc": "dosage_form",
    "dosageform": "dosage_form",
    "company": "company", "category": "category", "barcode": "barcode",
    "rack": "rack", "racklocation": "rack",
    "packsize": "pack_size", "packsizeunits": "pack_size",
    "stripsize": "strip_size", "stripsizeunits": "strip_size",
    "reorderlevel": "reorder_level", "reorderlevelunits": "reorder_level",
    "batchno": "batch_no", "batch": "batch_no", "batchnumber": "batch_no",
    "expiry": "expiry_date", "expirydate": "expiry_date",
    "expiryyyyymmdd": "expiry_date",
    "stockqty": "stock_qty", "stockqtyunits": "stock_qty",
    "stock": "stock_qty", "qty": "stock_qty", "quantity": "stock_qty",
    "stockunits": "stock_qty", "openingstock": "stock_qty",
    "stockinhand": "stock_qty", "currentstock": "stock_qty",
    "purchaseprice": "purchase_price",
    "purchasepriceperunit": "purchase_price",
    "purchasepriceperunitrs": "purchase_price",
    "saleprice": "sale_price", "salepriceperunit": "sale_price",
    "salepriceperunitrs": "sale_price",
}


def _norm_header(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower()
                  .rstrip("*").strip())


def read_upload(filename, data, sheet_names=("medicines",)):
    """Return rows (list of lists, header first). Raises ValueError.
    For .xlsx the first sheet matching sheet_names (case-insensitive)
    is used, else the first sheet that is not Instructions."""
    if not data:
        raise ValueError("The uploaded file is empty.")
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError("File is too large (maximum 5 MB).")
    name = (filename or "").lower()
    if name.endswith(".xlsx"):
        return _read_xlsx(data, sheet_names)
    if name.endswith(".csv"):
        return _read_csv(data)
    raise ValueError("Only .xlsx and .csv files are accepted.")


def _read_xlsx(data, sheet_names=("medicines",)):
    try:
        import openpyxl
    except ImportError:
        raise ValueError("Excel import is not available on this server.")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True,
                                    data_only=True)
    except Exception:
        raise ValueError("Could not read this Excel file. Please use the "
                         "template (.xlsx) or a CSV file.")
    try:
        wanted = [s.lower() for s in sheet_names]
        sheet = None
        for ws in wb.worksheets:
            if ws.title.strip().lower() in wanted:
                sheet = ws
                break
        if sheet is None:
            for ws in wb.worksheets:
                if ws.title.strip().lower() != "instructions":
                    sheet = ws
                    break
        if sheet is None:
            sheet = wb.worksheets[0] if wb.worksheets else None
        if sheet is None:
            raise ValueError("The Excel file has no sheets.")
        rows = [list(r) for r in sheet.iter_rows(values_only=True)]
    finally:
        wb.close()
    return rows


def _read_csv(data):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = max([",", ";", "\t"], key=first_line.count)
    return [row for row in csv.reader(io.StringIO(text), delimiter=delimiter)]


def _text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _parse_number(value, label):
    """Tolerant numeric parse: strips commas, Rs/PKR and spaces."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number.")
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "")
    s = re.sub(r"(?i)\b(rs|pkr)\b\.?", "", s).strip()
    try:
        return float(s)
    except ValueError:
        raise ValueError(f"{label} must be a number (got '{value}').")


def _parse_int(value, label, default, minimum):
    num = _parse_number(value, label)
    if num is None:
        return default
    if num != int(num):
        raise ValueError(f"{label} must be a whole number.")
    num = int(num)
    if num < minimum:
        raise ValueError(f"{label} must be at least {minimum}.")
    return num


def _parse_price(value, label):
    num = _parse_number(value, label)
    if num is None:
        return 0.0
    if num < 0:
        raise ValueError(f"{label} cannot be negative.")
    return money(num)


def _parse_date_value(value, label="Expiry"):
    """Accept Excel dates, YYYY-MM-DD, DD/MM/YYYY, DD-MM-YYYY, YYYY/MM/DD
    and Excel serial numbers. Returns ISO date or None when blank."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, _dt.datetime):
        return value.date().isoformat()
    if isinstance(value, _dt.date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value > 20000:  # Excel serial date
            return (_dt.date(1899, 12, 30)
                    + _dt.timedelta(days=int(value))).isoformat()
        raise ValueError(f"{label} must be a valid date.")
    s = str(value).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d.%m.%Y"):
        try:
            return _dt.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"{label} must be a valid date (got '{value}'). "
                     "Use YYYY-MM-DD.")


def _parse_expiry(value):
    return _parse_date_value(value, "Expiry")


def parse_rows(rows):
    """Validate raw rows. Returns (records, errors, skipped_example).
    errors: [(row_number, reason)] — row_number is the spreadsheet row."""
    if not rows:
        return [], [(1, "The file is empty.")], 0
    header = rows[0]
    col_field = {}
    for idx, cell in enumerate(header):
        field = _HEADER_MAP.get(_norm_header(cell))
        if field and field not in col_field.values():
            col_field[idx] = field
    if "name" not in col_field.values():
        return [], [(1, "Header row not found: the first row must contain "
                        "'Medicine Name' (use the template).")], 0
    if len(rows) - 1 > MAX_IMPORT_ROWS:
        return [], [(1, f"Too many rows (maximum {MAX_IMPORT_ROWS}).")], 0

    records, errors, skipped = [], [], 0
    for offset, raw in enumerate(rows[1:]):
        row_no = offset + 2
        cells = {}
        provided = set()
        for idx, field in col_field.items():
            value = raw[idx] if idx < len(raw) else None
            cells[field] = value
            if value is not None and str(value).strip() != "":
                provided.add(field)
        if not provided:
            continue  # fully blank row
        name = _text(cells.get("name"))
        if name.upper().startswith("EXAMPLE"):
            skipped += 1
            continue
        try:
            if not name:
                raise ValueError("Medicine Name is required.")
            if len(name) > 200:
                raise ValueError("Medicine Name is too long.")
            med_type_raw = _text(cells.get("med_type")).lower()
            if med_type_raw in ("", "medical", "human"):
                med_type = "Medical"
            elif med_type_raw in ("vet", "veterinary", "animal"):
                med_type = "Vet"
            else:
                raise ValueError(
                    f"Type must be Medical or Vet (got '{cells.get('med_type')}').")
            pack = _parse_int(cells.get("pack_size"), "Pack Size", 1, 1)
            strip = _parse_int(cells.get("strip_size"), "Strip Size", 1, 1)
            if strip > pack and pack != 1:
                raise ValueError("Strip Size cannot be larger than Pack Size.")
            stock_qty = _parse_int(cells.get("stock_qty"), "Stock Qty", 0, 0)
            expiry = _parse_expiry(cells.get("expiry_date"))
            if stock_qty > 0 and not expiry:
                if "expiry_date" in col_field.values():
                    raise ValueError(
                        "Expiry is required when Stock Qty is greater than 0.")
                # No Expiry column in the file at all (e.g. a plain
                # medicines list with Stock): opening stock batch with
                # no expiry (''), price 0 unless price columns exist.
                # No-expiry stock is sellable and sells last (FEFO).
                expiry = ""
            records.append({
                "row_no": row_no, "name": name, "med_type": med_type,
                "generic_name": _text(cells.get("generic_name")),
                "strength": _text(cells.get("strength")),
                "dosage_form": (_text(cells.get("dosage_form")) or "Tablet")[:50],
                "company": _text(cells.get("company")),
                "category": _text(cells.get("category")),
                "barcode": _text(cells.get("barcode")),
                "rack": _text(cells.get("rack")),
                "pack_size": pack, "strip_size": strip,
                "reorder_level": _parse_int(
                    cells.get("reorder_level"), "Reorder Level", 20, 0),
                "batch_no": _text(cells.get("batch_no")) or "OPENING",
                "expiry_date": expiry, "stock_qty": stock_qty,
                "purchase_price": _parse_price(
                    cells.get("purchase_price"), "Purchase Price"),
                "sale_price": _parse_price(
                    cells.get("sale_price"), "Sale Price"),
                "provided": provided,
            })
        except ValueError as e:
            errors.append((row_no, str(e)))
    if not records and not errors:
        errors.append((1, "No medicine rows found in the file "
                          "(EXAMPLE rows are skipped)."))
    return records, errors, skipped


def _master_id(conn, table, name, cache):
    """Get-or-create a company/category, case-insensitive."""
    if not name:
        return None
    key = name.lower()
    if key in cache:
        return cache[key]
    for row in conn.fetchall(f"SELECT id, name FROM {table}"):
        cache[row["name"].lower()] = row["id"]
    if key not in cache:
        cache[key] = conn.insert(f"INSERT INTO {table} (name) VALUES (?)",
                                 (name,))
    return cache[key]


def _find_existing_medicine(pool, rec):
    """Match a medicines-import row to an existing medicine, or None.

    Order: (1) barcode + same name + compatible strength — a barcode
    alone never merges different medicines (real files reuse barcodes
    across products/strengths); (2) name+strength+company (same form
    preferred when several); (3) when the row has no company,
    name+strength+form. Duplicate names with different strength or
    barcode therefore stay separate medicines."""
    name = _norm_name(rec["name"])
    strength = _norm_name(rec["strength"])
    company = _norm_name(rec["company"])
    form = _norm_name(rec["dosage_form"])
    same_name = [m for m in pool if _norm_name(m["name"]) == name]
    if rec["barcode"]:
        for m in same_name:
            if (m["barcode"] or "").strip().lower() \
                    == rec["barcode"].strip().lower() \
                    and _norm_name(m["strength"]) in (strength, ""):
                return m
    exact = [m for m in same_name
             if _norm_name(m["strength"]) == strength
             and _norm_name(m["company_name"]) == company]
    if exact:
        for m in exact:
            if _norm_name(m["dosage_form"]) == form:
                return m
        return exact[0]
    if not company:
        for m in same_name:
            if _norm_name(m["strength"]) == strength \
                    and _norm_name(m["dosage_form"]) == form:
                return m
    return None


def apply_import(conn, records):
    """Write validated records. Caller commits. Returns summary counts.
    An existing medicine (see _find_existing_medicine) is reused and
    updated instead of duplicated; the row's stock is added as a batch.
    Stock with no Expiry column becomes a no-expiry OPENING batch."""
    summary = {"medicines_added": 0, "medicines_reused": 0,
               "batches_added": 0, "batches_merged": 0, "units_added": 0}
    company_cache, category_cache = {}, {}
    pool = conn.fetchall(
        "SELECT m.id, m.name, m.strength, m.dosage_form, m.barcode, "
        "co.name AS company_name FROM medicines m "
        "LEFT JOIN companies co ON co.id=m.company_id")

    for rec in records:
        company_id = _master_id(conn, "companies", rec["company"],
                                company_cache)
        category_id = _master_id(conn, "categories", rec["category"],
                                 category_cache)
        match = _find_existing_medicine(pool, rec)
        if match:
            med_id = match["id"]
            summary["medicines_reused"] += 1
            # Refresh provided fields; reactivate if it was removed.
            updates, params = ["active=1", "med_type=?"], [rec["med_type"]]
            for field in ("generic_name", "dosage_form", "barcode", "rack"):
                if field in rec["provided"]:
                    updates.append(f"{field}=?")
                    params.append(rec[field])
                    match[field] = rec[field]
            if "strength" in rec["provided"] and rec["strength"]:
                updates.append("strength=?")
                params.append(rec["strength"])
                match["strength"] = rec["strength"]
            if company_id:
                updates.append("company_id=?")
                params.append(company_id)
                match["company_name"] = rec["company"]
            if category_id:
                updates.append("category_id=?")
                params.append(category_id)
            for field in ("pack_size", "strip_size", "reorder_level"):
                if field in rec["provided"]:
                    updates.append(f"{field}=?")
                    params.append(rec[field])
            conn.execute(
                f"UPDATE medicines SET {', '.join(updates)} WHERE id=?",
                tuple(params) + (med_id,))
        else:
            med_id = conn.insert(
                "INSERT INTO medicines (name, generic_name, strength, "
                "dosage_form, med_type, company_id, category_id, barcode, "
                "rack, pack_size, strip_size, reorder_level, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rec["name"], rec["generic_name"], rec["strength"],
                 rec["dosage_form"], rec["med_type"], company_id, category_id,
                 rec["barcode"], rec["rack"], rec["pack_size"],
                 rec["strip_size"], rec["reorder_level"], now_iso()))
            pool.append({"id": med_id, "name": rec["name"],
                         "strength": rec["strength"],
                         "dosage_form": rec["dosage_form"],
                         "barcode": rec["barcode"],
                         "company_name": rec["company"]})
            summary["medicines_added"] += 1

        if rec["stock_qty"] > 0:
            expiry = rec["expiry_date"] or ""
            batch = conn.fetchone(
                "SELECT id FROM batches WHERE medicine_id=? AND batch_no=? "
                "AND expiry_date=?",
                (med_id, rec["batch_no"], expiry))
            if batch:
                # Prices only overwrite when the file actually has
                # price values; a price-less list must not zero prices
                # already set on the batch.
                sets, params = ["qty_units=qty_units+?"], [rec["stock_qty"]]
                if "purchase_price" in rec["provided"]:
                    sets.append("purchase_price=?")
                    params.append(rec["purchase_price"])
                if "sale_price" in rec["provided"]:
                    sets.append("sale_price=?")
                    params.append(rec["sale_price"])
                conn.execute(
                    f"UPDATE batches SET {', '.join(sets)} WHERE id=?",
                    tuple(params) + (batch["id"],))
                summary["batches_merged"] += 1
            else:
                conn.insert(
                    "INSERT INTO batches (medicine_id, batch_no, expiry_date, "
                    "qty_units, purchase_price, sale_price, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (med_id, rec["batch_no"], expiry,
                     rec["stock_qty"], rec["purchase_price"],
                     rec["sale_price"], now_iso()))
                summary["batches_added"] += 1
            summary["units_added"] += rec["stock_qty"]
    return summary


# Child tables first so foreign keys are respected on SQLite and Postgres.
BUSINESS_TABLES = [
    "return_items", "sale_returns", "sale_items", "sales",
    "purchase_items", "purchases", "customer_payments",
    "supplier_payments", "expenses", "batches", "medicines",
    "customers", "suppliers", "categories", "companies", "import_log",
]


def clear_business_data(conn):
    """Delete all business/demo data. Users and store settings are kept,
    so the demo seed (which runs only when users is empty) never re-runs.
    Caller commits. Returns {table: deleted_count}."""
    counts = {}
    for table in BUSINESS_TABLES:
        row = conn.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
        counts[table] = int(row["n"] or 0)
        conn.execute(f"DELETE FROM {table}")
    return counts


# ======================================================================
# Sales / Purchases Excel import (auto-entry) + templates
#
# Sales columns:     Bill No (optional) | Date | Customer | Medicine |
#                    Qty | Unit | Price | Discount | Paid
# Purchases columns: Bill No (optional) | Date | Supplier | Medicine |
#                    Qty | Purchase Price | Sale Price | Batch | Expiry | Paid
#
# Grouping: rows sharing a Bill No form one bill; without a Bill No,
# (Date + Customer) / (Date + Supplier) is one bill. Discount and Paid
# are BILL totals: enter them once per bill (first row), leave blank on
# the other rows. If the same total is repeated on every row it is
# counted once; different values on different rows are added together.
# Blank Paid on a sale = paid in full; blank Paid on a purchase = 0.
# Blank Date = today. EXAMPLE rows are skipped.
#
# Each bill is its own transaction: a bill that fails (insufficient /
# expired stock, walk-in udhaar, discount over total, paid over
# purchase total) imports nothing, other bills still import, and every
# problem is reported with its spreadsheet row number. A row with an
# unknown medicine (sales) is dropped and reported; the rest of its
# bill still imports.
#
# Duplicate guard: the file hash is stored in import_log when at least
# one bill imports; uploading the identical file again is refused
# unless the user explicitly ticks re-import.
# ======================================================================

SALES_TEMPLATE_HEADERS = ["Bill No (optional)", "Date", "Customer",
                          "Medicine", "Qty", "Unit", "Price", "Discount",
                          "Paid"]
PURCHASES_TEMPLATE_HEADERS = ["Bill No (optional)", "Date", "Supplier",
                              "Medicine", "Qty", "Purchase Price",
                              "Sale Price", "Batch", "Expiry", "Paid"]

_SALES_HEADER_MAP = {
    "bill": "bill", "billno": "bill", "billnumber": "bill",
    "billnooptional": "bill", "invoice": "bill", "invoiceno": "bill",
    "invoicenumber": "bill", "voucher": "bill", "voucherno": "bill",
    "date": "date", "saledate": "date", "billdate": "date",
    "customer": "customer", "customername": "customer", "party": "customer",
    "buyer": "customer", "client": "customer",
    "medicine": "medicine", "medicinename": "medicine", "item": "medicine",
    "itemname": "medicine", "product": "medicine",
    "productname": "medicine", "name": "medicine", "barcode": "medicine",
    "qty": "qty", "quantity": "qty", "qtyunits": "qty", "units": "qty",
    "unit": "unit", "unittype": "unit", "packing": "unit",
    "price": "price", "saleprice": "price", "sellingprice": "price",
    "rate": "price", "unitprice": "price",
    "discount": "discount", "disc": "discount", "less": "discount",
    "paid": "paid", "paidamount": "paid", "cashreceived": "paid",
    "received": "paid", "payment": "paid", "cash": "paid",
}

_PURCHASES_HEADER_MAP = {
    "bill": "bill", "billno": "bill", "billnumber": "bill",
    "billnooptional": "bill", "invoice": "bill", "invoiceno": "bill",
    "invoicenumber": "bill", "voucher": "bill", "voucherno": "bill",
    "date": "date", "purchasedate": "date", "billdate": "date",
    "supplier": "supplier", "suppliername": "supplier",
    "vendor": "supplier", "party": "supplier",
    "medicine": "medicine", "medicinename": "medicine", "item": "medicine",
    "itemname": "medicine", "product": "medicine",
    "productname": "medicine", "name": "medicine", "barcode": "medicine",
    "qty": "qty", "quantity": "qty", "qtyunits": "qty", "units": "qty",
    "purchaseprice": "purchase_price", "costprice": "purchase_price",
    "cost": "purchase_price", "rate": "purchase_price",
    "price": "purchase_price", "unitprice": "purchase_price",
    "buyingprice": "purchase_price",
    "saleprice": "sale_price", "sellingprice": "sale_price",
    "retailprice": "sale_price",
    "batch": "batch_no", "batchno": "batch_no",
    "batchnumber": "batch_no", "lot": "batch_no", "lotno": "batch_no",
    "expiry": "expiry_date", "expirydate": "expiry_date",
    "exp": "expiry_date", "expdate": "expiry_date",
    "paid": "paid", "paidamount": "paid", "payment": "paid",
    "cashpaid": "paid",
}

_UNIT_ALIASES = {
    "": "unit", "unit": "unit", "units": "unit", "tablet": "unit",
    "tablets": "unit", "tab": "unit", "capsule": "unit", "capsules": "unit",
    "pcs": "unit", "piece": "unit", "pieces": "unit", "bottle": "unit",
    "vial": "unit", "each": "unit", "strip": "strip", "strips": "strip",
    "pack": "pack", "packs": "pack", "box": "pack", "carton": "pack",
}

_WALK_IN_NAMES = {"", "walkin", "walk in", "cash", "counter",
                  "walkin customer", "cash customer"}


def _norm_name(value):
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _bill_total(values):
    """Bill-level Discount/Paid from per-row values (see header note):
    blank rows ignored; identical repeated total counts once; different
    values are added. Returns None when every row is blank."""
    present = [money(v) for v in values if v is not None]
    if not present:
        return None
    if len(set(present)) == 1:
        return present[0]
    return money(sum(present))


def _parse_txn_rows(rows, header_map, required, kind_label):
    """Shared row parsing. Returns (records, errors, skipped_example).
    Each record carries row_no plus the mapped raw fields, with date,
    qty and money fields already validated/converted."""
    if not rows:
        return [], [(1, "The file is empty.")], 0
    col_field = {}
    for idx, cell in enumerate(rows[0]):
        field = header_map.get(_norm_header(cell))
        if field and field not in col_field.values():
            col_field[idx] = field
    missing = [f for f in required if f not in col_field.values()]
    if missing:
        pretty = {"medicine": "Medicine", "qty": "Qty",
                  "purchase_price": "Purchase Price"}
        return [], [(1, "Header row not found: the first row must contain "
                        + ", ".join(pretty.get(f, f) for f in missing)
                        + " (use the template).")], 0
    if len(rows) - 1 > MAX_IMPORT_ROWS:
        return [], [(1, f"Too many rows (maximum {MAX_IMPORT_ROWS}).")], 0

    records, errors, skipped = [], [], 0
    for offset, raw in enumerate(rows[1:]):
        row_no = offset + 2
        cells, provided = {}, set()
        for idx, field in col_field.items():
            value = raw[idx] if idx < len(raw) else None
            cells[field] = value
            if value is not None and str(value).strip() != "":
                provided.add(field)
        if not provided:
            continue
        medicine = _text(cells.get("medicine"))
        if medicine.upper().startswith("EXAMPLE"):
            skipped += 1
            continue
        try:
            if not medicine:
                raise ValueError("Medicine is required.")
            qty_num = _parse_number(cells.get("qty"), "Qty")
            if qty_num is None:
                raise ValueError("Qty is required.")
            if qty_num != int(qty_num) or qty_num <= 0:
                raise ValueError("Qty must be a whole number greater than 0.")
            rec = {"row_no": row_no, "medicine": medicine,
                   "qty": int(qty_num),
                   "bill": _text(cells.get("bill")),
                   "date": _parse_date_value(cells.get("date"), "Date")
                   or today_iso()}
            for field, label in (("price", "Price"),
                                 ("discount", "Discount"),
                                 ("paid", "Paid"),
                                 ("purchase_price", "Purchase Price"),
                                 ("sale_price", "Sale Price")):
                if field in col_field.values():
                    num = _parse_number(cells.get(field), label)
                    if num is not None and num < 0:
                        raise ValueError(f"{label} cannot be negative.")
                    rec[field] = money(num) if num is not None else None
            records.append(rec)
            rec["_cells"] = cells
        except ValueError as e:
            errors.append((row_no, str(e)))
    if not records and not errors:
        errors.append((1, f"No {kind_label} rows found in the file "
                          "(EXAMPLE rows are skipped)."))
    return records, errors, skipped


def _group_bills(records, party_of):
    """Group records into bills in first-appearance order.
    party_of(rec) -> party display name (customer/supplier)."""
    bills, index = [], {}
    for rec in records:
        if rec["bill"]:
            key = ("bill", _norm_name(rec["bill"]))
        else:
            key = ("auto", rec["date"], _norm_name(party_of(rec)))
        if key not in index:
            index[key] = {"key": key, "bill_no": rec["bill"],
                          "date": rec["date"], "party": party_of(rec),
                          "rows": []}
            bills.append(index[key])
        index[key]["rows"].append(rec)
    return bills


def _check_bill_consistency(bill, party_of, party_label):
    """Rows of one Bill No must agree on date and party."""
    for rec in bill["rows"]:
        if rec["date"] != bill["date"]:
            raise SaleError(
                f"Bill {bill['bill_no']} has different dates "
                f"({bill['date']} and {rec['date']}). Use one date per "
                "bill, or different Bill Nos.")
        if _norm_name(party_of(rec)) != _norm_name(bill["party"]):
            raise SaleError(
                f"Bill {bill['bill_no']} has different {party_label}s "
                f"('{bill['party']}' and '{party_of(rec)}'). Use one "
                f"{party_label} per bill, or different Bill Nos.")


def _match_medicine(conn, name, active_only=True):
    """Exact name (or name + strength) or barcode, case-insensitive.
    Returns medicine row, or raises SaleError (unknown / ambiguous)."""
    wanted = _norm_name(name)
    rows = conn.fetchall(
        "SELECT * FROM medicines" + (" WHERE active=1" if active_only else ""))
    by_barcode = [m for m in rows
                  if (m["barcode"] or "").strip() and
                  (m["barcode"] or "").strip() == str(name).strip()]
    if len(by_barcode) == 1:
        return by_barcode[0]
    if len(by_barcode) > 1:
        names = ", ".join(sorted({m["name"] for m in by_barcode}))
        raise SaleError(
            f"Barcode '{name}' is used by more than one medicine "
            f"({names}). Write the medicine name instead.")
    matches = [m for m in rows
               if _norm_name(m["name"]) == wanted
               or _norm_name(f"{m['name']} {m['strength'] or ''}") == wanted]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise SaleError(
            f"Medicine '{name}' matches {len(matches)} medicines in the "
            "system (same name, different strength/company). Write the "
            "name with strength, or use its barcode.")
    raise SaleError(
        f"Medicine '{name}' not found. Add it first (Medicines page or "
        "Medicines import) — sales import never creates medicines.")


def _get_or_create_party(conn, table, name):
    """Case-insensitive match; create if new, reactivate if removed.
    Returns (id, created_bool)."""
    wanted = _norm_name(name)
    for row in conn.fetchall(f"SELECT * FROM {table}"):
        if _norm_name(row["name"]) == wanted:
            if not row["active"]:
                conn.execute(f"UPDATE {table} SET active=1 WHERE id=?",
                             (row["id"],))
            return row["id"], False
    party_id = conn.insert(
        f"INSERT INTO {table} (name, opening_balance, created_at) "
        "VALUES (?,?,?)", (str(name).strip(), 0, now_iso()))
    return party_id, True


def _duplicate_report(conn, kind, file_hash):
    if not file_hash:
        return None
    return conn.fetchone(
        "SELECT * FROM import_log WHERE kind=? AND file_hash=? "
        "ORDER BY id DESC LIMIT 1", (kind, file_hash))


def _finish_import(conn, kind, filename, file_hash, created_by, report):
    report["errors"].sort(key=lambda e: e[0])
    report["rows_failed"] = len({row for row, _ in report["errors"]})
    if file_hash and report["bills_created"] > 0:
        conn.execute(
            "INSERT INTO import_log (kind, file_hash, filename, "
            "imported_by, imported_at, bills_created, rows_ok) "
            "VALUES (?,?,?,?,?,?,?)",
            (kind, file_hash, filename or "", created_by, now_iso(),
             report["bills_created"], report["rows_ok"]))
        conn.commit()
    return report


def _new_report():
    return {"bills_created": 0, "rows_ok": 0, "rows_failed": 0,
            "errors": [], "invoices": [], "created_parties": [],
            "created_medicines": [], "skipped_example": 0,
            "duplicate": None}


def _duplicate_result(previous, filename):
    report = _new_report()
    report["duplicate"] = {
        "filename": previous["filename"] or filename or "",
        "imported_at": str(previous["imported_at"])[:16],
        "imported_by": previous["imported_by"] or "",
        "bills_created": int(previous["bills_created"] or 0),
    }
    return report


def import_sales_file(conn, filename, data, created_by="",
                      allow_duplicate=False):
    """Import a sales .xlsx/.csv. Commits per bill; see header note."""
    file_hash = hashlib.sha256(data or b"").hexdigest()
    previous = _duplicate_report(conn, "sales", file_hash)
    if previous and not allow_duplicate:
        return _duplicate_result(previous, filename)
    rows = read_upload(filename, data, sheet_names=("sales",))
    records, errors, skipped = _parse_txn_rows(
        rows, _SALES_HEADER_MAP, ("medicine", "qty"), "sale")
    report = _new_report()
    report["errors"].extend(errors)
    report["skipped_example"] = skipped

    def party_of(rec):
        return _text(rec["_cells"].get("customer"))

    for bill in _group_bills(records, party_of):
        try:
            _check_bill_consistency(bill, party_of, "customer")
            items, ok_rows = [], []
            for rec in bill["rows"]:
                try:
                    med = _match_medicine(conn, rec["medicine"])
                    unit = _UNIT_ALIASES.get(
                        _norm_name(rec["_cells"].get("unit")))
                    if unit is None:
                        raise SaleError(
                            f"Unit '{_text(rec['_cells'].get('unit'))}' is "
                            "not understood. Use tablet, strip or pack.")
                except SaleError as e:
                    report["errors"].append((rec["row_no"], str(e)))
                    continue
                item = {"medicine_id": med["id"], "qty": rec["qty"],
                        "unit": unit}
                if rec.get("price") is not None:
                    item["unit_price"] = rec["price"]
                items.append(item)
                ok_rows.append(rec)
            if not items:
                continue
            customer_name = bill["party"]
            customer_id, created = None, False
            if _norm_name(customer_name) not in _WALK_IN_NAMES:
                customer_id, created = _get_or_create_party(
                    conn, "customers", customer_name)
            discount = _bill_total([r.get("discount") for r in bill["rows"]])
            paid = _bill_total([r.get("paid") for r in bill["rows"]])
            sale_id = create_sale(
                conn, items, customer_id=customer_id,
                discount_type="amount", discount_value=discount or 0,
                paid=paid, created_by=created_by, sale_date=bill["date"])
            invoice = conn.fetchone(
                "SELECT invoice_no FROM sales WHERE id=?", (sale_id,))
            conn.commit()
            report["bills_created"] += 1
            report["rows_ok"] += len(ok_rows)
            report["invoices"].append(invoice["invoice_no"])
            if created:
                report["created_parties"].append(customer_name.strip())
        except SaleError as e:
            conn.rollback()
            for rec in bill["rows"]:
                report["errors"].append(
                    (rec["row_no"], f"Bill not imported: {e}"))
    return _finish_import(conn, "sales", filename, file_hash,
                          created_by, report)


def import_purchases_file(conn, filename, data, created_by="",
                          allow_duplicate=False):
    """Import a purchases .xlsx/.csv. Commits per bill; see header note.
    New suppliers/medicines are created (medicine defaults: Medical,
    Tablet, pack/strip 1). Paid is recorded on the purchase, which is
    the supplier-ledger credit (never double-counted as a payment)."""
    file_hash = hashlib.sha256(data or b"").hexdigest()
    previous = _duplicate_report(conn, "purchases", file_hash)
    if previous and not allow_duplicate:
        return _duplicate_result(previous, filename)
    rows = read_upload(filename, data, sheet_names=("purchases",))
    records, errors, skipped = _parse_txn_rows(
        rows, _PURCHASES_HEADER_MAP, ("medicine", "qty", "purchase_price"),
        "purchase")
    report = _new_report()
    report["errors"].extend(errors)
    report["skipped_example"] = skipped

    def party_of(rec):
        return _text(rec["_cells"].get("supplier"))

    for bill in _group_bills(records, party_of):
        try:
            _check_bill_consistency(bill, party_of, "supplier")
            if not bill["party"].strip():
                raise SaleError("Supplier is required for every purchase.")
            items, ok_rows = [], []
            created_meds = []
            for rec in bill["rows"]:
                try:
                    if rec.get("purchase_price") is None:
                        raise SaleError("Purchase Price is required.")
                    expiry = _parse_date_value(
                        rec["_cells"].get("expiry_date"), "Expiry")
                    if not expiry:
                        raise SaleError(
                            "Expiry is required for purchased stock.")
                    try:
                        med = _match_medicine(conn, rec["medicine"],
                                              active_only=False)
                    except SaleError as e:
                        if "matches" in str(e) or "more than one" in str(e):
                            raise
                        med_id = conn.insert(
                            "INSERT INTO medicines (name, dosage_form, "
                            "med_type, pack_size, strip_size, "
                            "reorder_level, created_at) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (rec["medicine"].strip(), "Tablet", "Medical",
                             1, 1, 20, now_iso()))
                        med = {"id": med_id}
                        created_meds.append(rec["medicine"].strip())
                    sale_price = rec.get("sale_price")
                    if sale_price is None:
                        latest = conn.fetchone(
                            "SELECT sale_price FROM batches "
                            "WHERE medicine_id=? ORDER BY id DESC LIMIT 1",
                            (med["id"],))
                        sale_price = (money(latest["sale_price"])
                                      if latest else rec["purchase_price"])
                except SaleError as e:
                    report["errors"].append((rec["row_no"], str(e)))
                    continue
                except ValueError as e:
                    report["errors"].append((rec["row_no"], str(e)))
                    continue
                items.append({
                    "medicine_id": med["id"],
                    "batch_no": _text(rec["_cells"].get("batch_no"))
                    or "IMP-" + bill["date"].replace("-", ""),
                    "expiry_date": expiry, "qty_units": rec["qty"],
                    "purchase_price": rec["purchase_price"],
                    "sale_price": sale_price})
                ok_rows.append(rec)
            if not items:
                conn.rollback()
                continue
            supplier_id, created = _get_or_create_party(
                conn, "suppliers", bill["party"])
            paid = _bill_total([r.get("paid") for r in bill["rows"]])
            purchase_id = create_purchase(
                conn, supplier_id, bill["date"], items, paid=paid or 0,
                notes="Imported from Excel", created_by=created_by)
            invoice = conn.fetchone(
                "SELECT invoice_no FROM purchases WHERE id=?",
                (purchase_id,))
            conn.commit()
            report["bills_created"] += 1
            report["rows_ok"] += len(ok_rows)
            report["invoices"].append(invoice["invoice_no"])
            report["created_medicines"].extend(created_meds)
            if created:
                report["created_parties"].append(bill["party"].strip())
        except SaleError as e:
            conn.rollback()
            for rec in bill["rows"]:
                report["errors"].append(
                    (rec["row_no"], f"Bill not imported: {e}"))
    return _finish_import(conn, "purchases", filename, file_hash,
                          created_by, report)


# ---- downloadable .xlsx templates (generated with openpyxl) ----

def _template_workbook(sheet_title, headers, example_rows, instructions,
                       widths):
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_title
    fill = PatternFill("solid", fgColor="0E7C7B")
    font = Font(bold=True, color="FFFFFF")
    ws.append(headers)
    for cell in ws[1]:
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal="center", vertical="center",
                                   wrap_text=True)
    ws.row_dimensions[1].height = 30
    for row in example_rows:
        ws.append(row)
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = width
    ws.freeze_panes = "A2"
    info = wb.create_sheet("Instructions")
    info.column_dimensions["A"].width = 110
    for line in instructions:
        info.append([line])
    for row in info.iter_rows():
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if str(cell.value or "").startswith("HOW"):
                cell.font = Font(bold=True, size=14, color="0B2A4A")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def sales_template_xlsx():
    return _template_workbook(
        "Sales", SALES_TEMPLATE_HEADERS,
        [["EXAMPLE-1", "2026-12-26", "Ali Raza", "EXAMPLE - Panadol Extra",
          2, "strip", 70, 10, 200],
         ["EXAMPLE-1", "2026-12-26", "Ali Raza", "EXAMPLE - Brufen 400mg",
          10, "tablet", 8, None, None]],
        ["HOW TO USE — Sales Import (First Aid Medical And Vet Store)",
         "",
         "1. Fill one row per medicine sold. Rows with the same Bill No "
         "become ONE bill. If you leave Bill No blank, all rows with the "
         "same Date + Customer become one bill (so use Bill No to "
         "separate two bills of the same customer on the same day).",
         "2. Date: YYYY-MM-DD (blank = today). Customer: blank or "
         "'Walk-in' = walk-in customer; a new customer name is created "
         "automatically and udhaar is recorded on it.",
         "3. Medicine: exact medicine name (with strength if needed) or "
         "barcode. The medicine must already exist in the software — "
         "unknown medicines are reported as row errors, never created.",
         "4. Qty + Unit: Unit is tablet, strip or pack (blank = tablet). "
         "Price is the price for that unit (e.g. Qty 2, Unit strip, "
         "Price 70 = Rs 140). Blank Price = the medicine's normal sale "
         "price. Stock is deducted earliest-expiry first (FEFO); "
         "expired stock cannot be sold.",
         "5. Discount and Paid are BILL totals: write them once per bill "
         "(first row), leave blank on the other rows. Blank Paid = paid "
         "in full. Paid less than the bill total = udhaar (customer "
         "name required).",
         "6. Rows starting with EXAMPLE are skipped automatically — "
         "delete or replace the example rows with your real sales.",
         "7. If one bill has a problem (e.g. not enough stock), only "
         "that bill is skipped; other bills import and every problem is "
         "listed with its row number. Uploading the exact same file "
         "again is blocked unless you tick the re-import box."],
        [16, 13, 20, 30, 8, 10, 11, 11, 11])


def purchases_template_xlsx():
    return _template_workbook(
        "Purchases", PURCHASES_TEMPLATE_HEADERS,
        [["EXAMPLE-1", "2026-12-26", "ABC Pharma Distributor",
          "EXAMPLE - Panadol Extra", 1000, 2.80, 3.50, "B-001",
          "2027-06-30", 2000],
         ["EXAMPLE-1", "2026-12-26", "ABC Pharma Distributor",
          "EXAMPLE - Brufen 400mg", 500, 6.00, 8.00, "B-002",
          "2027-03-31", None]],
        ["HOW TO USE — Purchases Import (First Aid Medical And Vet Store)",
         "",
         "1. Fill one row per medicine purchased. Rows with the same "
         "Bill No become ONE purchase bill. If you leave Bill No blank, "
         "all rows with the same Date + Supplier become one bill.",
         "2. Date: YYYY-MM-DD (blank = today). Supplier: a new supplier "
         "name is created automatically; the unpaid balance goes on the "
         "supplier ledger.",
         "3. Medicine: exact name or barcode. A new medicine name is "
         "created automatically (type Medical — change it later on the "
         "Medicines page if it is a Vet medicine).",
         "4. Qty is in smallest units (tablets, or bottles/vials). "
         "Purchase Price and Sale Price are per smallest unit. Blank "
         "Sale Price = the medicine's existing sale price (or the "
         "purchase price for a new medicine).",
         "5. Batch and Expiry: Expiry (YYYY-MM-DD) is required so stock "
         "and expiry alerts stay correct. Blank Batch is saved as "
         "IMP-YYYYMMDD.",
         "6. Paid is the BILL total paid to the supplier: write it once "
         "per bill (first row), leave blank on the other rows. Blank "
         "Paid = nothing paid yet (full amount on supplier udhaar).",
         "7. Rows starting with EXAMPLE are skipped automatically — "
         "delete or replace the example rows with your real purchases.",
         "8. If one bill has a problem, only that bill is skipped; "
         "other bills import and every problem is listed with its row "
         "number. Uploading the exact same file again is blocked "
         "unless you tick the re-import box."],
        [16, 13, 26, 30, 9, 15, 12, 12, 13, 11])
