import csv
import datetime as dt
import io
import os
import tempfile
import unittest

_tmp = tempfile.mkdtemp()
os.environ["MEDICAL_DB"] = os.path.join(_tmp, "test.db")
os.environ.pop("DATABASE_URL", None)

from app import create_app  # noqa: E402
from medical.core import (SaleError, create_purchase, create_return,  # noqa: E402
                          create_sale, customer_balance, money, now_iso,
                          sales_profit, supplier_balance, today)
from medical.db import get_conn, init_db  # noqa: E402
from medical.importer import TEMPLATE_HEADERS  # noqa: E402

app = create_app(seed=True)


def d(days):
    return (today() + dt.timedelta(days=days)).isoformat()


class Base(unittest.TestCase):
    def setUp(self):
        self.c = get_conn()

    def tearDown(self):
        self.c.rollback()
        self.c.close()

    def medicine(self, name, pack=100, strip=10):
        return self.c.insert(
            "INSERT INTO medicines (name, pack_size, strip_size, reorder_level, "
            "created_at) VALUES (?,?,?,?,?)", (name, pack, strip, 5, now_iso()))

    def batch(self, med_id, batch_no, expiry_days, qty, pp, sp):
        return self.c.insert(
            "INSERT INTO batches (medicine_id, batch_no, expiry_date, qty_units, "
            "purchase_price, sale_price, created_at) VALUES (?,?,?,?,?,?,?)",
            (med_id, batch_no, d(expiry_days), qty, pp, sp, now_iso()))

    def qty(self, batch_id):
        return self.c.fetchone("SELECT qty_units FROM batches WHERE id=?",
                               (batch_id,))["qty_units"]


class TestSales(Base):
    def test_fefo_allocation_order(self):
        med = self.medicine("FEFO Med")
        late = self.batch(med, "LATE", 300, 5, 10, 15)
        early = self.batch(med, "EARLY", 30, 5, 10, 15)
        sale_id = create_sale(self.c, [{"medicine_id": med, "qty": 7, "unit": "unit"}])
        self.c.commit()
        self.assertEqual(self.qty(early), 0)
        self.assertEqual(self.qty(late), 3)
        items = self.c.fetchall(
            "SELECT batch_id, qty_units FROM sale_items WHERE sale_id=? ORDER BY id",
            (sale_id,))
        self.assertEqual([(i["batch_id"], i["qty_units"]) for i in items],
                         [(early, 5), (late, 2)])

    def test_expired_batch_blocked(self):
        med = self.medicine("Expired Med")
        expired = self.batch(med, "EXP", -5, 10, 10, 15)
        self.c.commit()
        with self.assertRaises(SaleError):
            create_sale(self.c, [{"medicine_id": med, "qty": 1, "unit": "unit"}])
        self.c.rollback()
        self.assertEqual(self.qty(expired), 10)

    def test_insufficient_stock_blocked(self):
        med = self.medicine("Low Med")
        b = self.batch(med, "B1", 200, 3, 10, 15)
        self.c.commit()
        with self.assertRaises(SaleError):
            create_sale(self.c, [{"medicine_id": med, "qty": 4, "unit": "unit"}])
        self.c.rollback()
        self.assertEqual(self.qty(b), 3)

    def test_walkin_udhaar_rejected_customer_udhaar_recorded(self):
        med = self.medicine("Udhaar Med")
        self.batch(med, "B1", 200, 50, 10, 20)  # 5 units = Rs 100
        self.c.commit()
        with self.assertRaises(SaleError):
            create_sale(self.c, [{"medicine_id": med, "qty": 5, "unit": "unit"}],
                        paid=40)
        self.c.rollback()
        cust = self.c.insert(
            "INSERT INTO customers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Test Customer", 0, now_iso()))
        create_sale(self.c, [{"medicine_id": med, "qty": 5, "unit": "unit"}],
                    customer_id=cust, paid=40)
        self.c.commit()
        self.assertEqual(customer_balance(self.c, cust), 60.00)

    def test_strip_and_pack_conversion_and_discount(self):
        med = self.medicine("Convert Med", pack=100, strip=10)
        b = self.batch(med, "B1", 200, 200, 2, 3)
        sale_id = create_sale(
            self.c, [{"medicine_id": med, "qty": 2, "unit": "strip"}],  # 20 units
            discount_type="percent", discount_value=10, paid=54)
        self.c.commit()
        self.assertEqual(self.qty(b), 180)
        sale = self.c.fetchone("SELECT * FROM sales WHERE id=?", (sale_id,))
        self.assertEqual(money(sale["subtotal"]), 60.00)
        self.assertEqual(money(sale["discount_amount"]), 6.00)
        self.assertEqual(money(sale["total"]), 54.00)


class TestPurchaseAndReturn(Base):
    def test_purchase_increases_stock_and_supplier_balance(self):
        med = self.medicine("Purchase Med")
        sup = self.c.insert(
            "INSERT INTO suppliers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Test Supplier", 1000, now_iso()))
        create_purchase(self.c, sup, d(0), [{
            "medicine_id": med, "batch_no": "P1", "expiry_date": d(365),
            "qty_units": 100, "purchase_price": 5, "sale_price": 8}], paid=200)
        self.c.commit()
        batch = self.c.fetchone(
            "SELECT qty_units FROM batches WHERE medicine_id=? AND batch_no='P1'",
            (med,))
        self.assertEqual(batch["qty_units"], 100)
        # opening 1000 + (500 total - 200 paid)
        self.assertEqual(supplier_balance(self.c, sup), 1300.00)

    def test_return_restocks_and_adjusts_balance(self):
        med = self.medicine("Return Med")
        b = self.batch(med, "B1", 200, 50, 10, 20)
        cust = self.c.insert(
            "INSERT INTO customers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Return Customer", 0, now_iso()))
        sale_id = create_sale(self.c, [{"medicine_id": med, "qty": 5, "unit": "unit"}],
                              customer_id=cust, paid=40)  # total 100, due 60
        self.c.commit()
        self.assertEqual(self.qty(b), 45)
        item = self.c.fetchone("SELECT id FROM sale_items WHERE sale_id=?", (sale_id,))
        return_id = create_return(self.c, sale_id,
                                  [{"sale_item_id": item["id"], "qty_units": 2}])
        self.c.commit()
        ret = self.c.fetchone("SELECT * FROM sale_returns WHERE id=?", (return_id,))
        self.assertEqual(money(ret["total_amount"]), 40.00)
        self.assertEqual(money(ret["due_adjusted"]), 40.00)
        self.assertEqual(money(ret["cash_refunded"]), 0.00)
        self.assertEqual(self.qty(b), 47)  # restocked original batch
        self.assertEqual(customer_balance(self.c, cust), 20.00)

    def test_return_exceeding_sold_blocked(self):
        med = self.medicine("Return Block Med")
        self.batch(med, "B1", 200, 50, 10, 20)
        sale_id = create_sale(self.c, [{"medicine_id": med, "qty": 2, "unit": "unit"}],
                              paid=40)
        self.c.commit()
        item = self.c.fetchone("SELECT id FROM sale_items WHERE sale_id=?", (sale_id,))
        with self.assertRaises(SaleError):
            create_return(self.c, sale_id,
                          [{"sale_item_id": item["id"], "qty_units": 3}])
        self.c.rollback()


class TestProfit(Base):
    def test_profit_calculation(self):
        med = self.medicine("Profit Med")
        self.c.insert(
            "INSERT INTO batches (medicine_id, batch_no, expiry_date, qty_units, "
            "purchase_price, sale_price, created_at) VALUES (?,?,?,?,?,?,?)",
            (med, "PF1", "2031-06-01", 100, 10, 25, now_iso()))
        create_sale(self.c, [{"medicine_id": med, "qty": 10, "unit": "unit"}],
                    paid=250, sale_date="2030-01-15")
        self.c.commit()
        stats = sales_profit(self.c, "2030-01-01", "2030-01-31")
        self.assertEqual(stats["net_sales"], 250.00)
        self.assertEqual(stats["cogs"], 100.00)
        self.assertEqual(stats["profit"], 150.00)


class TestRolesAndRoutes(unittest.TestCase):
    def login(self, client, username, password):
        return client.post("/login", data={"username": username,
                                           "password": password})

    def test_cashier_blocked_from_admin_routes(self):
        client = app.test_client()
        self.login(client, "cashier", "cashier123")
        self.assertEqual(client.get("/pos").status_code, 200)
        self.assertEqual(client.get("/customers").status_code, 200)
        self.assertEqual(client.get("/reports").status_code, 403)
        self.assertEqual(client.get("/purchases").status_code, 403)
        self.assertEqual(client.get("/suppliers").status_code, 403)
        self.assertEqual(client.get("/settings").status_code, 403)
        self.assertEqual(client.get("/backup.json").status_code, 403)

    def test_admin_dashboard_and_pos_checkout(self):
        client = app.test_client()
        self.login(client, "admin", "admin123")
        dash = client.get("/")
        self.assertEqual(dash.status_code, 200)
        self.assertIn(b"Today", dash.data)
        meds = client.get("/api/medicines/search?q=Panadol").get_json()
        self.assertTrue(meds and meds[0]["stock"] > 0)
        res = client.post("/pos/checkout", json={
            "items": [{"medicine_id": meds[0]["id"], "qty": 1, "unit": "strip"}],
            "paid": 1000})
        data = res.get_json()
        self.assertTrue(data["ok"], data)
        receipt = client.get(data["receipt_url"])
        self.assertEqual(receipt.status_code, 200)
        self.assertIn(data["invoice_no"].encode(), receipt.data)

    def test_login_required(self):
        client = app.test_client()
        self.assertEqual(client.get("/").status_code, 302)
        self.assertEqual(client.get("/pos").status_code, 302)


class TestImportAndClear(unittest.TestCase):
    def login(self, client, username="admin", password="admin123"):
        return client.post("/login", data={"username": username,
                                           "password": password})

    def upload(self, client, data, filename):
        return client.post(
            "/medicines/import",
            data={"file": (io.BytesIO(data), filename)},
            content_type="multipart/form-data", follow_redirects=True)

    def count(self, sql, params=()):
        c = get_conn()
        try:
            return int(c.fetchone(sql, params)["n"] or 0)
        finally:
            c.close()

    def test_cashier_blocked_from_import_and_clear(self):
        client = app.test_client()
        self.login(client, "cashier", "cashier123")
        before = self.count("SELECT COUNT(*) AS n FROM medicines")
        self.assertEqual(client.get("/medicines/import").status_code, 403)
        self.assertEqual(
            client.get("/medicines/import/template.csv").status_code, 403)
        self.assertEqual(self.upload(client, b"x", "m.csv").status_code, 403)
        self.assertEqual(client.post(
            "/settings/clear-data",
            data={"confirm_text": "RESET"}).status_code, 403)
        self.assertEqual(
            self.count("SELECT COUNT(*) AS n FROM medicines"), before)

    def test_clear_wrong_confirm_and_reset(self):
        client = app.test_client()
        self.login(client)
        c = get_conn()
        try:
            store_name = c.fetchone(
                "SELECT store_name FROM settings ORDER BY id LIMIT 1"
            )["store_name"]
            users_before = int(c.fetchone(
                "SELECT COUNT(*) AS n FROM users")["n"])
        finally:
            c.close()
        self.assertGreater(
            self.count("SELECT COUNT(*) AS n FROM medicines"), 0)

        # Wrong confirm text deletes nothing.
        res = client.post("/settings/clear-data",
                          data={"confirm_text": "reset"},
                          follow_redirects=True)
        self.assertIn(b"Nothing was deleted", res.data)
        self.assertGreater(
            self.count("SELECT COUNT(*) AS n FROM medicines"), 0)

        # RESET clears business data, keeps users + settings.
        res = client.post("/settings/clear-data",
                          data={"confirm_text": "RESET"},
                          follow_redirects=True)
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"All business data cleared", res.data)
        for table in ("medicines", "batches", "sales", "sale_items",
                      "purchases", "suppliers", "customers", "expenses",
                      "companies", "categories"):
            self.assertEqual(
                self.count(f"SELECT COUNT(*) AS n FROM {table}"), 0, table)
        self.assertEqual(self.count("SELECT COUNT(*) AS n FROM users"),
                         users_before)
        c = get_conn()
        try:
            self.assertEqual(c.fetchone(
                "SELECT store_name FROM settings ORDER BY id LIMIT 1"
            )["store_name"], store_name)
        finally:
            c.close()

        # Seed must not re-run (users still exist) and pages load empty.
        init_db(seed=True)
        self.assertEqual(
            self.count("SELECT COUNT(*) AS n FROM medicines"), 0)
        for path in ("/", "/pos", "/medicines", "/stock", "/reports",
                     "/settings"):
            self.assertEqual(client.get(path).status_code, 200, path)

        # Restore a Panadol for the shared-DB POS test that runs later.
        c = get_conn()
        try:
            med = c.insert(
                "INSERT INTO medicines (name, strength, pack_size, strip_size, "
                "reorder_level, created_at) VALUES (?,?,?,?,?,?)",
                ("Panadol Extra", "500mg", 100, 10, 5, now_iso()))
            c.execute(
                "INSERT INTO batches (medicine_id, batch_no, expiry_date, "
                "qty_units, purchase_price, sale_price, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (med, "PX-RESTORE", d(365), 500, 2.60, 3.50, now_iso()))
            c.commit()
        finally:
            c.close()

    def test_csv_import_tolerant_headers_and_numbers(self):
        client = app.test_client()
        self.login(client)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([h.lower() for h in TEMPLATE_HEADERS])
        writer.writerow([
            "CsvMed Gamma", "Medical", "Paracetamol", "500mg", "Tablet",
            "Csv Company", "Pain Relief", "1234567890123", "A9", 100, 10,
            50, "CSV-1", "2027-12-31", "1,000", "Rs 2.50", "Rs 3.50"])
        res = self.upload(client, buf.getvalue().encode(), "meds.csv")
        self.assertIn(b"Import complete", res.data)
        self.assertEqual(self.count(
            "SELECT COUNT(*) AS n FROM medicines WHERE name='CsvMed Gamma'"),
            1)
        c = get_conn()
        try:
            batch = c.fetchone(
                "SELECT b.* FROM batches b JOIN medicines m "
                "ON m.id=b.medicine_id WHERE m.name='CsvMed Gamma'")
            self.assertEqual(batch["qty_units"], 1000)
            self.assertEqual(money(batch["purchase_price"]), 2.50)
            self.assertEqual(money(batch["sale_price"]), 3.50)
        finally:
            c.close()

    def test_import_template_download(self):
        client = app.test_client()
        self.login(client)
        self.assertEqual(client.get("/medicines/import").status_code, 200)
        res = client.get("/medicines/import/template.csv")
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"Medicine Name*", res.data)
        self.assertIn(b"EXAMPLE", res.data)

    def test_invalid_row_imports_nothing(self):
        client = app.test_client()
        self.login(client)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(TEMPLATE_HEADERS)
        writer.writerow(["UniqueInvalidMed", "Medical", "", "10mg", "Tablet",
                         "Co", "Cat", "", "A1", 10, 10, 5, "B1",
                         "2027-01-31", 10, 1, 2])
        writer.writerow(["BadTypeMed", "Alien", "", "10mg", "Tablet",
                         "Co", "Cat", "", "A1", 10, 10, 5, "B2",
                         "2027-01-31", 10, 1, 2])
        writer.writerow(["NoExpiryMed", "Vet", "", "10%", "Injection",
                         "Co", "Cat", "", "V1", 1, 1, 5, "B3",
                         "", 10, 1, 2])
        res = self.upload(client, buf.getvalue().encode(), "bad.csv")
        self.assertIn(b"nothing was imported", res.data)
        self.assertIn(b"Type must be Medical or Vet", res.data)
        self.assertIn(b"Expiry is required", res.data)
        for name in ("UniqueInvalidMed", "BadTypeMed", "NoExpiryMed"):
            self.assertEqual(self.count(
                "SELECT COUNT(*) AS n FROM medicines WHERE name=?",
                (name,)), 0, name)

    def test_xlsx_import_example_skip_vet_and_duplicate_merge(self):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Instructions"
        ws.append(["Fill the Medicines sheet"])
        ws = wb.create_sheet("Medicines")
        ws.append(TEMPLATE_HEADERS)
        ws.append(["EXAMPLE - Skip Me", "Medical", "", "", "Tablet", "GSK",
                   "Pain Relief", "", "A1", 100, 10, 10, "EX-1",
                   "2027-06-30", 100, 1, 2])
        ws.append(["ImportMed Alpha", "Medical", "Paracetamol", "500mg",
                   "Tablet", "Alpha Pharma", "Pain Relief", "", "A1", 100,
                   10, 50, "A-1", dt.datetime(2027, 6, 30), 100, 2.80, 3.50])
        # Same medicine again: reused, stock added as a second batch.
        ws.append(["ImportMed Alpha", "Medical", "Paracetamol", "500mg",
                   "Tablet", "Alpha Pharma", "Pain Relief", "", "A1", 100,
                   10, 50, "A-2", "31/03/2027", 50, 2.90, 3.50])
        ws.append(["VetMed Beta", "Vet", "Oxytetracycline", "20%",
                   "Injection", "Beta Vet Co", "Vet Antibiotic", "", "V1",
                   1, 1, 5, "V-1", "2027-01-31", 20, 450, 550])
        buf = io.BytesIO()
        wb.save(buf)

        client = app.test_client()
        self.login(client)
        res = self.upload(client, buf.getvalue(), "meds.xlsx")
        self.assertIn(b"Import complete", res.data)
        self.assertIn(b"2 medicine(s) added", res.data)
        self.assertIn(b"1 existing medicine(s) reused", res.data)
        self.assertIn(b"3 batch(es) added", res.data)
        self.assertIn(b"1 EXAMPLE row(s) skipped", res.data)
        self.assertEqual(self.count(
            "SELECT COUNT(*) AS n FROM medicines "
            "WHERE name='EXAMPLE - Skip Me'"), 0)
        self.assertEqual(self.count(
            "SELECT COUNT(*) AS n FROM medicines "
            "WHERE name='ImportMed Alpha'"), 1)

        c = get_conn()
        try:
            alpha = c.fetchone(
                "SELECT * FROM medicines WHERE name='ImportMed Alpha'")
            self.assertEqual(alpha["med_type"], "Medical")
            batches = c.fetchall(
                "SELECT * FROM batches WHERE medicine_id=? ORDER BY batch_no",
                (alpha["id"],))
            self.assertEqual([b["qty_units"] for b in batches], [100, 50])
            self.assertEqual(batches[0]["expiry_date"], "2027-06-30")
            self.assertEqual(batches[1]["expiry_date"], "2027-03-31")
            vet = c.fetchone(
                "SELECT m.*, co.name AS company_name FROM medicines m "
                "LEFT JOIN companies co ON co.id=m.company_id "
                "WHERE m.name='VetMed Beta'")
            self.assertEqual(vet["med_type"], "Vet")
            self.assertEqual(vet["company_name"], "Beta Vet Co")
        finally:
            c.close()

        # Type filters on Medicines page and POS search API.
        page = client.get("/medicines?type=Vet")
        self.assertIn(b"VetMed Beta", page.data)
        self.assertNotIn(b"ImportMed Alpha", page.data)
        api = client.get("/api/medicines/search?q=VetMed&type=Vet").get_json()
        self.assertEqual(len(api), 1)
        self.assertEqual(api[0]["type"], "Vet")
        api = client.get(
            "/api/medicines/search?q=VetMed&type=Medical").get_json()
        self.assertEqual(api, [])


if __name__ == "__main__":
    unittest.main()
