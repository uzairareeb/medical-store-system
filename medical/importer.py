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
import io
import re

from medical.core import money, now_iso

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
    "purchaseprice": "purchase_price",
    "purchasepriceperunit": "purchase_price",
    "purchasepriceperunitrs": "purchase_price",
    "saleprice": "sale_price", "salepriceperunit": "sale_price",
    "salepriceperunitrs": "sale_price",
}


def _norm_header(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower()
                  .rstrip("*").strip())


def read_upload(filename, data):
    """Return rows (list of lists, header first). Raises ValueError."""
    if not data:
        raise ValueError("The uploaded file is empty.")
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError("File is too large (maximum 5 MB).")
    name = (filename or "").lower()
    if name.endswith(".xlsx"):
        return _read_xlsx(data)
    if name.endswith(".csv"):
        return _read_csv(data)
    raise ValueError("Only .xlsx and .csv files are accepted.")


def _read_xlsx(data):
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
        sheet = None
        for ws in wb.worksheets:
            if ws.title.strip().lower() == "medicines":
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


def _parse_expiry(value):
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
        raise ValueError("Expiry must be a valid date.")
    s = str(value).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d.%m.%Y"):
        try:
            return _dt.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"Expiry must be a valid date (got '{value}'). "
                     "Use YYYY-MM-DD.")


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
                raise ValueError(
                    "Expiry is required when Stock Qty is greater than 0.")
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


def apply_import(conn, records):
    """Write validated records. Caller commits. Returns summary counts.
    Existing medicine (same name+strength+company) is reused and the row's
    stock is added as a batch instead of duplicating the medicine."""
    summary = {"medicines_added": 0, "medicines_reused": 0,
               "batches_added": 0, "batches_merged": 0, "units_added": 0}
    company_cache, category_cache = {}, {}
    existing = {}
    for m in conn.fetchall(
            "SELECT m.id, m.name, m.strength, co.name AS company_name "
            "FROM medicines m LEFT JOIN companies co ON co.id=m.company_id"):
        key = (m["name"].strip().lower(),
               (m["strength"] or "").strip().lower(),
               (m["company_name"] or "").strip().lower())
        existing.setdefault(key, m["id"])

    for rec in records:
        company_id = _master_id(conn, "companies", rec["company"],
                                company_cache)
        category_id = _master_id(conn, "categories", rec["category"],
                                 category_cache)
        key = (rec["name"].lower(), rec["strength"].lower(),
               rec["company"].lower())
        med_id = existing.get(key)
        if med_id:
            summary["medicines_reused"] += 1
            # Refresh provided fields; reactivate if it was removed.
            updates, params = ["active=1", "med_type=?"], [rec["med_type"]]
            for field in ("generic_name", "dosage_form", "barcode", "rack"):
                if field in rec["provided"]:
                    updates.append(f"{field}=?")
                    params.append(rec[field])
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
            existing[key] = med_id
            summary["medicines_added"] += 1

        if rec["stock_qty"] > 0:
            batch = conn.fetchone(
                "SELECT id FROM batches WHERE medicine_id=? AND batch_no=? "
                "AND expiry_date=?",
                (med_id, rec["batch_no"], rec["expiry_date"]))
            if batch:
                conn.execute(
                    "UPDATE batches SET qty_units=qty_units+?, "
                    "purchase_price=?, sale_price=? WHERE id=?",
                    (rec["stock_qty"], rec["purchase_price"],
                     rec["sale_price"], batch["id"]))
                summary["batches_merged"] += 1
            else:
                conn.insert(
                    "INSERT INTO batches (medicine_id, batch_no, expiry_date, "
                    "qty_units, purchase_price, sale_price, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (med_id, rec["batch_no"], rec["expiry_date"],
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
    "customers", "suppliers", "categories", "companies",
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
