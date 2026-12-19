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
from medical.core import (SaleError, company_stock_stats, create_purchase,  # noqa: E402
                          create_return, create_sale, customer_balance,
                          customer_ledger, delete_purchase, money, now_iso,
                          update_purchase, sales_profit, supplier_balance,
                          supplier_ledger, today)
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


class TestPurchaseEditDelete(Base):
    def supplier(self, name, opening=0):
        return self.c.insert(
            "INSERT INTO suppliers (name, opening_balance, created_at) "
            "VALUES (?,?,?)", (name, opening, now_iso()))

    def purchase(self, sup, med, qty=100, pp=5, sp=8, paid=200, batch_no="E1"):
        pid = create_purchase(self.c, sup, d(0), [{
            "medicine_id": med, "batch_no": batch_no, "expiry_date": d(365),
            "qty_units": qty, "purchase_price": pp, "sale_price": sp}], paid=paid)
        self.c.commit()
        return pid

    def batch_of(self, med, batch_no="E1"):
        return self.c.fetchone(
            "SELECT * FROM batches WHERE medicine_id=? AND batch_no=?",
            (med, batch_no))

    def item(self, med, qty, pp=5, sp=8, batch_no="E1"):
        return {"medicine_id": med, "batch_no": batch_no,
                "expiry_date": d(365), "qty_units": qty,
                "purchase_price": pp, "sale_price": sp}

    def test_edit_qty_up_down_and_item_add_remove(self):
        med_a = self.medicine("Edit Med A")
        med_b = self.medicine("Edit Med B")
        sup = self.supplier("Edit Supplier", opening=1000)
        pid = self.purchase(sup, med_a)  # 100 x Rs5 = 500, paid 200
        self.assertEqual(supplier_balance(self.c, sup), 1300.00)

        update_purchase(self.c, pid, sup, d(0), [self.item(med_a, 150)],
                        paid=200)
        self.c.commit()
        self.assertEqual(self.batch_of(med_a)["qty_units"], 150)
        self.assertEqual(supplier_balance(self.c, sup), 1550.00)  # 1000+750-200

        update_purchase(self.c, pid, sup, d(0),
                        [self.item(med_a, 60),
                         self.item(med_b, 20, pp=10, sp=15, batch_no="E2")],
                        paid=100)
        self.c.commit()
        self.assertEqual(self.batch_of(med_a)["qty_units"], 60)
        self.assertEqual(self.batch_of(med_b, "E2")["qty_units"], 20)
        # total 300+200=500, paid 100 -> 1000+400
        self.assertEqual(supplier_balance(self.c, sup), 1400.00)

        update_purchase(self.c, pid, sup, d(0), [self.item(med_a, 60)],
                        paid=100)
        self.c.commit()
        self.assertEqual(self.batch_of(med_b, "E2")["qty_units"], 0)
        self.assertEqual(supplier_balance(self.c, sup), 1200.00)  # 1000+300-100

    def test_edit_price_total_and_paid(self):
        med = self.medicine("Edit Price Med")
        sup = self.supplier("Edit Price Supplier")
        pid = self.purchase(sup, med, paid=200)
        update_purchase(self.c, pid, sup, d(0),
                        [self.item(med, 100, pp=6, sp=9)], paid=600)
        self.c.commit()
        batch = self.batch_of(med)
        self.assertEqual(money(batch["purchase_price"]), 6.00)
        self.assertEqual(money(batch["sale_price"]), 9.00)
        purchase = self.c.fetchone("SELECT * FROM purchases WHERE id=?", (pid,))
        self.assertEqual(money(purchase["total"]), 600.00)
        self.assertEqual(supplier_balance(self.c, sup), 0.00)

    def test_edit_supplier_change_balances(self):
        med = self.medicine("Edit Supplier Med")
        sup1 = self.supplier("Edit Supplier One", opening=100)
        sup2 = self.supplier("Edit Supplier Two", opening=50)
        pid = self.purchase(sup1, med, paid=200)  # total 500
        self.assertEqual(supplier_balance(self.c, sup1), 400.00)
        self.assertEqual(supplier_balance(self.c, sup2), 50.00)
        update_purchase(self.c, pid, sup2, d(0), [self.item(med, 100)],
                        paid=500)
        self.c.commit()
        self.assertEqual(supplier_balance(self.c, sup1), 100.00)
        self.assertEqual(supplier_balance(self.c, sup2), 50.00)

    def test_edit_blocked_when_stock_sold(self):
        med = self.medicine("Edit Sold Med")
        sup = self.supplier("Edit Sold Supplier")
        pid = self.purchase(sup, med, paid=500)
        create_sale(self.c, [{"medicine_id": med, "qty": 40, "unit": "unit"}],
                    paid=320)
        self.c.commit()
        self.assertEqual(self.batch_of(med)["qty_units"], 60)
        with self.assertRaises(SaleError) as ctx:
            update_purchase(self.c, pid, sup, d(0), [self.item(med, 30)],
                            paid=150)
        self.c.rollback()
        self.assertIn("already been sold", str(ctx.exception))
        self.assertEqual(self.batch_of(med)["qty_units"], 60)
        purchase = self.c.fetchone("SELECT * FROM purchases WHERE id=?", (pid,))
        self.assertEqual(money(purchase["total"]), 500.00)
        # Reducing only to the sold amount (100 -> 80, 40 sold) is allowed.
        update_purchase(self.c, pid, sup, d(0), [self.item(med, 80)],
                        paid=400)
        self.c.commit()
        self.assertEqual(self.batch_of(med)["qty_units"], 40)

    def test_edit_purchase_price_blocked_when_shared_or_sold(self):
        med = self.medicine("Edit Shared Med")
        sup = self.supplier("Edit Shared Supplier")
        pid = self.purchase(sup, med, paid=500)
        self.purchase(sup, med, qty=50, paid=250)  # same batch, now 150
        with self.assertRaises(SaleError) as ctx:
            update_purchase(self.c, pid, sup, d(0),
                            [self.item(med, 100, pp=6)], paid=600)
        self.c.rollback()
        self.assertIn("cannot be changed", str(ctx.exception))
        self.assertEqual(money(self.batch_of(med)["purchase_price"]), 5.00)
        self.assertEqual(self.batch_of(med)["qty_units"], 150)

        med2 = self.medicine("Edit Sold Price Med")
        pid2 = self.purchase(sup, med2, paid=500, batch_no="E9")
        create_sale(self.c, [{"medicine_id": med2, "qty": 10, "unit": "unit"}],
                    paid=80)
        self.c.commit()
        with self.assertRaises(SaleError):
            update_purchase(self.c, pid2, sup, d(0),
                            [self.item(med2, 100, pp=6, batch_no="E9")],
                            paid=600)
        self.c.rollback()

    def test_delete_reverses_stock_and_balance_keeps_payments(self):
        med = self.medicine("Delete Med")
        sup = self.supplier("Delete Supplier", opening=1000)
        pid = self.purchase(sup, med, paid=200)  # balance 1300
        self.c.execute(
            "INSERT INTO supplier_payments (supplier_id, payment_date, amount, "
            "created_at) VALUES (?,?,?,?)", (sup, d(0), 100, now_iso()))
        self.c.commit()
        self.assertEqual(supplier_balance(self.c, sup), 1200.00)
        delete_purchase(self.c, pid)
        self.c.commit()
        self.assertEqual(self.batch_of(med)["qty_units"], 0)
        self.assertIsNone(self.c.fetchone(
            "SELECT id FROM purchases WHERE id=?", (pid,)))
        self.assertEqual(supplier_balance(self.c, sup), 900.00)  # 1000 - 100
        pays = self.c.fetchone(
            "SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_id=?",
            (sup,))
        self.assertEqual(pays["n"], 1)

    def test_delete_blocked_when_stock_sold(self):
        med = self.medicine("Delete Sold Med")
        sup = self.supplier("Delete Sold Supplier")
        pid = self.purchase(sup, med, paid=500)
        create_sale(self.c, [{"medicine_id": med, "qty": 10, "unit": "unit"}],
                    paid=80)
        self.c.commit()
        with self.assertRaises(SaleError) as ctx:
            delete_purchase(self.c, pid)
        self.c.rollback()
        self.assertIn("already been sold", str(ctx.exception))
        self.assertEqual(self.batch_of(med)["qty_units"], 90)
        self.assertIsNotNone(self.c.fetchone(
            "SELECT id FROM purchases WHERE id=?", (pid,)))

    def test_purchase_edit_delete_routes_and_roles(self):
        med = self.medicine("Route Edit Med")
        sup = self.supplier("Route Edit Supplier")
        pid = self.purchase(sup, med, paid=200)

        cashier = app.test_client()
        cashier.post("/login", data={"username": "cashier",
                                     "password": "cashier123"})
        self.assertEqual(cashier.get(f"/purchases/{pid}/edit").status_code, 403)
        self.assertEqual(cashier.post(f"/purchases/{pid}/edit",
                                      data={}).status_code, 403)
        self.assertEqual(cashier.post(f"/purchases/{pid}/delete").status_code,
                         403)

        admin = app.test_client()
        admin.post("/login", data={"username": "admin", "password": "admin123"})
        listing = admin.get("/purchases")
        self.assertIn(b"Edit", listing.data)
        self.assertIn(b"Delete", listing.data)
        detail = admin.get(f"/purchases/{pid}")
        self.assertIn(b"Edit Purchase", detail.data)
        self.assertIn(b"Delete Purchase", detail.data)
        edit_page = admin.get(f"/purchases/{pid}/edit")
        self.assertEqual(edit_page.status_code, 200)
        self.assertIn(b"Save Changes", edit_page.data)
        self.assertIn(b"Route Edit Med", edit_page.data)

        res = admin.post(f"/purchases/{pid}/edit", data={
            "supplier_id": sup, "purchase_date": d(0), "paid": "250",
            "notes": "", "medicine_id": [str(med)], "batch_no": ["E1"],
            "expiry_date": [d(365)], "qty": ["50"], "unit": ["unit"],
            "purchase_price": ["5"], "sale_price": ["8"]})
        self.assertEqual(res.status_code, 302)
        self.assertEqual(self.batch_of(med)["qty_units"], 50)

        res = admin.post(f"/purchases/{pid}/delete")
        self.assertEqual(res.status_code, 302)
        self.assertEqual(self.batch_of(med)["qty_units"], 0)
        self.assertIsNone(self.c.fetchone(
            "SELECT id FROM purchases WHERE id=?", (pid,)))



class TestWelcomeSplash(unittest.TestCase):
    def login(self, client, username="admin", password="admin123", **kw):
        return client.post("/login", data={"username": username,
                                           "password": password}, **kw)

    def store_name(self):
        c = get_conn()
        try:
            return c.fetchone(
                "SELECT store_name FROM settings ORDER BY id LIMIT 1"
            )["store_name"]
        finally:
            c.close()

    def test_admin_login_lands_on_welcome_then_dashboard(self):
        client = app.test_client()
        res = self.login(client)
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res.headers["Location"].endswith("/welcome"),
                        res.headers["Location"])
        splash = client.get("/welcome")
        self.assertEqual(splash.status_code, 200)
        self.assertIn(b"Welcome to " + self.store_name().encode(), splash.data)
        self.assertIn(b"Open Software", splash.data)
        res = client.post("/welcome/enter")
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res.headers["Location"].endswith("/"),
                        res.headers["Location"])
        self.assertEqual(client.get("/").status_code, 200)
        # Once per login: splash does not show again in this session.
        res = client.get("/welcome")
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res.headers["Location"].endswith("/"),
                        res.headers["Location"])
        # Logout + login again shows it again.
        client.get("/logout")
        res = self.login(client)
        self.assertTrue(res.headers["Location"].endswith("/welcome"),
                        res.headers["Location"])

    def test_cashier_login_lands_on_welcome(self):
        client = app.test_client()
        res = self.login(client, "cashier", "cashier123")
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res.headers["Location"].endswith("/welcome"),
                        res.headers["Location"])
        splash = client.get("/welcome")
        self.assertEqual(splash.status_code, 200)
        self.assertIn(b"Open Software", splash.data)
        client.post("/welcome/enter")
        self.assertEqual(client.get("/").status_code, 200)

    def test_welcome_requires_login(self):
        client = app.test_client()
        res = client.get("/welcome")
        self.assertEqual(res.status_code, 302)
        self.assertIn("/login", res.headers["Location"])
        res = client.post("/welcome/enter")
        self.assertEqual(res.status_code, 302)
        self.assertIn("/login", res.headers["Location"])

    def test_wrong_password_does_not_reach_welcome(self):
        client = app.test_client()
        res = self.login(client, "admin", "wrong-password")
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"Invalid username or password", res.data)
        res = client.get("/welcome")
        self.assertEqual(res.status_code, 302)
        self.assertIn("/login", res.headers["Location"])

    def test_deep_link_next_honoured_after_splash(self):
        client = app.test_client()
        res = client.post("/login?next=/pos",
                          data={"username": "admin", "password": "admin123"})
        self.assertTrue(res.headers["Location"].endswith("/welcome"),
                        res.headers["Location"])
        res = client.post("/welcome/enter")
        self.assertTrue(res.headers["Location"].endswith("/pos"),
                        res.headers["Location"])
        self.assertEqual(client.get("/pos").status_code, 200)


class TestLedgers(Base):
    def login(self, client, username="admin", password="admin123"):
        return client.post("/login", data={"username": username,
                                           "password": password})

    def test_supplier_ledger_gross_totals_and_running_baqi(self):
        med = self.medicine("Ledger Supplier Med")
        sup = self.c.insert(
            "INSERT INTO suppliers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Ledger Supplier Co", 1000, now_iso()))
        create_purchase(self.c, sup, d(-2), [{
            "medicine_id": med, "batch_no": "LS1", "expiry_date": d(365),
            "qty_units": 100, "purchase_price": 5, "sale_price": 8}], paid=200)
        create_purchase(self.c, sup, d(-1), [{
            "medicine_id": med, "batch_no": "LS2", "expiry_date": d(365),
            "qty_units": 50, "purchase_price": 4, "sale_price": 8}], paid=200)
        self.c.execute(
            "INSERT INTO supplier_payments (supplier_id, payment_date, amount, "
            "notes, created_at) VALUES (?,?,?,?,?)",
            (sup, d(0), 300, "Cash", now_iso()))
        self.c.commit()
        ledger = supplier_ledger(self.c, sup)
        s = ledger["summary"]
        self.assertEqual(s["total_purchased"], 700.00)
        self.assertEqual(s["paid_at_purchase"], 400.00)
        self.assertEqual(s["payments"], 300.00)
        self.assertEqual(s["total_paid"], 700.00)
        self.assertEqual(s["balance"], 1000.00)  # opening 1000 + 700 - 700
        self.assertEqual(s["balance"], supplier_balance(self.c, sup))
        entries = ledger["entries"]
        self.assertEqual(entries[0]["label"], "Opening balance")
        self.assertEqual((entries[1]["debit"], entries[1]["credit"]),
                         (500.00, 200.00))  # gross, not just due
        self.assertEqual([e["running"] for e in entries],
                         [1000.00, 1300.00, 1300.00, 1000.00])
        self.assertEqual(entries[-1]["running"], s["balance"])

    def test_customer_ledger_cash_udhaar_and_running_baqi(self):
        med = self.medicine("Ledger Customer Med")
        self.batch(med, "LC1", 200, 50, 10, 20)
        cust = self.c.insert(
            "INSERT INTO customers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Ledger Customer", 100, now_iso()))
        sale1 = create_sale(self.c, [{"medicine_id": med, "qty": 5, "unit": "unit"}],
                            customer_id=cust, paid=40, sale_date=d(-2))  # 100/60 due
        create_sale(self.c, [{"medicine_id": med, "qty": 5, "unit": "unit"}],
                    customer_id=cust, paid=100, sale_date=d(-1))  # full cash
        item = self.c.fetchone("SELECT id FROM sale_items WHERE sale_id=?",
                               (sale1,))
        create_return(self.c, sale1,
                      [{"sale_item_id": item["id"], "qty_units": 1}],
                      return_date=d(0))  # Rs 20 adjusted against udhaar
        self.c.execute(
            "INSERT INTO customer_payments (customer_id, payment_date, amount, "
            "notes, created_at) VALUES (?,?,?,?,?)",
            (cust, d(0), 25, "Cash", now_iso()))
        self.c.commit()
        ledger = customer_ledger(self.c, cust)
        s = ledger["summary"]
        self.assertEqual(s["total_sales"], 200.00)
        self.assertEqual(s["cash_at_sale"], 140.00)
        self.assertEqual(s["udhaar_given"], 60.00)
        self.assertEqual(s["payments"], 25.00)
        self.assertEqual(s["returns_adjusted"], 20.00)
        self.assertEqual(s["cash_received"], 165.00)
        self.assertEqual(s["balance"], 115.00)  # 100 + 200 - 165 - 20
        self.assertEqual(s["balance"], customer_balance(self.c, cust))
        sale_entries = [e for e in ledger["entries"] if e["ref_type"] == "sale"]
        self.assertEqual([(e["debit"], e["credit"]) for e in sale_entries],
                         [(100.00, 40.00), (100.00, 100.00)])
        self.assertEqual(ledger["entries"][-1]["running"], s["balance"])

    def test_ledger_pages_lists_and_grand_totals(self):
        med = self.medicine("Ledger Page Med")
        sup = self.c.insert(
            "INSERT INTO suppliers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Ledger Page Supplier", 0, now_iso()))
        create_purchase(self.c, sup, d(0), [{
            "medicine_id": med, "batch_no": "LP1", "expiry_date": d(365),
            "qty_units": 37, "purchase_price": 111, "sale_price": 150}], paid=97)
        cust = self.c.insert(
            "INSERT INTO customers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Ledger Page Customer", 0, now_iso()))
        self.c.commit()
        client = app.test_client()
        self.login(client)
        page = client.get(f"/suppliers/{sup}")
        self.assertEqual(page.status_code, 200)
        for text in (b"Total Stock Purchased", b"Total Paid", b"Balance Baqi",
                     b"Rs 4,107.00", b"Rs 4,010.00", b"Print Ledger",
                     b"Debit"):
            self.assertIn(text, page.data)
        lst = client.get("/suppliers")
        self.assertIn(b"Grand Total", lst.data)
        self.assertIn(b"Ledger Page Supplier", lst.data)
        self.assertIn(b"Rs 4,107.00", lst.data)
        clst = client.get("/customers")
        self.assertIn(b"Grand Total", clst.data)
        self.assertIn(b"Udhaar Baqi", clst.data)
        cpage = client.get(f"/customers/{cust}")
        self.assertIn(b"Total Sales", cpage.data)
        self.assertIn(b"Cash Received", cpage.data)
        self.assertIn(b"No entries yet", cpage.data)
        self.assertIn(b"Rs 0.00", cpage.data)

    def test_company_stock_purchased_and_value(self):
        comp = self.c.insert("INSERT INTO companies (name) VALUES (?)",
                             ("Ledger Test Company",))
        med = self.c.insert(
            "INSERT INTO medicines (name, company_id, pack_size, strip_size, "
            "reorder_level, created_at) VALUES (?,?,?,?,?,?)",
            ("Company Ledger Med", comp, 100, 10, 5, now_iso()))
        sup = self.c.insert(
            "INSERT INTO suppliers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Company Ledger Supplier", 0, now_iso()))
        create_purchase(self.c, sup, d(0), [{
            "medicine_id": med, "batch_no": "CL1", "expiry_date": d(365),
            "qty_units": 40, "purchase_price": 12.5, "sale_price": 20}], paid=500)
        create_sale(self.c, [{"medicine_id": med, "qty": 10, "unit": "unit"}],
                    paid=200)
        self.c.commit()
        stats = {r["id"]: r for r in company_stock_stats(self.c)}
        self.assertEqual(stats[comp]["medicines_count"], 1)
        self.assertEqual(stats[comp]["stock_purchased"], 500.00)  # 40 x 12.5
        self.assertEqual(stats[comp]["stock_value"], 375.00)  # 30 left x 12.5
        client = app.test_client()
        self.login(client)
        page = client.get("/masters")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Stock Purchased", page.data)
        self.assertIn(b"Ledger Test Company", page.data)

    def test_empty_party_ledgers_zero_and_cashier_roles(self):
        sup = self.c.insert(
            "INSERT INTO suppliers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Empty Ledger Supplier", 0, now_iso()))
        cust = self.c.insert(
            "INSERT INTO customers (name, opening_balance, created_at) VALUES (?,?,?)",
            ("Empty Ledger Customer", 0, now_iso()))
        self.c.commit()
        for ledger in (supplier_ledger(self.c, sup),
                       customer_ledger(self.c, cust)):
            self.assertEqual(ledger["entries"], [])
            self.assertEqual(ledger["summary"]["balance"], 0.00)
        client = app.test_client()
        self.login(client, "cashier", "cashier123")
        self.assertEqual(client.get("/suppliers").status_code, 403)
        self.assertEqual(client.get(f"/suppliers/{sup}").status_code, 403)
        self.assertEqual(client.get("/masters").status_code, 403)
        self.assertEqual(client.get("/customers").status_code, 200)
        self.assertEqual(client.get(f"/customers/{cust}").status_code, 200)



class TestPktFallback(unittest.TestCase):
    def test_pkt_offset_is_plus_five(self):
        from medical import core
        offset = dt.datetime.now(core.PKT).utcoffset()
        self.assertEqual(offset, dt.timedelta(hours=5))

    def test_fallback_when_zoneinfo_missing(self):
        # Windows without tzdata: ZoneInfo("Asia/Karachi") raises.
        # _pkt_timezone must fall back to fixed UTC+05:00, not crash.
        import zoneinfo
        from unittest import mock
        from medical import core
        with mock.patch.object(
                core, "ZoneInfo",
                side_effect=zoneinfo.ZoneInfoNotFoundError("Asia/Karachi")):
            fallback = core._pkt_timezone()
        self.assertEqual(
            dt.datetime.now(fallback).utcoffset(),
            dt.timedelta(hours=5))
        self.assertEqual(
            dt.datetime.now(fallback).date(),
            dt.datetime.now(
                dt.timezone(dt.timedelta(hours=5))).date())
        self.assertIsInstance(core.today(), dt.date)
        self.assertRegex(core.now_iso(),
                         r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


class TestReceiptAutoprint(unittest.TestCase):
    """POS sale -> receipt prints directly, no popup (desktop fix)."""

    def login(self, client):
        return client.post("/login", data={"username": "admin",
                                           "password": "admin123"})

    def make_sale(self, client):
        meds = client.get("/api/medicines/search?q=Panadol").get_json()
        res = client.post("/pos/checkout", json={
            "items": [{"medicine_id": meds[0]["id"], "qty": 1,
                       "unit": "strip"}], "paid": 1000})
        data = res.get_json()
        self.assertTrue(data["ok"], data)
        return data

    def test_pos_navigates_same_window_with_autoprint(self):
        client = app.test_client()
        self.login(client)
        pos = client.get("/pos")
        self.assertEqual(pos.status_code, 200)
        # Popup printing silently died in the desktop app window.
        self.assertNotIn(b"window.open", pos.data)
        self.assertIn(b"autoprint=1&return=pos", pos.data)
        self.assertIn(b"window.location.href", pos.data)

    def test_receipt_autoprint_script_only_with_flag(self):
        client = app.test_client()
        self.login(client)
        data = self.make_sale(client)
        auto = client.get(data["receipt_url"] + "?autoprint=1&return=pos")
        self.assertEqual(auto.status_code, 200)
        self.assertIn(b"window.print()", auto.data)
        # Desktop shell owns silent printing; page must skip in Electron.
        self.assertIn(b"Electron", auto.data)
        self.assertIn(b"Print Again", auto.data)
        self.assertIn(b"Back to POS", auto.data)
        # Sales-list reprint: no flag, no auto-print script.
        plain = client.get(data["receipt_url"])
        self.assertEqual(plain.status_code, 200)
        self.assertNotIn(b"afterprint", plain.data)
        self.assertIn(data["invoice_no"].encode(), plain.data)


class TestThermalReceiptPrint(unittest.TestCase):
    """BC-85AC 80mm thermal: page height = bill content, no blank feed."""

    def test_thermal_page_css_has_no_invalid_80mm_auto(self):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "static", "style.css"),
                  encoding="utf-8") as fh:
            css = fh.read()
        # "size:80mm auto" is INVALID CSS; Chromium drops it and the
        # global ledger @page A4 (297mm) wins -> blank paper feed.
        # Exact height is injected at print time instead.
        self.assertNotIn("size:80mm auto", css)
        self.assertIn("@page thermal-receipt{margin:0}", css)
        self.assertIn("@page a4-receipt{size:A4", css)
        self.assertIn(".receipt.thermal{page:thermal-receipt}", css)
        # 68mm inside the 72mm printable area; height follows content.
        self.assertIn("width:68mm;max-width:68mm", css)
        self.assertIn("min-height:0!important", css)
        thermal_block = css.split("/* ---- Thermal receipt print")[1]
        self.assertNotIn("297mm", thermal_block)
        self.assertNotIn("100vh", thermal_block)

    def test_receipt_page_declares_thermal_page_size(self):
        client = app.test_client()
        client.post("/login", data={"username": "admin",
                                    "password": "admin123"})
        meds = client.get("/api/medicines/search?q=Panadol").get_json()
        res = client.post("/pos/checkout", json={
            "items": [{"medicine_id": meds[0]["id"], "qty": 1,
                       "unit": "strip"}], "paid": 1000})
        data = res.get_json()
        self.assertTrue(data["ok"], data)
        thermal = client.get(data["receipt_url"])
        self.assertNotIn(b"size:80mm auto", thermal.data)
        # Browser path measures .receipt only and injects exact size.
        self.assertIn(b"measureReceiptMm", thermal.data)
        self.assertIn(b"@page{size:80mm ", thermal.data)
        self.assertIn(b"querySelector('.receipt.thermal')", thermal.data)
        self.assertNotIn(b"scrollHeight", thermal.data)
        self.assertIn(b'class="receipt thermal"', thermal.data)
        a4 = client.get(data["receipt_url"] + "?style=a4")
        self.assertIn(b"@page{size:A4", a4.data)
        self.assertIn(b'class="receipt a4"', a4.data)

    def test_shell_prints_dynamic_thermal_height(self):
        import os
        shell = os.path.expanduser(
            "~/workspace/first-aid-store-desktop/packaging/shell/main.js")
        if not os.path.exists(shell):
            self.skipTest("desktop shell not present")
        with open(shell, encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn("RECEIPT_WIDTH_MICRONS = 80000", js)
        self.assertIn("measureReceiptHeightMicrons", js)
        self.assertIn("executeJavaScript", js)
        self.assertIn("25400 / 96", js)  # CSS px -> microns at 96dpi
        self.assertIn("height: heightMicrons", js)
        self.assertIn("RECEIPT_FALLBACK_HEIGHT_MICRONS = 200000", js)
        # Shell measures ONLY .receipt (never document scrollHeight)
        # and injects a valid exact @page so CSS A4 cannot override.
        self.assertIn("querySelector('.receipt.thermal')", js)
        self.assertNotIn("scrollHeight", js)
        self.assertIn("@page{size:80mm ${heightMm}mm;margin:0}", js)
        self.assertIn("thermal-exact-page", js)

    def test_thermal_receipt_full_width_black_bold_no_shrink(self):
        # v1.3.5: printed bill was tiny + faint; v1.3.6: right edge
        # clipped + blank top. 68mm centred in 72mm printable area,
        # text pure black and bold, scale exactly 100%.
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "static", "style.css"),
                  encoding="utf-8") as fh:
            css = fh.read()
        block = css.split("/* ---- Thermal receipt print")[1]
        self.assertIn("width:68mm;max-width:68mm", block)
        self.assertIn("color:#000!important", block)      # incl. .muted
        self.assertIn("font-weight:700", block)            # base weight
        self.assertIn("font-size:12.5px", block)           # items/base
        self.assertIn(".receipt.thermal h2{font-size:20px;font-weight:800",
                      block)                               # store name
        self.assertIn(".totals .grand{font-size:18px;font-weight:800",
                      block)                               # grand total
        self.assertIn("border-top:1.5px dashed #000", block)
        self.assertNotIn("var(--muted)", block)
        self.assertNotIn("Courier", block)
        shell = os.path.expanduser(
            "~/workspace/first-aid-store-desktop/packaging/shell/main.js")
        if os.path.exists(shell):
            with open(shell, encoding="utf-8") as fh:
                js = fh.read()
            self.assertIn("scaleFactor: 100", js)  # no fit-to-page shrink
            self.assertIn("margins: { marginType: 'none' }", js)
            # Measure snippet must mirror print CSS (column widths!),
            # else measured height > print height -> blank top feed.
            self.assertIn("nth-child(4)", js)
            self.assertIn("width:68mm!important", js)
            self.assertIn("RECEIPT_CUTTER_PADDING_MICRONS = 6000", js)
        # Amount column wide enough for "Rs 2,000.00", never clipped.
        self.assertIn("td:nth-child(4){width:72px;white-space:nowrap", block)
        self.assertIn("padding:1.5mm 2mm 2.5mm", block)
