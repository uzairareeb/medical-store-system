"""Demo seed data. Runs only when the users table is empty (first run).
All data below is DEMO data — replace with real store data via the UI."""
import datetime as _dt

from werkzeug.security import generate_password_hash

from medical.core import money, now_iso, today


def _d(days):
    return (today() + _dt.timedelta(days=days)).isoformat()


# name, generic, strength, form, company, category, barcode, rack,
# pack_size, strip_size, reorder, batches[(batch_no, expiry_days, qty, pp, sp)]
MEDICINES = [
    ("Panadol Extra", "Paracetamol + Caffeine", "500mg", "Tablet", "GSK",
     "Pain Relief", "8964000100011", "A-1", 100, 10, 100,
     [("PX-2401", 420, 850, 2.60, 3.50), ("PX-2311", 25, 120, 2.40, 3.50)]),
    ("Brufen", "Ibuprofen", "400mg", "Tablet", "Abbott",
     "Pain Relief", "8964000100028", "A-1", 30, 10, 60,
     [("BR-881", 380, 240, 6.20, 8.00)]),
    ("Augmentin", "Amoxicillin + Clavulanate", "625mg", "Tablet", "GSK",
     "Antibiotic", "8964000100035", "B-2", 6, 6, 24,
     [("AU-552", 300, 72, 58.00, 72.00)]),
    ("Flagyl", "Metronidazole", "400mg", "Tablet", "Sanofi",
     "Antibiotic", "8964000100042", "B-2", 50, 10, 50,
     [("FL-310", 500, 400, 3.10, 4.50)]),
    ("Risek", "Omeprazole", "20mg", "Capsule", "Getz Pharma",
     "Stomach", "8964000100059", "C-1", 14, 7, 28,
     [("RI-771", 260, 98, 14.50, 19.00)]),
    ("Arinac", "Ibuprofen + Pseudoephedrine", "200mg", "Tablet", "Abbott",
     "Cold & Flu", "8964000100066", "A-2", 100, 10, 80,
     [("AR-209", 340, 560, 3.80, 5.00), ("AR-187", -12, 40, 3.50, 5.00)]),
    ("Calpol", "Paracetamol", "120mg/5ml", "Syrup", "GSK",
     "Children", "8964000100073", "D-1", 1, 1, 20,
     [("CA-640", 450, 46, 78.00, 95.00)]),
    ("Disprin", "Aspirin", "300mg", "Tablet", "Reckitt",
     "Pain Relief", "8964000100080", "A-1", 100, 10, 100,
     [("DI-118", 600, 900, 1.10, 1.80)]),
    ("Hydryllin", "Diphenhydramine + Ammonium Chloride", "120ml", "Syrup",
     "Searle", "Cold & Flu", "8964000100097", "D-2", 1, 1, 15,
     [("HY-430", 280, 32, 92.00, 115.00)]),
    ("Surbex-Z", "Multivitamin + Zinc", "", "Tablet", "Abbott",
     "Vitamins", "8964000100103", "E-1", 30, 10, 30,
     [("SZ-905", 520, 18, 16.00, 21.00)]),  # low stock demo
    ("Cataflam", "Diclofenac Potassium", "50mg", "Tablet", "Novartis",
     "Pain Relief", "8964000100110", "A-3", 20, 10, 40,
     [("CT-264", 390, 160, 9.40, 12.50)]),
    ("Velosef", "Cephradine", "500mg", "Capsule", "GSK",
     "Antibiotic", "8964000100127", "B-1", 12, 6, 24,
     [("VE-733", 210, 60, 34.00, 43.00)]),
    ("Gravinate", "Dimenhydrinate", "50mg", "Tablet", "Searle",
     "Stomach", "8964000100134", "C-2", 100, 10, 50,
     [("GR-156", 470, 620, 1.90, 2.80)]),
    ("Rigix", "Cetirizine", "10mg", "Tablet", "AGP",
     "Allergy", "8964000100141", "A-4", 20, 10, 40,
     [("RG-348", 75, 140, 4.60, 6.50)]),  # near-expiry (≤90d) demo
    ("ORS Sachet", "Oral Rehydration Salts", "20.5g", "Sachet", "Sami Pharmaceuticals",
     "Stomach", "8964000100158", "C-3", 1, 1, 50,
     [("OR-592", 700, 210, 18.00, 25.00)]),
]

SUPPLIERS = [
    ("Medline Distributors", "0300-1234567", "Main Bazaar, Bahawalpur", 0),
    ("Shifa Pharma Traders", "0321-7654321", "Model Town, Bahawalpur", 0),
    ("CureMed Supply Co.", "0333-5550199", "Industrial Estate", 12500),
]

CUSTOMERS = [
    ("Muhammad Aslam", "0301-1112233", "Chak 12/BC", 0),
    ("Fatima Bibi", "0322-4445566", "Satellite Town", 0),
    ("Haji Ramzan", "0300-9998877", "Basti Allahabad", 0),
    ("Shabana Akhtar", "0345-2223344", "Model Town A", 0),
]


def seed_demo(conn):
    if conn.fetchone("SELECT id FROM users LIMIT 1"):
        return
    now = now_iso()
    conn.execute(
        "INSERT INTO users (username, password_hash, role, created_at) VALUES (?,?,?,?)",
        ("admin", generate_password_hash("admin123"), "admin", now))
    conn.execute(
        "INSERT INTO users (username, password_hash, role, created_at) VALUES (?,?,?,?)",
        ("cashier", generate_password_hash("cashier123"), "cashier", now))
    conn.execute(
        "INSERT INTO settings (store_name, address, phone, receipt_footer, "
        "near_expiry_days) VALUES (?,?,?,?,?)",
        ("City Medical Store", "Main Road, Bahawalpur", "0300-0000000",
         "Thank you for your visit. Get well soon!", 90))

    company_ids, category_ids, med_ids = {}, {}, {}
    for (name, generic, strength, form, company, category, barcode, rack,
         pack, strip, reorder, batches) in MEDICINES:
        if company not in company_ids:
            company_ids[company] = conn.insert(
                "INSERT INTO companies (name) VALUES (?)", (company,))
        if category not in category_ids:
            category_ids[category] = conn.insert(
                "INSERT INTO categories (name) VALUES (?)", (category,))
        mid = conn.insert(
            "INSERT INTO medicines (name, generic_name, strength, dosage_form, "
            "company_id, category_id, barcode, rack, pack_size, strip_size, "
            "reorder_level, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, generic, strength, form, company_ids[company],
             category_ids[category], barcode, rack, pack, strip, reorder, now))
        med_ids[name] = mid
        for batch_no, exp_days, qty, pp, sp in batches:
            conn.execute(
                "INSERT INTO batches (medicine_id, batch_no, expiry_date, qty_units, "
                "purchase_price, sale_price, created_at) VALUES (?,?,?,?,?,?,?)",
                (mid, batch_no, _d(exp_days), qty, pp, sp, now))

    supplier_ids = []
    for name, phone, address, opening in SUPPLIERS:
        supplier_ids.append(conn.insert(
            "INSERT INTO suppliers (name, phone, address, opening_balance, created_at) "
            "VALUES (?,?,?,?,?)", (name, phone, address, opening, now)))
    customer_ids = []
    for name, phone, address, opening in CUSTOMERS:
        customer_ids.append(conn.insert(
            "INSERT INTO customers (name, phone, address, opening_balance, created_at) "
            "VALUES (?,?,?,?,?)", (name, phone, address, opening, now)))

    # Demo purchases (stock above already reflects them; recorded for ledger/reports)
    _demo_purchase(conn, supplier_ids[0], _d(-6),
                   [(med_ids["Panadol Extra"], "PX-2401", _d(420), 1000, 2.60, 3.50),
                    (med_ids["Augmentin"], "AU-552", _d(300), 72, 58.00, 72.00)],
                   paid_ratio=0.6)
    _demo_purchase(conn, supplier_ids[1], _d(-3),
                   [(med_ids["Risek"], "RI-771", _d(260), 98, 14.50, 19.00),
                    (med_ids["Calpol"], "CA-640", _d(450), 48, 78.00, 95.00)],
                   paid_ratio=1.0)

    # Demo sales over the last few days (batch qty above is post-sale stock)
    _demo_sale(conn, _d(0), None, [(med_ids["Panadol Extra"], 20, 3.50, 2.40),
                                   (med_ids["ORS Sachet"], 2, 25.00, 18.00)])
    _demo_sale(conn, _d(0), customer_ids[0],
               [(med_ids["Augmentin"], 6, 72.00, 58.00),
                (med_ids["Risek"], 7, 19.00, 14.50)], paid=300)  # udhaar demo
    _demo_sale(conn, _d(-1), None, [(med_ids["Arinac"], 10, 5.00, 3.80),
                                    (med_ids["Hydryllin"], 1, 115.00, 92.00)])
    _demo_sale(conn, _d(-2), customer_ids[1],
               [(med_ids["Calpol"], 1, 95.00, 78.00),
                (med_ids["Flagyl"], 20, 4.50, 3.10)])
    _demo_sale(conn, _d(-4), None, [(med_ids["Brufen"], 10, 8.00, 6.20),
                                    (med_ids["Surbex-Z"], 10, 21.00, 16.00)])

    for days, category, amount, desc in [
            (-1, "Utilities", 8500, "Electricity bill (demo)"),
            (-5, "Rent", 45000, "Shop rent (demo)"),
            (-2, "Other", 1200, "Packing bags & stationery (demo)")]:
        conn.execute(
            "INSERT INTO expenses (expense_date, category, amount, description, "
            "created_by, created_at) VALUES (?,?,?,?,?,?)",
            (_d(days), category, amount, desc, "admin", now))


def _demo_purchase(conn, supplier_id, date, items, paid_ratio):
    total = money(sum(q * pp for _m, _b, _e, q, pp, _s in items))
    pid = conn.insert(
        "INSERT INTO purchases (supplier_id, purchase_date, total, paid, notes, "
        "created_by, created_at) VALUES (?,?,?,?,?,?,?)",
        (supplier_id, date, total, money(total * paid_ratio),
         "Demo purchase", "admin", now_iso()))
    conn.execute("UPDATE purchases SET invoice_no=? WHERE id=?",
                 ("PUR-{}-{:04d}".format(date.replace("-", ""), pid), pid))
    for mid, batch_no, expiry, qty, pp, sp in items:
        batch = conn.fetchone(
            "SELECT id FROM batches WHERE medicine_id=? AND batch_no=?", (mid, batch_no))
        conn.execute(
            "INSERT INTO purchase_items (purchase_id, medicine_id, batch_id, batch_no, "
            "expiry_date, qty_units, purchase_price, sale_price, line_total) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, mid, batch["id"] if batch else None, batch_no, expiry, qty, pp, sp,
             money(qty * pp)))


def _demo_sale(conn, date, customer_id, items, paid=None):
    subtotal = money(sum(q * sp for _m, q, sp, _p in items))
    cogs = money(sum(q * pp for _m, q, _s, pp in items))
    paid = subtotal if paid is None else money(paid)
    sid = conn.insert(
        "INSERT INTO sales (customer_id, sale_date, subtotal, discount_type, "
        "discount_value, discount_amount, total, paid, due, cogs, created_by, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (customer_id, date, subtotal, "amount", 0, 0, subtotal, paid,
         money(subtotal - paid), cogs, "admin", now_iso()))
    conn.execute("UPDATE sales SET invoice_no=? WHERE id=?",
                 ("INV-{}-{:04d}".format(date.replace("-", ""), sid), sid))
    for mid, qty, sp, pp in items:
        batch = conn.fetchone(
            "SELECT id FROM batches WHERE medicine_id=? AND expiry_date>=? "
            "ORDER BY expiry_date ASC LIMIT 1", (mid, _d(0)))
        conn.execute(
            "INSERT INTO sale_items (sale_id, medicine_id, batch_id, qty_units, "
            "unit_label, unit_qty, sale_price, line_total, cogs) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, mid, batch["id"], qty, "unit", qty, sp, money(qty * sp),
             money(qty * pp)))
