"""Database layer: SQLite locally, Postgres (Neon) via DATABASE_URL on Vercel.

Pattern follows the user's earlier Flask systems:
- SQL written with ? placeholders, translated to %s for Postgres.
- Never a literal % in SQL text; LIKE patterns are bound parameters.
- Dates stored as ISO TEXT (YYYY-MM-DD), timestamps ISO TEXT.
- Money stored as NUMERIC(12,2) on Postgres / REAL on SQLite, always
  rounded to 2dp in Python before writing.
"""
import os
import sqlite3

try:
    import psycopg
    _HAS_PSYCOPG = True
except Exception:
    _HAS_PSYCOPG = False


def is_postgres():
    return bool(os.environ.get("DATABASE_URL")) and _HAS_PSYCOPG


def db_path():
    if os.environ.get("MEDICAL_DB"):
        return os.environ["MEDICAL_DB"]
    if os.environ.get("VERCEL"):
        return "/tmp/medical-store.db"
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(here, "medical-store.db")


class Conn:
    def __init__(self):
        self.pg = is_postgres()
        if self.pg:
            self.conn = psycopg.connect(os.environ["DATABASE_URL"])
        else:
            self.conn = sqlite3.connect(db_path())
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys=ON")

    def _sql(self, sql):
        return sql.replace("?", "%s") if self.pg else sql

    def execute(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), tuple(params))
        return cur

    def fetchall(self, sql, params=()):
        cur = self.execute(sql, params)
        rows = cur.fetchall()
        if self.pg:
            cols = [d[0] for d in cur.description] if cur.description else []
            return [dict(zip(cols, r)) for r in rows]
        return [dict(r) for r in rows]

    def fetchone(self, sql, params=()):
        rows = self.fetchall(sql, params)
        return rows[0] if rows else None

    def insert(self, sql, params=()):
        if self.pg:
            cur = self.execute(sql + " RETURNING id", params)
            return cur.fetchone()[0]
        cur = self.execute(sql, params)
        return cur.lastrowid

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()


def get_conn():
    return Conn()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id {ID}, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'cashier', active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
  id {ID}, store_name TEXT NOT NULL DEFAULT 'City Medical Store',
  address TEXT DEFAULT '', phone TEXT DEFAULT '',
  receipt_footer TEXT DEFAULT 'Thank you for your visit. Get well soon!',
  near_expiry_days INTEGER NOT NULL DEFAULT 90
);
CREATE TABLE IF NOT EXISTS companies (
  id {ID}, name TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS categories (
  id {ID}, name TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS medicines (
  id {ID}, name TEXT NOT NULL, generic_name TEXT DEFAULT '',
  strength TEXT DEFAULT '', dosage_form TEXT DEFAULT 'Tablet',
  med_type TEXT NOT NULL DEFAULT 'Medical',
  company_id INTEGER, category_id INTEGER, barcode TEXT DEFAULT '',
  rack TEXT DEFAULT '', pack_size INTEGER NOT NULL DEFAULT 1,
  strip_size INTEGER NOT NULL DEFAULT 1,
  reorder_level INTEGER NOT NULL DEFAULT 20,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batches (
  id {ID}, medicine_id INTEGER NOT NULL, batch_no TEXT NOT NULL,
  expiry_date TEXT NOT NULL, qty_units INTEGER NOT NULL DEFAULT 0,
  purchase_price {MONEY} NOT NULL DEFAULT 0, sale_price {MONEY} NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS suppliers (
  id {ID}, name TEXT NOT NULL, phone TEXT DEFAULT '', address TEXT DEFAULT '',
  opening_balance {MONEY} NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS customers (
  id {ID}, name TEXT NOT NULL, phone TEXT DEFAULT '', address TEXT DEFAULT '',
  opening_balance {MONEY} NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS purchases (
  id {ID}, invoice_no TEXT UNIQUE, supplier_id INTEGER NOT NULL,
  purchase_date TEXT NOT NULL, total {MONEY} NOT NULL DEFAULT 0,
  paid {MONEY} NOT NULL DEFAULT 0, notes TEXT DEFAULT '',
  created_by TEXT DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS purchase_items (
  id {ID}, purchase_id INTEGER NOT NULL, medicine_id INTEGER NOT NULL,
  batch_id INTEGER, batch_no TEXT NOT NULL, expiry_date TEXT NOT NULL,
  qty_units INTEGER NOT NULL, purchase_price {MONEY} NOT NULL,
  sale_price {MONEY} NOT NULL, line_total {MONEY} NOT NULL
);
CREATE TABLE IF NOT EXISTS sales (
  id {ID}, invoice_no TEXT UNIQUE, customer_id INTEGER,
  sale_date TEXT NOT NULL, subtotal {MONEY} NOT NULL DEFAULT 0,
  discount_type TEXT DEFAULT 'amount', discount_value {MONEY} NOT NULL DEFAULT 0,
  discount_amount {MONEY} NOT NULL DEFAULT 0, total {MONEY} NOT NULL DEFAULT 0,
  paid {MONEY} NOT NULL DEFAULT 0, due {MONEY} NOT NULL DEFAULT 0,
  cogs {MONEY} NOT NULL DEFAULT 0, created_by TEXT DEFAULT '',
  created_at TEXT NOT NULL, edited_at TEXT DEFAULT '',
  edited_by TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sale_items (
  id {ID}, sale_id INTEGER NOT NULL, medicine_id INTEGER NOT NULL,
  batch_id INTEGER NOT NULL, qty_units INTEGER NOT NULL,
  unit_label TEXT DEFAULT 'unit', unit_qty INTEGER NOT NULL DEFAULT 1,
  sale_price {MONEY} NOT NULL, line_total {MONEY} NOT NULL,
  cogs {MONEY} NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sale_returns (
  id {ID}, sale_id INTEGER NOT NULL, return_date TEXT NOT NULL,
  total_amount {MONEY} NOT NULL DEFAULT 0,
  due_adjusted {MONEY} NOT NULL DEFAULT 0,
  cash_refunded {MONEY} NOT NULL DEFAULT 0,
  reason TEXT DEFAULT '', created_by TEXT DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS return_items (
  id {ID}, return_id INTEGER NOT NULL, sale_item_id INTEGER NOT NULL,
  medicine_id INTEGER NOT NULL, batch_id INTEGER NOT NULL,
  qty_units INTEGER NOT NULL, amount {MONEY} NOT NULL,
  cogs {MONEY} NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS supplier_payments (
  id {ID}, supplier_id INTEGER NOT NULL, payment_date TEXT NOT NULL,
  amount {MONEY} NOT NULL, notes TEXT DEFAULT '', created_by TEXT DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS customer_payments (
  id {ID}, customer_id INTEGER NOT NULL, payment_date TEXT NOT NULL,
  amount {MONEY} NOT NULL, notes TEXT DEFAULT '', created_by TEXT DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS expenses (
  id {ID}, expense_date TEXT NOT NULL, category TEXT NOT NULL,
  amount {MONEY} NOT NULL, description TEXT DEFAULT '',
  created_by TEXT DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS import_log (
  id {ID}, kind TEXT NOT NULL, file_hash TEXT NOT NULL,
  filename TEXT DEFAULT '', imported_by TEXT DEFAULT '',
  imported_at TEXT NOT NULL, bills_created INTEGER NOT NULL DEFAULT 0,
  rows_ok INTEGER NOT NULL DEFAULT 0
);
"""

TABLES = ["users", "settings", "companies", "categories", "medicines", "batches",
          "suppliers", "customers", "purchases", "purchase_items", "sales",
          "sale_items", "sale_returns", "return_items", "supplier_payments",
          "customer_payments", "expenses", "import_log"]


def _table_columns(conn, table):
    if conn.pg:
        return {r["column_name"] for r in conn.fetchall(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name=?", (table,))}
    return {r["name"] for r in conn.fetchall(f"PRAGMA table_info({table})")}


def _migrate(conn):
    """Idempotent column migrations for databases created before a column
    existed. Safe on both SQLite and Postgres."""
    if "med_type" not in _table_columns(conn, "medicines"):
        conn.execute(
            "ALTER TABLE medicines ADD COLUMN med_type TEXT NOT NULL "
            "DEFAULT 'Medical'")
    sales_cols = _table_columns(conn, "sales")
    if "edited_at" not in sales_cols:
        conn.execute(
            "ALTER TABLE sales ADD COLUMN edited_at TEXT DEFAULT ''")
    if "edited_by" not in sales_cols:
        conn.execute(
            "ALTER TABLE sales ADD COLUMN edited_by TEXT DEFAULT ''")


def init_db(seed=True):
    conn = get_conn()
    try:
        id_type = "SERIAL PRIMARY KEY" if conn.pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
        money_type = "NUMERIC(12,2)" if conn.pg else "REAL"
        schema = SCHEMA.replace("{ID}", id_type).replace("{MONEY}", money_type)
        for stmt in schema.split(";"):
            stmt = stmt.strip()
            if stmt:
                conn.execute(stmt)
        _migrate(conn)
        conn.commit()
        if seed:
            from medical.seed import seed_demo
            seed_demo(conn)
            conn.commit()
    finally:
        conn.close()
