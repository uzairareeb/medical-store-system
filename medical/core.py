"""Shared helpers and business logic (FEFO sale, purchase, returns, balances)."""
import datetime as _dt
from zoneinfo import ZoneInfo

PKT = ZoneInfo("Asia/Karachi")


def today():
    return _dt.datetime.now(PKT).date()


def today_iso():
    return today().isoformat()


def now_iso():
    return _dt.datetime.now(PKT).strftime("%Y-%m-%d %H:%M:%S")


def money(v):
    try:
        return round(float(v or 0) + 1e-9, 2)
    except (TypeError, ValueError):
        return 0.0


def fmt_rs(v):
    return "Rs {:,.2f}".format(money(v))


def fmt_date(v):
    """ISO date/datetime text -> DD-Mon-YYYY. Tolerates date/datetime objects."""
    if v is None or v == "":
        return "—"
    if isinstance(v, _dt.datetime):
        d = v.date()
    elif isinstance(v, _dt.date):
        d = v
    else:
        s = str(v)[:10]
        try:
            d = _dt.date.fromisoformat(s)
        except ValueError:
            return str(v)
    return d.strftime("%d-%b-%Y")


def parse_date(s, field="Date"):
    s = (s or "").strip()
    try:
        return _dt.date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        raise ValueError(f"{field} must be a valid date.")


def days_until(iso):
    try:
        d = _dt.date.fromisoformat(str(iso)[:10])
    except ValueError:
        return 9999
    return (d - today()).days


def expiry_status(iso, near_days=90):
    d = days_until(iso)
    if d < 0:
        return ("expired", "Expired")
    if d <= 30:
        return ("critical", f"Expires in {d}d")
    if d <= near_days:
        return ("near", f"Expires in {d}d")
    return ("ok", "OK")


class SaleError(ValueError):
    pass


def unit_multiplier(medicine, unit_label):
    label = (unit_label or "unit").lower()
    if label == "pack":
        return max(1, int(medicine["pack_size"] or 1))
    if label == "strip":
        return max(1, int(medicine["strip_size"] or 1))
    return 1


def available_qty(conn, medicine_id, on=None):
    on = on or today_iso()
    row = conn.fetchone(
        "SELECT COALESCE(SUM(qty_units),0) AS q FROM batches "
        "WHERE medicine_id=? AND qty_units>0 AND expiry_date>=?",
        (medicine_id, on))
    return int(row["q"] or 0)


def plan_fefo(conn, medicine_id, qty_units, on=None):
    """Return [(batch_row, take_qty)] earliest-expiry first, non-expired only.
    Raises SaleError if insufficient sellable stock."""
    on = on or today_iso()
    batches = conn.fetchall(
        "SELECT * FROM batches WHERE medicine_id=? AND qty_units>0 AND expiry_date>=? "
        "ORDER BY expiry_date ASC, id ASC", (medicine_id, on))
    total = sum(int(b["qty_units"]) for b in batches)
    if total < qty_units:
        med = conn.fetchone("SELECT name FROM medicines WHERE id=?", (medicine_id,))
        name = med["name"] if med else f"Medicine #{medicine_id}"
        expired = conn.fetchone(
            "SELECT COALESCE(SUM(qty_units),0) AS q FROM batches "
            "WHERE medicine_id=? AND qty_units>0 AND expiry_date<?", (medicine_id, on))
        extra = ""
        if int(expired["q"] or 0) > 0:
            extra = f" ({int(expired['q'])} units are expired and cannot be sold.)"
        raise SaleError(
            f"Insufficient stock for {name}: need {qty_units}, available {total}.{extra}")
    plan, remaining = [], qty_units
    for b in batches:
        if remaining <= 0:
            break
        take = min(int(b["qty_units"]), remaining)
        plan.append((b, take))
        remaining -= take
    return plan


def create_sale(conn, items, customer_id=None, discount_type="amount",
                discount_value=0, paid=None, created_by="", sale_date=None):
    """items: [{medicine_id, qty (in chosen unit), unit: unit|strip|pack}]
    Returns sale id. Raises SaleError with a user-facing message."""
    sale_date = sale_date or today_iso()
    if not items:
        raise SaleError("Cart is empty.")
    # Merge duplicate medicine+unit lines
    merged = {}
    for it in items:
        try:
            mid = int(it["medicine_id"])
            qty = int(it["qty"])
        except (KeyError, TypeError, ValueError):
            raise SaleError("Invalid cart item.")
        unit = (it.get("unit") or "unit").lower()
        if unit not in ("unit", "strip", "pack"):
            raise SaleError("Invalid unit selection.")
        if qty <= 0:
            raise SaleError("Quantity must be greater than zero.")
        key = (mid, unit)
        merged[key] = merged.get(key, 0) + qty

    # Plan allocations per medicine (FEFO), remembering unit split for display
    plans = {}          # medicine_id -> [(batch, take)]
    unit_info = {}      # medicine_id -> (label, total_unit_qty)
    subtotal = 0.0
    cogs = 0.0
    for (mid, unit), qty in merged.items():
        med = conn.fetchone("SELECT * FROM medicines WHERE id=? AND active=1", (mid,))
        if not med:
            raise SaleError("A medicine in the cart no longer exists.")
        units = qty * unit_multiplier(med, unit)
        # If same medicine appears in two units, plan the combined quantity once
        prev_units = unit_info.get(mid, (unit, 0))[1]
        total_units = prev_units + units
        plan = plan_fefo(conn, mid, total_units, on=sale_date)
        plans[mid] = plan
        label = unit if prev_units == 0 else "unit"
        unit_info[mid] = (label, total_units)
    for mid, plan in plans.items():
        for batch, take in plan:
            subtotal += take * money(batch["sale_price"])
            cogs += take * money(batch["purchase_price"])
    subtotal, cogs = money(subtotal), money(cogs)

    discount_value = money(discount_value)
    if discount_value < 0:
        raise SaleError("Discount cannot be negative.")
    if discount_type == "percent":
        if discount_value > 100:
            raise SaleError("Discount percent cannot exceed 100.")
        discount_amount = money(subtotal * discount_value / 100.0)
    else:
        discount_type = "amount"
        discount_amount = discount_value
    if discount_amount > subtotal:
        raise SaleError("Discount cannot exceed the bill total.")
    total = money(subtotal - discount_amount)

    if paid is None:
        paid = total
    paid = money(paid)
    if paid < 0:
        raise SaleError("Paid amount cannot be negative.")
    if paid > total:
        paid = total  # change is handled at counter; record only bill amount
    due = money(total - paid)
    if due > 0:
        if not customer_id:
            raise SaleError(
                "Walk-in customer must pay in full. Select a customer to record udhaar.")
        cust = conn.fetchone("SELECT id FROM customers WHERE id=? AND active=1",
                             (int(customer_id),))
        if not cust:
            raise SaleError("Selected customer not found.")

    sale_id = conn.insert(
        "INSERT INTO sales (customer_id, sale_date, subtotal, discount_type, "
        "discount_value, discount_amount, total, paid, due, cogs, created_by, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (int(customer_id) if customer_id else None, sale_date, subtotal,
         discount_type, discount_value, discount_amount, total, paid, due, cogs,
         created_by, now_iso()))
    invoice_no = "INV-{}-{:04d}".format(sale_date.replace("-", ""), sale_id)
    conn.execute("UPDATE sales SET invoice_no=? WHERE id=?", (invoice_no, sale_id))

    for mid, plan in plans.items():
        label, _units = unit_info[mid]
        for batch, take in plan:
            conn.execute("UPDATE batches SET qty_units=qty_units-? WHERE id=?",
                         (take, batch["id"]))
            conn.execute(
                "INSERT INTO sale_items (sale_id, medicine_id, batch_id, qty_units, "
                "unit_label, unit_qty, sale_price, line_total, cogs) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (sale_id, mid, batch["id"], take, label,
                 take, money(batch["sale_price"]),
                 money(take * money(batch["sale_price"])),
                 money(take * money(batch["purchase_price"]))))
    return sale_id


def create_purchase(conn, supplier_id, purchase_date, items, paid=0,
                    notes="", created_by=""):
    """items: [{medicine_id, batch_no, expiry_date, qty_units,
                purchase_price, sale_price}] (prices per smallest unit)."""
    if not items:
        raise SaleError("Add at least one purchase item.")
    supplier = conn.fetchone("SELECT id FROM suppliers WHERE id=? AND active=1",
                             (int(supplier_id),))
    if not supplier:
        raise SaleError("Supplier not found.")
    total = 0.0
    cleaned = []
    for it in items:
        med = conn.fetchone("SELECT id, name FROM medicines WHERE id=?",
                            (int(it["medicine_id"]),))
        if not med:
            raise SaleError("A medicine in the purchase does not exist.")
        qty = int(it["qty_units"])
        if qty <= 0:
            raise SaleError(f"Quantity for {med['name']} must be greater than zero.")
        batch_no = str(it.get("batch_no") or "").strip()
        if not batch_no:
            raise SaleError(f"Batch number is required for {med['name']}.")
        expiry = parse_date(it.get("expiry_date"), f"Expiry date for {med['name']}")
        pp, sp = money(it["purchase_price"]), money(it["sale_price"])
        if pp < 0 or sp < 0:
            raise SaleError("Prices cannot be negative.")
        line = money(qty * pp)
        total += line
        cleaned.append((med["id"], batch_no, expiry, qty, pp, sp, line))
    total = money(total)
    paid = money(paid)
    if paid < 0 or paid > total:
        raise SaleError("Paid amount must be between 0 and the purchase total.")

    purchase_id = conn.insert(
        "INSERT INTO purchases (supplier_id, purchase_date, total, paid, notes, "
        "created_by, created_at) VALUES (?,?,?,?,?,?,?)",
        (int(supplier_id), purchase_date, total, paid, notes, created_by, now_iso()))
    conn.execute("UPDATE purchases SET invoice_no=? WHERE id=?",
                 ("PUR-{}-{:04d}".format(purchase_date.replace("-", ""), purchase_id),
                  purchase_id))
    for mid, batch_no, expiry, qty, pp, sp, line in cleaned:
        existing = conn.fetchone(
            "SELECT id FROM batches WHERE medicine_id=? AND batch_no=? AND expiry_date=?",
            (mid, batch_no, expiry))
        if existing:
            batch_id = existing["id"]
            conn.execute(
                "UPDATE batches SET qty_units=qty_units+?, purchase_price=?, "
                "sale_price=? WHERE id=?", (qty, pp, sp, batch_id))
        else:
            batch_id = conn.insert(
                "INSERT INTO batches (medicine_id, batch_no, expiry_date, qty_units, "
                "purchase_price, sale_price, created_at) VALUES (?,?,?,?,?,?,?)",
                (mid, batch_no, expiry, qty, pp, sp, now_iso()))
        conn.execute(
            "INSERT INTO purchase_items (purchase_id, medicine_id, batch_id, batch_no, "
            "expiry_date, qty_units, purchase_price, sale_price, line_total) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (purchase_id, mid, batch_id, batch_no, expiry, qty, pp, sp, line))
    return purchase_id


def create_return(conn, sale_id, return_items, reason="", created_by="",
                  return_date=None):
    """return_items: [{sale_item_id, qty_units}]"""
    return_date = return_date or today_iso()
    sale = conn.fetchone("SELECT * FROM sales WHERE id=?", (int(sale_id),))
    if not sale:
        raise SaleError("Sale not found.")
    lines = []
    total_amount = 0.0
    for it in return_items:
        qty = int(it.get("qty_units") or 0)
        if qty <= 0:
            continue
        item = conn.fetchone(
            "SELECT * FROM sale_items WHERE id=? AND sale_id=?",
            (int(it["sale_item_id"]), int(sale_id)))
        if not item:
            raise SaleError("A return item does not belong to this invoice.")
        already = conn.fetchone(
            "SELECT COALESCE(SUM(qty_units),0) AS q FROM return_items "
            "WHERE sale_item_id=?", (item["id"],))
        if int(already["q"] or 0) + qty > int(item["qty_units"]):
            raise SaleError("Return quantity exceeds the sold quantity.")
        # Effective per-unit price after invoice discount
        ratio = (money(sale["total"]) / money(sale["subtotal"])) if money(sale["subtotal"]) else 1
        unit_price = money(item["line_total"]) * ratio / int(item["qty_units"])
        amount = money(unit_price * qty)
        unit_cogs = money(item["cogs"]) / int(item["qty_units"])
        lines.append((item, qty, amount, money(unit_cogs * qty)))
        total_amount += amount
    if not lines:
        raise SaleError("Enter a return quantity for at least one item.")
    total_amount = money(total_amount)

    prior_adj = conn.fetchone(
        "SELECT COALESCE(SUM(due_adjusted),0) AS s FROM sale_returns WHERE sale_id=?",
        (int(sale_id),))
    due_remaining = money(money(sale["due"]) - money(prior_adj["s"]))
    due_adjusted = money(min(total_amount, max(due_remaining, 0)))
    cash_refunded = money(total_amount - due_adjusted)

    return_id = conn.insert(
        "INSERT INTO sale_returns (sale_id, return_date, total_amount, due_adjusted, "
        "cash_refunded, reason, created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (int(sale_id), return_date, total_amount, due_adjusted, cash_refunded,
         reason, created_by, now_iso()))
    for item, qty, amount, cogs in lines:
        conn.execute("UPDATE batches SET qty_units=qty_units+? WHERE id=?",
                     (qty, item["batch_id"]))
        conn.execute(
            "INSERT INTO return_items (return_id, sale_item_id, medicine_id, batch_id, "
            "qty_units, amount, cogs) VALUES (?,?,?,?,?,?,?)",
            (return_id, item["id"], item["medicine_id"], item["batch_id"],
             qty, amount, cogs))
    return return_id


def customer_balance(conn, customer_id):
    cust = conn.fetchone("SELECT opening_balance FROM customers WHERE id=?",
                         (customer_id,))
    if not cust:
        return 0.0
    due = conn.fetchone(
        "SELECT COALESCE(SUM(due),0) AS s FROM sales WHERE customer_id=?",
        (customer_id,))
    adj = conn.fetchone(
        "SELECT COALESCE(SUM(r.due_adjusted),0) AS s FROM sale_returns r "
        "JOIN sales s ON s.id=r.sale_id WHERE s.customer_id=?", (customer_id,))
    pays = conn.fetchone(
        "SELECT COALESCE(SUM(amount),0) AS s FROM customer_payments WHERE customer_id=?",
        (customer_id,))
    return money(money(cust["opening_balance"]) + money(due["s"])
                 - money(adj["s"]) - money(pays["s"]))


def supplier_balance(conn, supplier_id):
    sup = conn.fetchone("SELECT opening_balance FROM suppliers WHERE id=?",
                        (supplier_id,))
    if not sup:
        return 0.0
    owed = conn.fetchone(
        "SELECT COALESCE(SUM(total-paid),0) AS s FROM purchases WHERE supplier_id=?",
        (supplier_id,))
    pays = conn.fetchone(
        "SELECT COALESCE(SUM(amount),0) AS s FROM supplier_payments WHERE supplier_id=?",
        (supplier_id,))
    return money(money(sup["opening_balance"]) + money(owed["s"]) - money(pays["s"]))


def sales_profit(conn, date_from, date_to):
    """Net sales, COGS and gross profit for a date range (returns deducted)."""
    s = conn.fetchone(
        "SELECT COALESCE(SUM(total),0) AS total, COALESCE(SUM(cogs),0) AS cogs, "
        "COUNT(*) AS n FROM sales WHERE sale_date>=? AND sale_date<=?",
        (date_from, date_to))
    r = conn.fetchone(
        "SELECT COALESCE(SUM(total_amount),0) AS total FROM sale_returns "
        "WHERE return_date>=? AND return_date<=?", (date_from, date_to))
    rc = conn.fetchone(
        "SELECT COALESCE(SUM(ri.cogs),0) AS cogs FROM return_items ri "
        "JOIN sale_returns r ON r.id=ri.return_id "
        "WHERE r.return_date>=? AND r.return_date<=?", (date_from, date_to))
    net_sales = money(money(s["total"]) - money(r["total"]))
    net_cogs = money(money(s["cogs"]) - money(rc["cogs"]))
    return {"gross_sales": money(s["total"]), "returns": money(r["total"]),
            "net_sales": net_sales, "cogs": net_cogs,
            "profit": money(net_sales - net_cogs), "invoices": int(s["n"] or 0)}
