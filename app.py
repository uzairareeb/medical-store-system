"""Medical Store Management System — Flask entry point.

Local:  python app.py            (SQLite, demo data seeded on first run)
Vercel: DATABASE_URL (Neon Postgres) + SECRET_KEY env vars.
"""
import csv
import datetime as _dt
import io
import json
import os
from functools import wraps

from flask import (Flask, Response, abort, flash, jsonify, redirect,
                   render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from medical.core import (SaleError, available_qty, company_stock_stats,
                          create_purchase, create_return, create_sale,
                          customer_balance, customer_ledger, delete_purchase,
                          update_purchase, update_sale, days_until,
                          expiry_status, fmt_date, fmt_rs, money, now_iso,
                          parse_date, sales_profit, supplier_balance,
                          supplier_ledger, today, today_iso)
from medical.db import TABLES, get_conn, init_db
from medical.importer import (EXAMPLE_ROW, PURCHASES_TEMPLATE_HEADERS,
                              SALES_TEMPLATE_HEADERS, TEMPLATE_HEADERS,
                              apply_import,
                              clear_business_data, import_purchases_file,
                              import_sales_file, parse_rows,
                              purchases_template_xlsx, read_upload,
                              sales_template_xlsx)

MED_TYPES = ["Medical", "Vet"]

DOSAGE_FORMS = ["Tablet", "Capsule", "Syrup", "Injection", "Cream", "Ointment",
                "Drops", "Inhaler", "Sachet", "Other"]
EXPENSE_CATEGORIES = ["Rent", "Salary", "Utilities", "Transport", "Other"]


def create_app(seed=True):
    app = Flask(__name__)
    app.secret_key = os.environ.get("SECRET_KEY", "medical-store-dev-secret-change-me")
    app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024
    init_db(seed=seed and os.environ.get("MEDICAL_SEED", "1") != "0")

    # ---------- helpers ----------
    def conn():
        return get_conn()

    def current_user():
        if session.get("user_id"):
            return {"id": session["user_id"], "username": session.get("username"),
                    "role": session.get("role")}
        return None

    def login_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not session.get("user_id"):
                return redirect(url_for("login", next=request.path))
            return fn(*a, **kw)
        return wrapper

    def admin_required(fn):
        @wraps(fn)
        @login_required
        def wrapper(*a, **kw):
            if session.get("role") != "admin":
                abort(403)
            return fn(*a, **kw)
        return wrapper

    @app.context_processor
    def inject():
        c = conn()
        try:
            settings = c.fetchone("SELECT * FROM settings ORDER BY id LIMIT 1") or {}
        finally:
            c.close()
        return {"user": current_user(), "settings": settings,
                "rs": fmt_rs, "fdate": fmt_date, "today_iso": today_iso()}

    @app.errorhandler(403)
    def forbidden(_e):
        return render_template("error.html", code=403,
                               message="You do not have permission for this page. "
                                       "Admin access is required."), 403

    @app.errorhandler(404)
    def not_found(_e):
        return render_template("error.html", code=404,
                               message="Page not found."), 404

    def form_money(name, default=0):
        raw = (request.form.get(name) or "").strip()
        if raw == "":
            return money(default)
        try:
            return money(float(raw))
        except ValueError:
            raise ValueError(f"{name.replace('_', ' ').title()} must be a number.")

    def form_int(name, default=0):
        raw = (request.form.get(name) or "").strip()
        if raw == "":
            return default
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{name.replace('_', ' ').title()} must be a whole number.")

    # ---------- auth ----------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("user_id"):
            if not session.get("welcome_seen"):
                return redirect(url_for("welcome"))
            return redirect(url_for("dashboard"))
        if request.method == "POST":
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            c = conn()
            try:
                user = c.fetchone(
                    "SELECT * FROM users WHERE username=? AND active=1", (username,))
            finally:
                c.close()
            if user and check_password_hash(user["password_hash"], password):
                session.clear()
                session.update(user_id=user["id"], username=user["username"],
                               role=user["role"])
                # Full-screen welcome splash first, once per login. A safe
                # deep-link "next" is honoured after the splash button.
                nxt = request.args.get("next") or ""
                if (nxt.startswith("/") and not nxt.startswith("//")
                        and nxt not in ("/login", "/welcome")):
                    session["welcome_next"] = nxt
                return redirect(url_for("welcome"))
            flash("Invalid username or password.", "error")
        return render_template("login.html")

    @app.route("/welcome")
    @login_required
    def welcome():
        if session.get("welcome_seen"):
            return redirect(url_for("dashboard"))
        return render_template("welcome.html")

    @app.route("/welcome/enter", methods=["POST"])
    @login_required
    def welcome_enter():
        session["welcome_seen"] = True
        nxt = session.pop("welcome_next", "")
        if nxt.startswith("/") and not nxt.startswith("//"):
            return redirect(nxt)
        return redirect(url_for("dashboard"))

    @app.route("/logout")
    def logout():
        session.clear()
        flash("Logged out.", "success")
        return redirect(url_for("login"))

    @app.route("/")
    @login_required
    def dashboard():
        c = conn()
        try:
            t = today_iso()
            month_start = t[:8] + "01"
            settings = c.fetchone("SELECT * FROM settings ORDER BY id LIMIT 1") or {}
            near_days = int(settings.get("near_expiry_days") or 90)
            today_stats = sales_profit(c, t, t)
            month_stats = sales_profit(c, month_start, t)
            batches = c.fetchall(
                "SELECT b.*, m.name AS med_name, m.reorder_level FROM batches b "
                "JOIN medicines m ON m.id=b.medicine_id WHERE b.qty_units>0")
            stock_value = money(sum(int(b["qty_units"]) * money(b["purchase_price"])
                                    for b in batches))
            expired = [b for b in batches if days_until(b["expiry_date"]) < 0]
            exp30 = [b for b in batches if 0 <= days_until(b["expiry_date"]) <= 30]
            exp_near = [b for b in batches
                        if 0 <= days_until(b["expiry_date"]) <= near_days]
            meds = c.fetchall("SELECT id, name, reorder_level FROM medicines "
                              "WHERE active=1")
            low_stock = []
            for m in meds:
                q = available_qty(c, m["id"])
                if q <= int(m["reorder_level"] or 0):
                    low_stock.append({**m, "qty": q})
            receivables = money(sum(
                customer_balance(c, r["id"]) for r in
                c.fetchall("SELECT id FROM customers WHERE active=1")))
            payables = money(sum(
                supplier_balance(c, r["id"]) for r in
                c.fetchall("SELECT id FROM suppliers WHERE active=1")))
            recent = c.fetchall(
                "SELECT s.*, cu.name AS customer_name FROM sales s "
                "LEFT JOIN customers cu ON cu.id=s.customer_id "
                "ORDER BY s.id DESC LIMIT 8")
            chart = []
            for i in range(6, -1, -1):
                d = (today() - _dt.timedelta(days=i)).isoformat()
                row = c.fetchone(
                    "SELECT COALESCE(SUM(total),0) AS s FROM sales WHERE sale_date=?",
                    (d,))
                chart.append({"date": d, "label": fmt_date(d)[:6],
                              "amount": money(row["s"])})
            chart_max = max([x["amount"] for x in chart] + [1])
            for x in chart:
                x["pct"] = round(x["amount"] / chart_max * 100)
            return render_template(
                "dashboard.html", today_stats=today_stats, month_stats=month_stats,
                stock_value=stock_value, low_stock=low_stock,
                expired_count=len(expired), exp30_count=len(exp30),
                near_count=len(exp_near), near_days=near_days,
                receivables=receivables, payables=payables, recent=recent,
                chart=chart)
        finally:
            c.close()

    # ---------- medicines ----------
    @app.route("/medicines")
    @login_required
    def medicines():
        q = (request.args.get("q") or "").strip()
        company_id = request.args.get("company_id") or ""
        category_id = request.args.get("category_id") or ""
        med_type = request.args.get("type") or ""
        c = conn()
        try:
            rows = c.fetchall(
                "SELECT m.*, co.name AS company_name, ca.name AS category_name "
                "FROM medicines m LEFT JOIN companies co ON co.id=m.company_id "
                "LEFT JOIN categories ca ON ca.id=m.category_id "
                "WHERE m.active=1 ORDER BY m.name")
            result = []
            for m in rows:
                if q and q.lower() not in " ".join(
                        str(m.get(k) or "") for k in
                        ("name", "generic_name", "barcode", "strength")).lower():
                    continue
                if company_id and str(m["company_id"]) != company_id:
                    continue
                if category_id and str(m["category_id"]) != category_id:
                    continue
                if med_type and (m.get("med_type") or "Medical") != med_type:
                    continue
                m["stock_qty"] = available_qty(c, m["id"])
                result.append(m)
            return render_template(
                "medicines.html", medicines=result, q=q,
                companies=c.fetchall("SELECT * FROM companies ORDER BY name"),
                categories=c.fetchall("SELECT * FROM categories ORDER BY name"),
                company_id=company_id, category_id=category_id,
                med_type=med_type, med_types=MED_TYPES)
        finally:
            c.close()

    def _medicine_form_data(c):
        return {"companies": c.fetchall("SELECT * FROM companies ORDER BY name"),
                "categories": c.fetchall("SELECT * FROM categories ORDER BY name"),
                "forms": DOSAGE_FORMS, "med_types": MED_TYPES}

    def _save_medicine(c, med_id=None):
        name = (request.form.get("name") or "").strip()
        if not name:
            raise ValueError("Medicine name is required.")
        pack = form_int("pack_size", 1)
        strip = form_int("strip_size", 1)
        if pack < 1 or strip < 1:
            raise ValueError("Pack size and strip size must be at least 1.")
        if strip > pack and pack != 1:
            raise ValueError("Strip size cannot be larger than pack size.")
        med_type = request.form.get("med_type") or "Medical"
        if med_type not in MED_TYPES:
            raise ValueError("Type must be Medical or Vet.")
        vals = (name, (request.form.get("generic_name") or "").strip(),
                (request.form.get("strength") or "").strip(),
                request.form.get("dosage_form") or "Tablet", med_type,
                form_int("company_id") or None, form_int("category_id") or None,
                (request.form.get("barcode") or "").strip(),
                (request.form.get("rack") or "").strip(), pack, strip,
                max(0, form_int("reorder_level", 20)))
        if med_id:
            c.execute(
                "UPDATE medicines SET name=?, generic_name=?, strength=?, "
                "dosage_form=?, med_type=?, company_id=?, category_id=?, "
                "barcode=?, rack=?, pack_size=?, strip_size=?, "
                "reorder_level=? WHERE id=?",
                vals + (med_id,))
            return med_id
        return c.insert(
            "INSERT INTO medicines (name, generic_name, strength, dosage_form, "
            "med_type, company_id, category_id, barcode, rack, pack_size, "
            "strip_size, reorder_level, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            vals + (now_iso(),))

    @app.route("/medicines/new", methods=["GET", "POST"])
    @admin_required
    def medicine_new():
        c = conn()
        try:
            if request.method == "POST":
                try:
                    _save_medicine(c)
                    c.commit()
                    flash("Medicine added.", "success")
                    return redirect(url_for("medicines"))
                except ValueError as e:
                    c.rollback()
                    flash(str(e), "error")
            return render_template("medicine_form.html", med=None,
                                   **_medicine_form_data(c))
        finally:
            c.close()

    @app.route("/medicines/<int:med_id>/edit", methods=["GET", "POST"])
    @admin_required
    def medicine_edit(med_id):
        c = conn()
        try:
            med = c.fetchone("SELECT * FROM medicines WHERE id=?", (med_id,))
            if not med:
                abort(404)
            if request.method == "POST":
                try:
                    _save_medicine(c, med_id)
                    c.commit()
                    flash("Medicine updated.", "success")
                    return redirect(url_for("medicines"))
                except ValueError as e:
                    c.rollback()
                    flash(str(e), "error")
            return render_template("medicine_form.html", med=med,
                                   **_medicine_form_data(c))
        finally:
            c.close()

    @app.route("/medicines/<int:med_id>/delete", methods=["POST"])
    @admin_required
    def medicine_delete(med_id):
        c = conn()
        try:
            c.execute("UPDATE medicines SET active=0 WHERE id=?", (med_id,))
            c.commit()
            flash("Medicine removed from active list.", "success")
        finally:
            c.close()
        return redirect(url_for("medicines"))

    @app.route("/medicines/import", methods=["GET", "POST"])
    @admin_required
    def medicine_import():
        errors, summary, skipped = [], None, 0
        if request.method == "POST":
            upload = request.files.get("file")
            if not upload or not upload.filename:
                errors = [(0, "Please choose an .xlsx or .csv file.")]
            else:
                try:
                    rows = read_upload(upload.filename, upload.read())
                    records, errors, skipped = parse_rows(rows)
                except ValueError as e:
                    records, errors = [], [(0, str(e))]
                if not errors:
                    c = conn()
                    try:
                        summary = apply_import(c, records)
                        c.commit()
                    except Exception:
                        c.rollback()
                        raise
                    finally:
                        c.close()
                    flash(
                        "Import complete: {medicines_added} medicine(s) added, "
                        "{medicines_reused} existing medicine(s) reused, "
                        "{batches_added} batch(es) added"
                        "{merged}, {units_added} units of stock added"
                        "{skip}.".format(
                            merged=(f", {summary['batches_merged']} batch(es) "
                                    "merged into existing stock"
                                    if summary["batches_merged"] else ""),
                            skip=(f", {skipped} EXAMPLE row(s) skipped"
                                  if skipped else ""),
                            **summary), "success")
                    return redirect(url_for("medicines"))
                flash("Import failed — nothing was imported. Fix the rows "
                      "below and upload again.", "error")
        return render_template("medicine_import.html", errors=errors,
                               headers=TEMPLATE_HEADERS)

    @app.route("/medicines/import/template.csv")
    @admin_required
    def medicine_import_template():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(TEMPLATE_HEADERS)
        writer.writerow(EXAMPLE_ROW)
        return Response(
            "﻿" + buf.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition":
                     "attachment; filename=medicines-import-template.csv"})

    @app.route("/masters", methods=["GET", "POST"])
    @admin_required
    def masters():
        c = conn()
        try:
            if request.method == "POST":
                kind = request.form.get("kind")
                action = request.form.get("action")
                table = "companies" if kind == "company" else "categories"
                if action == "add":
                    name = (request.form.get("name") or "").strip()
                    if not name:
                        flash("Name is required.", "error")
                    elif c.fetchone(f"SELECT id FROM {table} WHERE name=?", (name,)):
                        flash("Already exists.", "error")
                    else:
                        c.execute(f"INSERT INTO {table} (name) VALUES (?)", (name,))
                        c.commit()
                        flash("Added.", "success")
                elif action == "delete":
                    item_id = form_int("item_id")
                    col = "company_id" if kind == "company" else "category_id"
                    used = c.fetchone(
                        f"SELECT COUNT(*) AS n FROM medicines WHERE {col}=?",
                        (item_id,))
                    if int(used["n"] or 0) > 0:
                        flash("Cannot delete: medicines are using it.", "error")
                    else:
                        c.execute(f"DELETE FROM {table} WHERE id=?", (item_id,))
                        c.commit()
                        flash("Deleted.", "success")
                return redirect(url_for("masters"))
            return render_template(
                "masters.html",
                companies=company_stock_stats(c),
                categories=c.fetchall(
                    "SELECT ca.id, ca.name, "
                    "(SELECT COUNT(*) FROM medicines m "
                    " WHERE m.category_id=ca.id) AS medicines_count "
                    "FROM categories ca ORDER BY ca.name"))
        finally:
            c.close()

    # ---------- stock ----------
    @app.route("/stock")
    @login_required
    def stock():
        q = (request.args.get("q") or "").strip().lower()
        filt = request.args.get("filter") or "all"
        c = conn()
        try:
            settings = c.fetchone("SELECT * FROM settings ORDER BY id LIMIT 1") or {}
            near_days = int(settings.get("near_expiry_days") or 90)
            rows = c.fetchall(
                "SELECT b.*, m.name AS med_name, m.strength, m.rack, "
                "m.reorder_level FROM batches b JOIN medicines m ON m.id=b.medicine_id "
                "ORDER BY b.expiry_date ASC, m.name")
            result = []
            for b in rows:
                status, label = expiry_status(b["expiry_date"], near_days)
                b["status"], b["status_label"] = status, label
                b["value"] = money(int(b["qty_units"]) * money(b["purchase_price"]))
                if q and q not in (b["med_name"] + " " + b["batch_no"]).lower():
                    continue
                if filt == "expired" and status != "expired":
                    continue
                if filt == "near" and status not in ("critical", "near"):
                    continue
                if filt == "in" and int(b["qty_units"]) <= 0:
                    continue
                result.append(b)
            return render_template("stock.html", batches=result, q=q, filt=filt,
                                   near_days=near_days)
        finally:
            c.close()

    # ---------- suppliers / customers (parties) ----------
    def _party_routes(kind):
        table = "suppliers" if kind == "supplier" else "customers"
        balance_fn = supplier_balance if kind == "supplier" else customer_balance
        return table, balance_fn

    @app.route("/suppliers")
    @admin_required
    def suppliers():
        return _party_list("supplier")

    @app.route("/customers")
    @login_required
    def customers():
        return _party_list("customer")

    def _party_list(kind):
        table, _ = _party_routes(kind)
        ledger_fn = supplier_ledger if kind == "supplier" else customer_ledger
        q = (request.args.get("q") or "").strip().lower()
        c = conn()
        try:
            rows = c.fetchall(f"SELECT * FROM {table} WHERE active=1 ORDER BY name")
            if q:
                rows = [r for r in rows if q in
                        (r["name"] + " " + (r["phone"] or "")).lower()]
            for r in rows:
                s = ledger_fn(c, r["id"])["summary"]
                r["total_in"] = (s["total_purchased"] if kind == "supplier"
                                 else s["total_sales"])
                r["total_out"] = (s["total_paid"] if kind == "supplier"
                                  else s["cash_received"])
                r["balance"] = s["balance"]
            totals = {k: money(sum(r[k] for r in rows))
                      for k in ("total_in", "total_out", "balance")}
            return render_template("parties.html", kind=kind, parties=rows,
                                   q=q, totals=totals)
        finally:
            c.close()

    @app.route("/suppliers/new", methods=["GET", "POST"])
    @admin_required
    def supplier_new():
        return _party_save("supplier")

    @app.route("/customers/new", methods=["GET", "POST"])
    @login_required
    def customer_new():
        return _party_save("customer")

    @app.route("/suppliers/<int:party_id>/edit", methods=["GET", "POST"])
    @admin_required
    def supplier_edit(party_id):
        return _party_save("supplier", party_id)

    @app.route("/customers/<int:party_id>/edit", methods=["GET", "POST"])
    @login_required
    def customer_edit(party_id):
        return _party_save("customer", party_id)

    def _party_save(kind, party_id=None):
        table, _ = _party_routes(kind)
        c = conn()
        try:
            party = None
            if party_id:
                party = c.fetchone(f"SELECT * FROM {table} WHERE id=?", (party_id,))
                if not party:
                    abort(404)
            if request.method == "POST":
                name = (request.form.get("name") or "").strip()
                if not name:
                    flash("Name is required.", "error")
                else:
                    try:
                        vals = (name, (request.form.get("phone") or "").strip(),
                                (request.form.get("address") or "").strip(),
                                form_money("opening_balance"))
                    except ValueError as e:
                        flash(str(e), "error")
                        return render_template("party_form.html", kind=kind,
                                               party=party)
                    if party_id:
                        c.execute(
                            f"UPDATE {table} SET name=?, phone=?, address=?, "
                            "opening_balance=? WHERE id=?", vals + (party_id,))
                    else:
                        party_id = c.insert(
                            f"INSERT INTO {table} (name, phone, address, "
                            "opening_balance, created_at) VALUES (?,?,?,?,?)",
                            vals + (now_iso(),))
                    c.commit()
                    flash(f"{kind.title()} saved.", "success")
                    return redirect(url_for(f"{kind}_detail", party_id=party_id))
            return render_template("party_form.html", kind=kind, party=party)
        finally:
            c.close()

    @app.route("/suppliers/<int:party_id>")
    @admin_required
    def supplier_detail(party_id):
        return _party_detail("supplier", party_id)

    @app.route("/customers/<int:party_id>")
    @login_required
    def customer_detail(party_id):
        return _party_detail("customer", party_id)

    def _party_detail(kind, party_id):
        table, _ = _party_routes(kind)
        ledger_fn = supplier_ledger if kind == "supplier" else customer_ledger
        c = conn()
        try:
            party = c.fetchone(f"SELECT * FROM {table} WHERE id=?", (party_id,))
            if not party:
                abort(404)
            ledger = ledger_fn(c, party_id)
            for e in ledger["entries"]:
                if e["ref_type"] == "purchase":
                    e["link"] = url_for("purchase_detail",
                                        purchase_id=e["ref_id"])
                elif e["ref_type"] == "sale":
                    e["link"] = url_for("receipt", sale_id=e["ref_id"])
                else:
                    e["link"] = None
            return render_template("party_detail.html", kind=kind, party=party,
                                   entries=ledger["entries"],
                                   summary=ledger["summary"],
                                   balance=ledger["summary"]["balance"])
        finally:
            c.close()

    @app.route("/suppliers/<int:party_id>/pay", methods=["POST"])
    @admin_required
    def supplier_pay(party_id):
        return _party_pay("supplier", party_id)

    @app.route("/customers/<int:party_id>/pay", methods=["POST"])
    @login_required
    def customer_pay(party_id):
        return _party_pay("customer", party_id)

    def _party_pay(kind, party_id):
        table, _ = _party_routes(kind)
        c = conn()
        try:
            if not c.fetchone(f"SELECT id FROM {table} WHERE id=?", (party_id,)):
                abort(404)
            try:
                amount = form_money("amount")
                if amount <= 0:
                    raise ValueError("Amount must be greater than zero.")
                pay_date = parse_date(request.form.get("payment_date") or today_iso(),
                                      "Payment date")
            except ValueError as e:
                flash(str(e), "error")
                return redirect(url_for(f"{kind}_detail", party_id=party_id))
            c.execute(
                f"INSERT INTO {kind}_payments ({kind}_id, payment_date, amount, "
                "notes, created_by, created_at) VALUES (?,?,?,?,?,?)",
                (party_id, pay_date, amount,
                 (request.form.get("notes") or "").strip(),
                 session.get("username"), now_iso()))
            c.commit()
            flash("Payment recorded.", "success")
            return redirect(url_for(f"{kind}_detail", party_id=party_id))
        finally:
            c.close()

    # ---------- purchases ----------
    def parse_purchase_form(c):
        """Returns (items_for_core, form_rows) from the submitted form.
        form_rows preserve the user's input for re-rendering on error."""
        med_ids = request.form.getlist("medicine_id")
        items, rows = [], []
        for i, mid in enumerate(med_ids):
            def val(name, default=""):
                vals = request.form.getlist(name)
                return vals[i] if i < len(vals) else default
            row = {"medicine_id": mid, "batch_no": val("batch_no"),
                   "expiry_date": val("expiry_date"), "qty": val("qty", "1"),
                   "unit": val("unit", "unit"),
                   "purchase_price": val("purchase_price", "0"),
                   "sale_price": val("sale_price", "0")}
            rows.append(row)
            if not mid:
                continue
            med = c.fetchone("SELECT * FROM medicines WHERE id=?", (int(mid),))
            if not med:
                raise ValueError("Selected medicine not found.")
            try:
                qty = int(row["qty"] or 0)
            except ValueError:
                raise ValueError("Quantity must be a whole number.")
            mult = {"pack": med["pack_size"],
                    "strip": med["strip_size"]}.get(row["unit"], 1)
            items.append({
                "medicine_id": int(mid), "batch_no": row["batch_no"],
                "expiry_date": row["expiry_date"],
                "qty_units": qty * int(mult or 1),
                "purchase_price": row["purchase_price"],
                "sale_price": row["sale_price"]})
        return items, rows

    def purchase_form_context(c, purchase=None, rows=None, form=None):
        return {
            "suppliers": c.fetchall(
                "SELECT * FROM suppliers WHERE active=1 OR id=? ORDER BY name",
                (purchase["supplier_id"] if purchase else -1,)),
            "medicines": c.fetchall(
                "SELECT * FROM medicines WHERE active=1 ORDER BY name"),
            "purchase": purchase,
            "rows": rows or [],
            "form": form or {},
        }

    @app.route("/purchases")
    @admin_required
    def purchases():
        c = conn()
        try:
            rows = c.fetchall(
                "SELECT p.*, s.name AS supplier_name FROM purchases p "
                "JOIN suppliers s ON s.id=p.supplier_id ORDER BY p.id DESC")
            for r in rows:
                r["due"] = money(money(r["total"]) - money(r["paid"]))
            return render_template("purchases.html", purchases=rows)
        finally:
            c.close()

    @app.route("/purchases/new", methods=["GET", "POST"])
    @admin_required
    def purchase_new():
        c = conn()
        try:
            if request.method == "POST":
                rows, form = [], {}
                try:
                    items, rows = parse_purchase_form(c)
                    form = {"supplier_id": request.form.get("supplier_id"),
                            "purchase_date": request.form.get("purchase_date"),
                            "paid": request.form.get("paid"),
                            "notes": request.form.get("notes")}
                    purchase_id = create_purchase(
                        c, form_int("supplier_id"),
                        parse_date(request.form.get("purchase_date"), "Purchase date"),
                        items, paid=form_money("paid"),
                        notes=(request.form.get("notes") or "").strip(),
                        created_by=session.get("username"))
                    c.commit()
                    flash("Purchase saved and stock updated.", "success")
                    return redirect(url_for("purchase_detail",
                                            purchase_id=purchase_id))
                except (ValueError, IndexError) as e:
                    c.rollback()
                    flash(str(e) or "Please check the purchase form.", "error")
                    return render_template(
                        "purchase_form.html",
                        **purchase_form_context(c, rows=rows, form=form))
            return render_template("purchase_form.html",
                                   **purchase_form_context(c))
        finally:
            c.close()

    @app.route("/purchases/<int:purchase_id>")
    @admin_required
    def purchase_detail(purchase_id):
        c = conn()
        try:
            purchase = c.fetchone(
                "SELECT p.*, s.name AS supplier_name FROM purchases p "
                "JOIN suppliers s ON s.id=p.supplier_id WHERE p.id=?",
                (purchase_id,))
            if not purchase:
                abort(404)
            items = c.fetchall(
                "SELECT pi.*, m.name AS med_name, m.strength FROM purchase_items pi "
                "JOIN medicines m ON m.id=pi.medicine_id WHERE pi.purchase_id=?",
                (purchase_id,))
            return render_template("purchase_detail.html", purchase=purchase,
                                   items=items)
        finally:
            c.close()

    @app.route("/purchases/<int:purchase_id>/edit", methods=["GET", "POST"])
    @admin_required
    def purchase_edit(purchase_id):
        c = conn()
        try:
            purchase = c.fetchone("SELECT * FROM purchases WHERE id=?",
                                  (purchase_id,))
            if not purchase:
                abort(404)
            if request.method == "POST":
                rows, form = [], {}
                try:
                    items, rows = parse_purchase_form(c)
                    form = {"supplier_id": request.form.get("supplier_id"),
                            "purchase_date": request.form.get("purchase_date"),
                            "paid": request.form.get("paid"),
                            "notes": request.form.get("notes")}
                    update_purchase(
                        c, purchase_id, form_int("supplier_id"),
                        parse_date(request.form.get("purchase_date"), "Purchase date"),
                        items, paid=form_money("paid"),
                        notes=(request.form.get("notes") or "").strip())
                    c.commit()
                    flash("Purchase updated — stock and supplier balance "
                          "adjusted.", "success")
                    return redirect(url_for("purchase_detail",
                                            purchase_id=purchase_id))
                except (ValueError, IndexError) as e:
                    c.rollback()
                    flash(str(e) or "Please check the purchase form.", "error")
                    return render_template(
                        "purchase_form.html",
                        **purchase_form_context(c, purchase=purchase,
                                                rows=rows, form=form))
            items = c.fetchall(
                "SELECT * FROM purchase_items WHERE purchase_id=? ORDER BY id",
                (purchase_id,))
            rows = [{"medicine_id": i["medicine_id"], "batch_no": i["batch_no"],
                     "expiry_date": str(i["expiry_date"])[:10],
                     "qty": i["qty_units"], "unit": "unit",
                     "purchase_price": money(i["purchase_price"]),
                     "sale_price": money(i["sale_price"])} for i in items]
            return render_template(
                "purchase_form.html",
                **purchase_form_context(c, purchase=purchase, rows=rows))
        finally:
            c.close()

    @app.route("/purchases/<int:purchase_id>/delete", methods=["POST"])
    @admin_required
    def purchase_delete(purchase_id):
        c = conn()
        try:
            purchase = c.fetchone("SELECT invoice_no FROM purchases WHERE id=?",
                                  (purchase_id,))
            if not purchase:
                abort(404)
            try:
                delete_purchase(c, purchase_id)
                c.commit()
                flash(f"Purchase {purchase['invoice_no']} deleted — stock and "
                      "supplier balance reversed.", "success")
                return redirect(url_for("purchases"))
            except ValueError as e:
                c.rollback()
                flash(str(e), "error")
                return redirect(url_for("purchase_detail",
                                        purchase_id=purchase_id))
        finally:
            c.close()

    # ---------- POS / sales ----------
    @app.route("/pos")
    @login_required
    def pos():
        c = conn()
        try:
            return render_template(
                "pos.html",
                customers=c.fetchall(
                    "SELECT * FROM customers WHERE active=1 ORDER BY name"))
        finally:
            c.close()

    @app.route("/api/medicines/search")
    @login_required
    def api_medicine_search():
        q = (request.args.get("q") or "").strip()
        med_type = request.args.get("type") or ""
        c = conn()
        try:
            rows = c.fetchall(
                "SELECT m.*, co.name AS company_name FROM medicines m "
                "LEFT JOIN companies co ON co.id=m.company_id WHERE m.active=1 "
                "ORDER BY m.name")
            out = []
            for m in rows:
                if med_type and (m.get("med_type") or "Medical") != med_type:
                    continue
                hay = " ".join(str(m.get(k) or "") for k in
                               ("name", "generic_name", "barcode", "strength")).lower()
                if q and q.lower() not in hay:
                    continue
                batches = c.fetchall(
                    "SELECT * FROM batches WHERE medicine_id=? AND qty_units>0 "
                    "AND (expiry_date='' OR expiry_date>=?) "
                    "ORDER BY CASE WHEN expiry_date='' THEN 1 ELSE 0 END, "
                    "expiry_date ASC, id ASC",
                    (m["id"], today_iso()))
                qty = sum(int(b["qty_units"]) for b in batches)
                out.append({
                    "id": m["id"], "name": m["name"], "generic": m["generic_name"],
                    "strength": m["strength"], "form": m["dosage_form"],
                    "type": m.get("med_type") or "Medical",
                    "company": m["company_name"], "barcode": m["barcode"],
                    "rack": m["rack"], "pack_size": m["pack_size"],
                    "strip_size": m["strip_size"], "stock": qty,
                    "sale_price": money(batches[0]["sale_price"]) if batches else 0,
                    "exact_barcode": bool(q) and (m["barcode"] or "") == q})
                if len(out) >= 30:
                    break
            return jsonify(out)
        finally:
            c.close()

    @app.route("/pos/checkout", methods=["POST"])
    @login_required
    def pos_checkout():
        data = request.get_json(silent=True) or {}
        c = conn()
        try:
            sale_id = create_sale(
                c, data.get("items") or [],
                customer_id=data.get("customer_id") or None,
                discount_type=data.get("discount_type") or "amount",
                discount_value=data.get("discount_value") or 0,
                paid=data.get("paid"),
                created_by=session.get("username"))
            c.commit()
            sale = c.fetchone("SELECT invoice_no, total, due FROM sales WHERE id=?",
                              (sale_id,))
            return jsonify({"ok": True, "sale_id": sale_id,
                            "invoice_no": sale["invoice_no"],
                            "total": money(sale["total"]), "due": money(sale["due"]),
                            "receipt_url": url_for("receipt", sale_id=sale_id)})
        except SaleError as e:
            c.rollback()
            return jsonify({"ok": False, "error": str(e)}), 400
        finally:
            c.close()

    @app.route("/sales")
    @login_required
    def sales():
        q = (request.args.get("q") or "").strip().lower()
        date_from = request.args.get("from") or ""
        date_to = request.args.get("to") or ""
        c = conn()
        try:
            rows = c.fetchall(
                "SELECT s.*, cu.name AS customer_name FROM sales s "
                "LEFT JOIN customers cu ON cu.id=s.customer_id ORDER BY s.id DESC")
            result = []
            for s in rows:
                if date_from and str(s["sale_date"]) < date_from:
                    continue
                if date_to and str(s["sale_date"]) > date_to:
                    continue
                if q and q not in ((s["invoice_no"] or "") + " " +
                                   (s["customer_name"] or "walk-in")).lower():
                    continue
                result.append(s)
            return render_template("sales.html", sales=result, q=q,
                                   date_from=date_from, date_to=date_to,
                                   total=money(sum(money(s["total"])
                                                   for s in result)))
        finally:
            c.close()

    @app.route("/sales/<int:sale_id>/receipt")
    @login_required
    def receipt(sale_id):
        c = conn()
        try:
            sale = c.fetchone(
                "SELECT s.*, cu.name AS customer_name, cu.phone AS customer_phone "
                "FROM sales s LEFT JOIN customers cu ON cu.id=s.customer_id "
                "WHERE s.id=?", (sale_id,))
            if not sale:
                abort(404)
            items = c.fetchall(
                "SELECT si.*, m.name AS med_name, m.strength, b.batch_no, "
                "b.expiry_date FROM sale_items si "
                "JOIN medicines m ON m.id=si.medicine_id "
                "JOIN batches b ON b.id=si.batch_id WHERE si.sale_id=?", (sale_id,))
            returns = c.fetchall(
                "SELECT * FROM sale_returns WHERE sale_id=? ORDER BY id", (sale_id,))
            style = request.args.get("style") or "thermal"
            autoprint = request.args.get("autoprint") == "1"
            return render_template("receipt.html", sale=sale, items=items,
                                   returns=returns, style=style,
                                   autoprint=autoprint)
        finally:
            c.close()

    # ---------- Excel auto-import: sales & purchases (Admin) ----------
    def _txn_import_page(kind):
        report = None
        if request.method == "POST":
            upload = request.files.get("file")
            if not upload or not upload.filename:
                flash("Please choose an .xlsx or .csv file.", "error")
            else:
                c = conn()
                try:
                    fn = (import_sales_file if kind == "sales"
                          else import_purchases_file)
                    report = fn(
                        c, upload.filename, upload.read(),
                        created_by=session.get("username"),
                        allow_duplicate=bool(
                            request.form.get("allow_duplicate")))
                except ValueError as e:
                    c.rollback()
                    flash(str(e), "error")
                finally:
                    c.close()
                if report and not report["duplicate"]:
                    if report["bills_created"]:
                        flash(
                            f"Import complete: {report['bills_created']} "
                            f"bill(s) created, {report['rows_ok']} row(s) "
                            "imported"
                            + (f", {report['rows_failed']} row(s) had "
                               "problems (see report below)"
                               if report["rows_failed"] else "")
                            + ".", "success")
                    else:
                        flash("No bills were imported — see the report "
                              "below.", "error")
        headers = (SALES_TEMPLATE_HEADERS if kind == "sales"
                   else PURCHASES_TEMPLATE_HEADERS)
        return render_template("txn_import.html", kind=kind, report=report,
                               headers=headers)

    @app.route("/sales/import", methods=["GET", "POST"])
    @admin_required
    def sales_import():
        return _txn_import_page("sales")

    @app.route("/purchases/import", methods=["GET", "POST"])
    @admin_required
    def purchases_import():
        return _txn_import_page("purchases")

    @app.route("/sales/import/template.xlsx")
    @admin_required
    def sales_import_template():
        return Response(
            sales_template_xlsx(),
            mimetype="application/vnd.openxmlformats-officedocument"
                     ".spreadsheetml.sheet",
            headers={"Content-Disposition":
                     "attachment; filename=Sales-Import-Template.xlsx"})

    @app.route("/purchases/import/template.xlsx")
    @admin_required
    def purchases_import_template():
        return Response(
            purchases_template_xlsx(),
            mimetype="application/vnd.openxmlformats-officedocument"
                     ".spreadsheetml.sheet",
            headers={"Content-Disposition":
                     "attachment; "
                     "filename=Purchases-Import-Template.xlsx"})

    # ---------- Bill edit (Admin + Cashier: price less at counter) ----------
    @app.route("/sales/<int:sale_id>/edit", methods=["GET", "POST"])
    @login_required
    def sale_edit(sale_id):
        c = conn()
        try:
            sale = c.fetchone(
                "SELECT s.*, cu.name AS customer_name FROM sales s "
                "LEFT JOIN customers cu ON cu.id=s.customer_id "
                "WHERE s.id=?", (sale_id,))
            if not sale:
                abort(404)
            returns = c.fetchall(
                "SELECT * FROM sale_returns WHERE sale_id=? ORDER BY id",
                (sale_id,))
            if request.method == "POST" and not returns:
                try:
                    items = []
                    med_ids = request.form.getlist("medicine_id")
                    qtys = request.form.getlist("qty_units")
                    prices = request.form.getlist("price")
                    for i, mid in enumerate(med_ids):
                        if not mid:
                            continue
                        try:
                            qty = int(qtys[i]) if i < len(qtys) else 0
                            price = float(prices[i]) if i < len(prices) else 0
                        except ValueError:
                            raise SaleError(
                                "Quantity must be a whole number and price "
                                "a number. Nothing was changed.")
                        items.append({"medicine_id": int(mid),
                                      "qty_units": qty, "price": price})
                    customer_id = form_int("customer_id") or None
                    update_sale(
                        c, sale_id, items, customer_id=customer_id,
                        discount_type=request.form.get("discount_type")
                        or "amount",
                        discount_value=form_money("discount_value"),
                        paid=(form_money("paid")
                              if (request.form.get("paid") or "").strip()
                              else None),
                        edited_by=session.get("username"))
                    c.commit()
                    flash(f"Bill {sale['invoice_no']} updated — stock, "
                          "totals and customer balance adjusted. "
                          "Reprint the receipt if needed.", "success")
                    return redirect(url_for("receipt", sale_id=sale_id))
                except (SaleError, ValueError) as e:
                    c.rollback()
                    flash(str(e), "error")
            raw_items = c.fetchall(
                "SELECT si.medicine_id, m.name AS med_name, m.strength, "
                "si.sale_price, si.qty_units FROM sale_items si "
                "JOIN medicines m ON m.id=si.medicine_id "
                "WHERE si.sale_id=? ORDER BY si.id", (sale_id,))
            merged_items = {}
            for i in raw_items:  # batch splits of one line become one row
                key = (i["medicine_id"], money(i["sale_price"]))
                if key not in merged_items:
                    merged_items[key] = {
                        "medicine_id": i["medicine_id"],
                        "name": i["med_name"], "strength": i["strength"],
                        "qty_units": 0, "price": money(i["sale_price"])}
                merged_items[key]["qty_units"] += int(i["qty_units"])
            items = list(merged_items.values())
            return render_template(
                "bill_edit.html", sale=sale, items=items, returns=returns,
                customers=c.fetchall(
                    "SELECT * FROM customers WHERE active=1 OR id=? "
                    "ORDER BY name", (sale["customer_id"] or -1,)))
        finally:
            c.close()

    # ---------- returns ----------
    @app.route("/returns", methods=["GET", "POST"])
    @login_required
    def returns():
        c = conn()
        try:
            invoice = (request.args.get("invoice") or "").strip()
            sale, items = None, []
            if request.method == "POST":
                try:
                    sale_id = form_int("sale_id")
                    return_items = []
                    for item_id in request.form.getlist("sale_item_id"):
                        qty = request.form.get(f"return_qty_{item_id}") or 0
                        return_items.append({"sale_item_id": int(item_id),
                                             "qty_units": int(qty or 0)})
                    create_return(c, sale_id, return_items,
                                  reason=(request.form.get("reason") or "").strip(),
                                  created_by=session.get("username"))
                    c.commit()
                    flash("Return recorded. Stock restocked to original batch.",
                          "success")
                    return redirect(url_for("receipt", sale_id=sale_id))
                except (ValueError, SaleError) as e:
                    c.rollback()
                    flash(str(e), "error")
                    invoice = request.form.get("invoice") or invoice
            if invoice:
                sale = c.fetchone(
                    "SELECT s.*, cu.name AS customer_name FROM sales s "
                    "LEFT JOIN customers cu ON cu.id=s.customer_id "
                    "WHERE s.invoice_no=?", (invoice,))
                if not sale:
                    flash("Invoice not found.", "error")
                else:
                    items = c.fetchall(
                        "SELECT si.*, m.name AS med_name, m.strength, b.batch_no, "
                        "b.expiry_date, COALESCE((SELECT SUM(ri.qty_units) FROM "
                        "return_items ri WHERE ri.sale_item_id=si.id),0) AS returned "
                        "FROM sale_items si JOIN medicines m ON m.id=si.medicine_id "
                        "JOIN batches b ON b.id=si.batch_id WHERE si.sale_id=?",
                        (sale["id"],))
            recent_returns = c.fetchall(
                "SELECT r.*, s.invoice_no FROM sale_returns r "
                "JOIN sales s ON s.id=r.sale_id ORDER BY r.id DESC LIMIT 10")
            return render_template("returns.html", invoice=invoice, sale=sale,
                                   items=items, recent_returns=recent_returns)
        finally:
            c.close()

    # ---------- expenses ----------
    @app.route("/expenses", methods=["GET", "POST"])
    @admin_required
    def expenses():
        c = conn()
        try:
            if request.method == "POST":
                try:
                    amount = form_money("amount")
                    if amount <= 0:
                        raise ValueError("Amount must be greater than zero.")
                    category = request.form.get("category") or "Other"
                    if category not in EXPENSE_CATEGORIES:
                        raise ValueError("Invalid category.")
                    c.execute(
                        "INSERT INTO expenses (expense_date, category, amount, "
                        "description, created_by, created_at) VALUES (?,?,?,?,?,?)",
                        (parse_date(request.form.get("expense_date"),
                                    "Expense date"), category, amount,
                         (request.form.get("description") or "").strip(),
                         session.get("username"), now_iso()))
                    c.commit()
                    flash("Expense added.", "success")
                    return redirect(url_for("expenses"))
                except ValueError as e:
                    c.rollback()
                    flash(str(e), "error")
            date_from = request.args.get("from") or ""
            date_to = request.args.get("to") or ""
            category = request.args.get("category") or ""
            rows = c.fetchall("SELECT * FROM expenses ORDER BY expense_date DESC, id DESC")
            result = [r for r in rows
                      if (not date_from or str(r["expense_date"]) >= date_from)
                      and (not date_to or str(r["expense_date"]) <= date_to)
                      and (not category or r["category"] == category)]
            return render_template(
                "expenses.html", expenses=result, categories=EXPENSE_CATEGORIES,
                date_from=date_from, date_to=date_to, category=category,
                total=money(sum(money(r["amount"]) for r in result)))
        finally:
            c.close()

    @app.route("/expenses/<int:expense_id>/delete", methods=["POST"])
    @admin_required
    def expense_delete(expense_id):
        c = conn()
        try:
            c.execute("DELETE FROM expenses WHERE id=?", (expense_id,))
            c.commit()
            flash("Expense deleted.", "success")
        finally:
            c.close()
        return redirect(url_for("expenses"))

    # ---------- reports / exports / backup ----------
    @app.route("/reports")
    @admin_required
    def reports():
        t = today_iso()
        date_from = request.args.get("from") or (t[:8] + "01")
        date_to = request.args.get("to") or t
        c = conn()
        try:
            stats = sales_profit(c, date_from, date_to)
            exp = c.fetchone(
                "SELECT COALESCE(SUM(amount),0) AS s FROM expenses "
                "WHERE expense_date>=? AND expense_date<=?", (date_from, date_to))
            stats["expenses"] = money(exp["s"])
            stats["net_profit"] = money(stats["profit"] - stats["expenses"])
            settings = c.fetchone("SELECT * FROM settings ORDER BY id LIMIT 1") or {}
            near_days = int(settings.get("near_expiry_days") or 90)
            batches = c.fetchall(
                "SELECT b.*, m.name AS med_name, m.strength FROM batches b "
                "JOIN medicines m ON m.id=b.medicine_id WHERE b.qty_units>0 "
                "ORDER BY b.expiry_date ASC")
            valuation_purchase = money(sum(
                int(b["qty_units"]) * money(b["purchase_price"]) for b in batches))
            valuation_sale = money(sum(
                int(b["qty_units"]) * money(b["sale_price"]) for b in batches))
            expiry_rows = []
            for b in batches:
                status, label = expiry_status(b["expiry_date"], near_days)
                if status != "ok":
                    b["status"], b["status_label"] = status, label
                    expiry_rows.append(b)
            low_rows = []
            for m in c.fetchall("SELECT * FROM medicines WHERE active=1 ORDER BY name"):
                q = available_qty(c, m["id"])
                if q <= int(m["reorder_level"] or 0):
                    low_rows.append({**m, "qty": q})
            customer_rows = [{**r, "balance": customer_balance(c, r["id"])}
                             for r in c.fetchall(
                                 "SELECT * FROM customers WHERE active=1 ORDER BY name")]
            supplier_rows = [{**r, "balance": supplier_balance(c, r["id"])}
                             for r in c.fetchall(
                                 "SELECT * FROM suppliers WHERE active=1 ORDER BY name")]
            return render_template(
                "reports.html", stats=stats, date_from=date_from, date_to=date_to,
                valuation_purchase=valuation_purchase,
                valuation_sale=valuation_sale, expiry_rows=expiry_rows,
                low_rows=low_rows, customer_rows=customer_rows,
                supplier_rows=supplier_rows, near_days=near_days)
        finally:
            c.close()

    def _csv_response(filename, header, rows):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(header)
        writer.writerows(rows)
        return Response(
            "﻿" + buf.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"})

    @app.route("/export/medicines.csv")
    @admin_required
    def export_medicines():
        c = conn()
        try:
            rows = c.fetchall(
                "SELECT m.*, co.name AS company_name, ca.name AS category_name "
                "FROM medicines m LEFT JOIN companies co ON co.id=m.company_id "
                "LEFT JOIN categories ca ON ca.id=m.category_id "
                "WHERE m.active=1 ORDER BY m.name")
            return _csv_response(
                "medicines.csv",
                ["Name", "Type", "Generic", "Strength", "Form", "Company",
                 "Category", "Barcode", "Rack", "Pack Size", "Strip Size",
                 "Reorder Level", "Stock (units)"],
                [[r["name"], r.get("med_type") or "Medical", r["generic_name"],
                  r["strength"], r["dosage_form"],
                  r["company_name"], r["category_name"], r["barcode"], r["rack"],
                  r["pack_size"], r["strip_size"], r["reorder_level"],
                  available_qty(c, r["id"])] for r in rows])
        finally:
            c.close()

    @app.route("/export/stock.csv")
    @admin_required
    def export_stock():
        c = conn()
        try:
            rows = c.fetchall(
                "SELECT b.*, m.name AS med_name FROM batches b "
                "JOIN medicines m ON m.id=b.medicine_id ORDER BY b.expiry_date")
            return _csv_response(
                "stock.csv",
                ["Medicine", "Batch", "Expiry", "Qty (units)", "Purchase Price",
                 "Sale Price", "Stock Value"],
                [[r["med_name"], r["batch_no"], r["expiry_date"], r["qty_units"],
                  money(r["purchase_price"]), money(r["sale_price"]),
                  money(int(r["qty_units"]) * money(r["purchase_price"]))]
                 for r in rows])
        finally:
            c.close()

    @app.route("/export/sales.csv")
    @admin_required
    def export_sales():
        c = conn()
        try:
            rows = c.fetchall(
                "SELECT s.*, cu.name AS customer_name FROM sales s "
                "LEFT JOIN customers cu ON cu.id=s.customer_id ORDER BY s.id")
            return _csv_response(
                "sales.csv",
                ["Invoice", "Date", "Customer", "Subtotal", "Discount", "Total",
                 "Paid", "Due", "COGS", "Profit", "Cashier"],
                [[r["invoice_no"], r["sale_date"], r["customer_name"] or "Walk-in",
                  money(r["subtotal"]), money(r["discount_amount"]),
                  money(r["total"]), money(r["paid"]), money(r["due"]),
                  money(r["cogs"]), money(money(r["total"]) - money(r["cogs"])),
                  r["created_by"]] for r in rows])
        finally:
            c.close()

    @app.route("/backup.json")
    @admin_required
    def backup():
        c = conn()
        try:
            data = {"generated_at": now_iso(), "tables": {}}
            for table in TABLES:
                rows = c.fetchall(f"SELECT * FROM {table} ORDER BY id")
                if table == "users":
                    for r in rows:
                        r.pop("password_hash", None)
                data["tables"][table] = [
                    {k: (str(v) if isinstance(v, (_dt.date, _dt.datetime))
                         else float(v) if hasattr(v, "as_integer_ratio")
                         and not isinstance(v, (int, float)) else v)
                     for k, v in r.items()} for r in rows]
            return Response(
                json.dumps(data, indent=2, default=str),
                mimetype="application/json",
                headers={"Content-Disposition":
                         f"attachment; filename=medical-store-backup-{today_iso()}.json"})
        finally:
            c.close()

    # ---------- settings / users ----------
    @app.route("/settings", methods=["GET", "POST"])
    @admin_required
    def settings_page():
        c = conn()
        try:
            if request.method == "POST":
                action = request.form.get("action")
                try:
                    if action == "store":
                        name = (request.form.get("store_name") or "").strip()
                        if not name:
                            raise ValueError("Store name is required.")
                        near = form_int("near_expiry_days", 90)
                        if near < 1 or near > 365:
                            raise ValueError("Near-expiry days must be 1–365.")
                        c.execute(
                            "UPDATE settings SET store_name=?, address=?, phone=?, "
                            "receipt_footer=?, near_expiry_days=? WHERE id="
                            "(SELECT id FROM settings ORDER BY id LIMIT 1)",
                            (name, (request.form.get("address") or "").strip(),
                             (request.form.get("phone") or "").strip(),
                             (request.form.get("receipt_footer") or "").strip(),
                             near))
                        flash("Store settings saved.", "success")
                    elif action == "password":
                        current = request.form.get("current_password") or ""
                        new = request.form.get("new_password") or ""
                        confirm = request.form.get("confirm_password") or ""
                        user = c.fetchone("SELECT * FROM users WHERE id=?",
                                          (session["user_id"],))
                        if not check_password_hash(user["password_hash"], current):
                            raise ValueError("Current password is incorrect.")
                        if len(new) < 6:
                            raise ValueError("New password must be at least 6 characters.")
                        if new != confirm:
                            raise ValueError("New passwords do not match.")
                        c.execute("UPDATE users SET password_hash=? WHERE id=?",
                                  (generate_password_hash(new), session["user_id"]))
                        flash("Password changed.", "success")
                    elif action == "add_user":
                        username = (request.form.get("username") or "").strip()
                        password = request.form.get("password") or ""
                        role = request.form.get("role") or "cashier"
                        if not username or len(password) < 6:
                            raise ValueError(
                                "Username and a password of 6+ characters are required.")
                        if role not in ("admin", "cashier"):
                            raise ValueError("Invalid role.")
                        if c.fetchone("SELECT id FROM users WHERE username=?",
                                      (username,)):
                            raise ValueError("Username already exists.")
                        c.execute(
                            "INSERT INTO users (username, password_hash, role, "
                            "created_at) VALUES (?,?,?,?)",
                            (username, generate_password_hash(password), role,
                             now_iso()))
                        flash("User added.", "success")
                    elif action == "toggle_user":
                        uid = form_int("user_id")
                        if uid == session["user_id"]:
                            raise ValueError("You cannot deactivate your own account.")
                        user = c.fetchone("SELECT active FROM users WHERE id=?", (uid,))
                        if not user:
                            raise ValueError("User not found.")
                        c.execute("UPDATE users SET active=? WHERE id=?",
                                  (0 if user["active"] else 1, uid))
                        flash("User status updated.", "success")
                    elif action == "reset_password":
                        uid = form_int("user_id")
                        password = request.form.get("password") or ""
                        if len(password) < 6:
                            raise ValueError("Password must be at least 6 characters.")
                        c.execute("UPDATE users SET password_hash=? WHERE id=?",
                                  (generate_password_hash(password), uid))
                        flash("Password reset.", "success")
                    c.commit()
                except ValueError as e:
                    c.rollback()
                    flash(str(e), "error")
                return redirect(url_for("settings_page"))
            return render_template(
                "settings.html",
                users=c.fetchall("SELECT id, username, role, active, created_at "
                                 "FROM users ORDER BY id"))
        finally:
            c.close()

    @app.route("/settings/clear-data", methods=["POST"])
    @admin_required
    def clear_data():
        if (request.form.get("confirm_text") or "").strip() != "RESET":
            flash("Nothing was deleted. Type RESET exactly to confirm "
                  "clearing all business data.", "error")
            return redirect(url_for("settings_page"))
        c = conn()
        try:
            counts = clear_business_data(c)
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()
        flash(
            "All business data cleared: {} medicine(s), {} sale(s), "
            "{} purchase(s), {} customer(s), {} supplier(s) and {} "
            "expense(s) deleted. Users and store settings were kept.".format(
                counts["medicines"], counts["sales"], counts["purchases"],
                counts["customers"], counts["suppliers"], counts["expenses"]),
            "success")
        return redirect(url_for("dashboard"))

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5095))
    app.run(host="127.0.0.1", port=port, debug=False)
