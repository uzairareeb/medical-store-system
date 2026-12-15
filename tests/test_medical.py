import datetime as dt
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
from medical.db import get_conn  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
