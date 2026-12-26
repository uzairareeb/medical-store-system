"""Shared helpers and business logic (FEFO sale, purchase, returns, balances)."""
import datetime as _dt
from zoneinfo import ZoneInfo

def _pkt_timezone():
    try:
        return ZoneInfo("Asia/Karachi")
    except Exception:
        # Windows has no system tz database; if the tzdata package is
        # also missing, fall back to fixed UTC+05:00 (no DST in Pakistan).
        return _dt.timezone(_dt.timedelta(hours=5), "PKT")


PKT = _pkt_timezone()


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
    """Sellable units: non-expired batches plus no-expiry ('') opening
    stock from a price/expiry-less medicines list import."""
    on = on or today_iso()
    row = conn.fetchone(
        "SELECT COALESCE(SUM(qty_units),0) AS q FROM batches "
        "WHERE medicine_id=? AND qty_units>0 "
        "AND (expiry_date='' OR expiry_date>=?)",
        (medicine_id, on))
    return int(row["q"] or 0)


def plan_fefo(conn, medicine_id, qty_units, on=None):
    """Return [(batch_row, take_qty)] earliest-expiry first, non-expired
    only; no-expiry opening stock sells last. Raises SaleError if
    insufficient sellable stock."""
    on = on or today_iso()
    batches = conn.fetchall(
        "SELECT * FROM batches WHERE medicine_id=? AND qty_units>0 "
        "AND (expiry_date='' OR expiry_date>=?) "
        "ORDER BY CASE WHEN expiry_date='' THEN 1 ELSE 0 END, "
        "expiry_date ASC, id ASC", (medicine_id, on))
    total = sum(int(b["qty_units"]) for b in batches)
    if total < qty_units:
        med = conn.fetchone("SELECT name FROM medicines WHERE id=?", (medicine_id,))
        name = med["name"] if med else f"Medicine #{medicine_id}"
        expired = conn.fetchone(
            "SELECT COALESCE(SUM(qty_units),0) AS q FROM batches "
            "WHERE medicine_id=? AND qty_units>0 AND expiry_date<>'' "
            "AND expiry_date<?", (medicine_id, on))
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


def _discount_total(subtotal, discount_type, discount_value):
    """Validate discount; return (type, value, amount, total)."""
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
    return (discount_type, discount_value, discount_amount,
            money(subtotal - discount_amount))


def _paid_due(conn, total, paid, customer_id, allow_inactive_customer=False):
    """Validate paid/udhaar; return (paid, due). Walk-in must pay in full."""
    if paid is None:
        paid = total
    paid = money(paid)
    if paid < 0:
        raise SaleError("Paid amount cannot be negative.")
    if paid > total:
        paid = total  # change is handled at counter; record only bill amount
    due = money(total - paid)
    if customer_id:
        cust = conn.fetchone("SELECT id, active FROM customers WHERE id=?",
                             (int(customer_id),))
        if not cust or (not cust["active"] and not allow_inactive_customer):
            raise SaleError("Selected customer not found.")
    elif due > 0:
        raise SaleError(
            "Walk-in customer must pay in full. Select a customer to record udhaar.")
    return paid, due


def create_sale(conn, items, customer_id=None, discount_type="amount",
                discount_value=0, paid=None, created_by="", sale_date=None):
    """items: [{medicine_id, qty (in chosen unit), unit: unit|strip|pack,
    unit_price (optional, price per chosen unit; default = batch sale price)}]
    Returns sale id. Raises SaleError with a user-facing message.
    Stock is deducted FEFO as of sale_date; expired stock never sells."""
    sale_date = sale_date or today_iso()
    if not items:
        raise SaleError("Cart is empty.")
    # Merge duplicate medicine+unit+price lines
    merged = {}
    order = []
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
        unit_price = it.get("unit_price")
        if unit_price is not None:
            unit_price = money(unit_price)
            if unit_price < 0:
                raise SaleError("Price cannot be negative.")
        key = (mid, unit, unit_price)
        if key not in merged:
            order.append(key)
        merged[key] = merged.get(key, 0) + qty

    # Resolve medicines, convert to smallest units, plan FEFO per medicine
    meds = {}
    lines = []          # {mid, unit, qty, units, unit_price, label}
    need = {}           # medicine_id -> total smallest units
    for mid, unit, unit_price in order:
        qty = merged[(mid, unit, unit_price)]
        if mid not in meds:
            med = conn.fetchone(
                "SELECT * FROM medicines WHERE id=? AND active=1", (mid,))
            if not med:
                raise SaleError("A medicine in the cart no longer exists.")
            meds[mid] = med
        units = qty * unit_multiplier(meds[mid], unit)
        lines.append({"mid": mid, "unit": unit, "qty": qty, "units": units,
                      "unit_price": unit_price})
        need[mid] = need.get(mid, 0) + units
    plans = {mid: plan_fefo(conn, mid, units, on=sale_date)
             for mid, units in need.items()}

    # Allocate FEFO batches to lines (in line order); price each allocation
    allocations = []    # (mid, batch, take, sale_price_per_unit, line_total)
    subtotal = 0.0
    cogs = 0.0
    pools = {mid: [[batch, take] for batch, take in plan]
             for mid, plan in plans.items()}
    for line in lines:
        mid, remaining = line["mid"], line["units"]
        mult = unit_multiplier(meds[mid], line["unit"])
        exact_total = (money(line["qty"] * line["unit_price"])
                       if line["unit_price"] is not None else None)
        line_allocs = []
        while remaining > 0:
            batch, avail = pools[mid][0]
            take = min(avail, remaining)
            if line["unit_price"] is not None:
                price = money(line["unit_price"] / mult)
            else:
                price = money(batch["sale_price"])
            line_allocs.append([mid, batch, take, price,
                                money(take * price), line["unit"]])
            pools[mid][0][1] -= take
            if pools[mid][0][1] <= 0:
                pools[mid].pop(0)
            remaining -= take
        if exact_total is not None and line_allocs:
            # Keep the entered line total exact even if price/unit does
            # not divide cleanly (e.g. Rs 100 per strip of 3).
            drift = money(exact_total
                          - sum(a[4] for a in line_allocs))
            line_allocs[-1][4] = money(line_allocs[-1][4] + drift)
        for alloc in line_allocs:
            subtotal += alloc[4]
            cogs += alloc[2] * money(alloc[1]["purchase_price"])
            allocations.append(alloc)
    subtotal, cogs = money(subtotal), money(cogs)

    discount_type, discount_value, discount_amount, total = _discount_total(
        subtotal, discount_type, discount_value)
    paid, due = _paid_due(conn, total, paid, customer_id)

    sale_id = conn.insert(
        "INSERT INTO sales (customer_id, sale_date, subtotal, discount_type, "
        "discount_value, discount_amount, total, paid, due, cogs, created_by, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (int(customer_id) if customer_id else None, sale_date, subtotal,
         discount_type, discount_value, discount_amount, total, paid, due, cogs,
         created_by, now_iso()))
    invoice_no = "INV-{}-{:04d}".format(sale_date.replace("-", ""), sale_id)
    conn.execute("UPDATE sales SET invoice_no=? WHERE id=?", (invoice_no, sale_id))

    for mid, batch, take, price, line_total, label in allocations:
        conn.execute("UPDATE batches SET qty_units=qty_units-? WHERE id=?",
                     (take, batch["id"]))
        conn.execute(
            "INSERT INTO sale_items (sale_id, medicine_id, batch_id, qty_units, "
            "unit_label, unit_qty, sale_price, line_total, cogs) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (sale_id, mid, batch["id"], take, label, take, price, line_total,
             money(take * money(batch["purchase_price"]))))
    return sale_id


def update_sale(conn, sale_id, items, customer_id=None,
                discount_type="amount", discount_value=0, paid=None,
                edited_by=""):
    """Edit an existing bill (price less / qty / add / remove item).

    items: [{medicine_id, qty_units (smallest units), price (per unit)}]
    Stock is reconciled exactly: old quantities return to their original
    batches, new quantities are deducted FEFO as of the bill's sale_date.
    Totals, profit (cogs) and the customer balance (computed from due)
    follow automatically. Invoice number and sale date never change.
    Blocked when sale returns exist on the bill. All validation happens
    before any write, so a blocked edit changes nothing; the caller
    still commits/rolls back as one transaction."""
    sale = conn.fetchone("SELECT * FROM sales WHERE id=?", (int(sale_id),))
    if not sale:
        raise SaleError("Sale not found.")
    returns = conn.fetchone(
        "SELECT COUNT(*) AS n FROM sale_returns WHERE sale_id=?",
        (int(sale_id),))
    if int(returns["n"] or 0) > 0:
        raise SaleError(
            "This bill cannot be edited because a sale return has already "
            "been recorded against it. Nothing was changed.")
    if not items:
        raise SaleError("The bill must have at least one item. "
                        "Nothing was changed.")

    merged, order = {}, []
    for it in items:
        try:
            mid = int(it["medicine_id"])
            qty = int(it["qty_units"])
            price = money(it["price"])
        except (KeyError, TypeError, ValueError):
            raise SaleError("Invalid bill item. Nothing was changed.")
        if qty <= 0:
            raise SaleError("Quantity must be greater than zero. "
                            "Nothing was changed.")
        if price < 0:
            raise SaleError("Price cannot be negative. Nothing was changed.")
        key = (mid, price)
        if key not in merged:
            order.append(key)
        merged[key] = merged.get(key, 0) + qty

    need = {}
    for mid, _price in order:
        if not conn.fetchone("SELECT id FROM medicines WHERE id=?", (mid,)):
            raise SaleError("A medicine on this bill no longer exists. "
                            "Nothing was changed.")
        need[mid] = need.get(mid, 0) + merged[(mid, _price)]
    subtotal = money(sum(merged[key] * key[1] for key in order))
    discount_type, discount_value, discount_amount, total = _discount_total(
        subtotal, discount_type, discount_value)
    paid, due = _paid_due(conn, total, paid, customer_id,
                          allow_inactive_customer=True)

    old_items = conn.fetchall(
        "SELECT * FROM sale_items WHERE sale_id=? ORDER BY id",
        (int(sale_id),))
    # Pre-check stock including the quantities this bill will return, so
    # an insufficient-stock edit is blocked before anything is written.
    returned = {}
    for it in old_items:
        batch = conn.fetchone("SELECT * FROM batches WHERE id=?",
                              (it["batch_id"],))
        if not batch:
            raise SaleError(
                "The original stock batch for an item on this bill no "
                "longer exists, so it cannot be edited safely. "
                "Nothing was changed.")
        expiry = str(batch["expiry_date"] or "")[:10]
        if not expiry or expiry >= str(sale["sale_date"])[:10]:
            returned[it["medicine_id"]] = (returned.get(it["medicine_id"], 0)
                                           + int(it["qty_units"]))
    for mid, units in need.items():
        available = available_qty(conn, mid, on=str(sale["sale_date"])[:10]) \
            + returned.get(mid, 0)
        if units > available:
            med = conn.fetchone("SELECT name FROM medicines WHERE id=?",
                                (mid,))
            raise SaleError(
                f"Insufficient stock for {med['name'] if med else 'medicine'}: "
                f"need {units}, available {available} (including this "
                "bill's own returned quantity). Nothing was changed.")

    # ---- apply: return old, deduct new FEFO, rewrite items + totals ----
    for it in old_items:
        conn.execute("UPDATE batches SET qty_units=qty_units+? WHERE id=?",
                     (int(it["qty_units"]), it["batch_id"]))
    conn.execute("DELETE FROM sale_items WHERE sale_id=?", (int(sale_id),))
    pools = {mid: [[batch, take] for batch, take in
                   plan_fefo(conn, mid, units,
                             on=str(sale["sale_date"])[:10])]
             for mid, units in need.items()}
    cogs = 0.0
    for mid, price in order:
        remaining = merged[(mid, price)]
        while remaining > 0:
            batch, avail = pools[mid][0]
            take = min(avail, remaining)
            conn.execute("UPDATE batches SET qty_units=qty_units-? WHERE id=?",
                         (take, batch["id"]))
            conn.execute(
                "INSERT INTO sale_items (sale_id, medicine_id, batch_id, "
                "qty_units, unit_label, unit_qty, sale_price, line_total, "
                "cogs) VALUES (?,?,?,?,?,?,?,?,?)",
                (int(sale_id), mid, batch["id"], take, "unit", take, price,
                 money(take * price),
                 money(take * money(batch["purchase_price"]))))
            cogs += take * money(batch["purchase_price"])
            pools[mid][0][1] -= take
            if pools[mid][0][1] <= 0:
                pools[mid].pop(0)
            remaining -= take
    conn.execute(
        "UPDATE sales SET customer_id=?, subtotal=?, discount_type=?, "
        "discount_value=?, discount_amount=?, total=?, paid=?, due=?, "
        "cogs=?, edited_at=?, edited_by=? WHERE id=?",
        (int(customer_id) if customer_id else None, subtotal, discount_type,
         discount_value, discount_amount, total, paid, due, money(cogs),
         now_iso(), edited_by, int(sale_id)))
    return int(sale_id)


def _clean_purchase(conn, supplier_id, items, paid, allow_supplier_id=None):
    """Validate a purchase (create or edit). Returns (total, paid, cleaned)
    where cleaned = [(med_id, med_name, batch_no, expiry, qty, pp, sp, line)].
    allow_supplier_id: an existing purchase's supplier may be kept even if
    it has since been deactivated."""
    if not items:
        raise SaleError("Add at least one purchase item.")
    supplier = conn.fetchone("SELECT id, active FROM suppliers WHERE id=?",
                             (int(supplier_id),))
    if not supplier or (not supplier["active"]
                        and int(supplier_id) != (allow_supplier_id or -1)):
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
        cleaned.append((med["id"], med["name"], batch_no, expiry, qty, pp, sp, line))
    total = money(total)
    paid = money(paid)
    if paid < 0 or paid > total:
        raise SaleError("Paid amount must be between 0 and the purchase total.")
    return total, paid, cleaned


def create_purchase(conn, supplier_id, purchase_date, items, paid=0,
                    notes="", created_by=""):
    """items: [{medicine_id, batch_no, expiry_date, qty_units,
                purchase_price, sale_price}] (prices per smallest unit)."""
    total, paid, cleaned = _clean_purchase(conn, supplier_id, items, paid)
    purchase_id = conn.insert(
        "INSERT INTO purchases (supplier_id, purchase_date, total, paid, notes, "
        "created_by, created_at) VALUES (?,?,?,?,?,?,?)",
        (int(supplier_id), purchase_date, total, paid, notes, created_by, now_iso()))
    conn.execute("UPDATE purchases SET invoice_no=? WHERE id=?",
                 ("PUR-{}-{:04d}".format(purchase_date.replace("-", ""), purchase_id),
                  purchase_id))
    for mid, _name, batch_no, expiry, qty, pp, sp, line in cleaned:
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


def _purchase_old_items(conn, purchase_id):
    """Old purchase items with their batch rows resolved.
    Returns (items, old_qty_by_batch, batches_by_id)."""
    items = conn.fetchall(
        "SELECT pi.*, m.name AS med_name FROM purchase_items pi "
        "JOIN medicines m ON m.id=pi.medicine_id WHERE pi.purchase_id=? "
        "ORDER BY pi.id", (purchase_id,))
    old_qty, batches = {}, {}
    for it in items:
        batch = None
        if it.get("batch_id"):
            batch = conn.fetchone("SELECT * FROM batches WHERE id=?",
                                  (it["batch_id"],))
        if not batch:  # legacy rows: resolve by identity
            batch = conn.fetchone(
                "SELECT * FROM batches WHERE medicine_id=? AND batch_no=? "
                "AND expiry_date=? ORDER BY id LIMIT 1",
                (it["medicine_id"], it["batch_no"], it["expiry_date"]))
        if not batch:
            raise SaleError(
                f"Stock batch {it['batch_no']} for {it['med_name']} no longer "
                "exists, so this purchase cannot be changed safely. "
                "Nothing was changed.")
        it["batch_id"] = batch["id"]
        batches[batch["id"]] = batch
        old_qty[batch["id"]] = old_qty.get(batch["id"], 0) + int(it["qty_units"])
    return items, old_qty, batches


def _check_stock_reversal(batches, old_qty, deltas, action):
    """Block if applying net deltas would drive any batch below zero
    (i.e. stock from this purchase has already been sold)."""
    for batch_id, delta in deltas.items():
        batch = batches[batch_id]
        current = int(batch["qty_units"])
        if current + delta >= 0:
            continue
        med_name = batch.get("med_name") or "this medicine"
        sold = max(old_qty.get(batch_id, 0) - current, -(current + delta))
        raise SaleError(
            f"Cannot {action} this purchase: {sold} unit(s) of {med_name} "
            f"(Batch {batch['batch_no']}) from this purchase have already "
            f"been sold, so stock cannot be reduced by more than the "
            f"{current} unit(s) still in stock. Nothing was changed.")


def update_purchase(conn, purchase_id, supplier_id, purchase_date, items,
                    paid=0, notes=""):
    """Edit a purchase in one transaction: reverse old stock, apply new.

    Rules:
    - Net stock delta per batch must not go negative (sold stock blocks).
    - Purchase-price change on an existing batch is allowed only when the
      batch belongs solely to this purchase and nothing was sold from it;
      otherwise the edit is blocked with a clear message (never silently
      reprice shared/sold stock). Sale price may always be updated (it only
      affects future sales).
    - Supplier balance is computed from purchases, so supplier/total/paid
      changes (incl. changing supplier) are exact automatically.
    - Invoice number stays the same."""
    purchase = conn.fetchone("SELECT * FROM purchases WHERE id=?",
                             (int(purchase_id),))
    if not purchase:
        raise SaleError("Purchase not found.")
    total, paid, cleaned = _clean_purchase(
        conn, supplier_id, items, paid,
        allow_supplier_id=int(purchase["supplier_id"]))
    _old_items, old_qty, batches = _purchase_old_items(conn, int(purchase_id))
    for b in batches.values():
        med = conn.fetchone("SELECT name FROM medicines WHERE id=?",
                            (b["medicine_id"],))
        b["med_name"] = med["name"] if med else "Medicine"

    # Resolve each new item to an existing batch or a to-be-created batch.
    deltas = {bid: -qty for bid, qty in old_qty.items()}
    resolved = []       # (cleaned tuple, batch_id or None, create_key or None)
    price_updates = {}  # batch_id -> (pp, sp)
    for mid, name, batch_no, expiry, qty, pp, sp, line in cleaned:
        candidates = conn.fetchall(
            "SELECT * FROM batches WHERE medicine_id=? AND batch_no=? "
            "AND expiry_date=? ORDER BY id", (mid, batch_no, expiry))
        target = None
        for cand in candidates:  # prefer an exact-price batch
            if money(cand["purchase_price"]) == pp and money(cand["sale_price"]) == sp:
                target = cand
                break
        if target is None and candidates:
            target = candidates[0]
        if target is None:
            resolved.append(((mid, name, batch_no, expiry, qty, pp, sp, line),
                             None, (mid, batch_no, expiry, pp, sp)))
            continue
        bid = target["id"]
        batches.setdefault(bid, dict(target, med_name=name))
        deltas[bid] = deltas.get(bid, 0) + qty
        if bid in price_updates and price_updates[bid] != (pp, sp):
            raise SaleError(
                f"Batch {batch_no} for {name} is listed twice with different "
                "prices. Use one row per batch, or different batch numbers. "
                "Nothing was changed.")
        if money(target["purchase_price"]) != pp:
            other_refs = conn.fetchone(
                "SELECT COUNT(*) AS n FROM purchase_items WHERE batch_id=? "
                "AND purchase_id<>?", (bid, int(purchase_id)))["n"]
            sold_refs = conn.fetchone(
                "SELECT COUNT(*) AS n FROM sale_items WHERE batch_id=?",
                (bid,))["n"]
            exclusive = (not other_refs and not sold_refs
                         and int(target["qty_units"]) == old_qty.get(bid, 0))
            if not exclusive:
                raise SaleError(
                    f"Purchase price for {name} (Batch {batch_no}) cannot be "
                    "changed because stock from this batch has already been "
                    "sold or is shared with another purchase. Keep the "
                    f"original purchase price ({fmt_rs(target['purchase_price'])}"
                    " per unit), or enter the corrected stock under a new "
                    "batch number. Nothing was changed.")
        price_updates[bid] = (pp, sp)
        resolved.append(((mid, name, batch_no, expiry, qty, pp, sp, line),
                         bid, None))

    _check_stock_reversal(batches, old_qty, deltas, "save this edit to")

    # ---- apply (all validation passed) ----
    for bid, delta in deltas.items():
        if delta:
            conn.execute("UPDATE batches SET qty_units=qty_units+? WHERE id=?",
                         (delta, bid))
    for bid, (pp, sp) in price_updates.items():
        conn.execute(
            "UPDATE batches SET purchase_price=?, sale_price=? WHERE id=?",
            (pp, sp, bid))
    created = {}
    conn.execute("DELETE FROM purchase_items WHERE purchase_id=?",
                 (int(purchase_id),))
    for (mid, _name, batch_no, expiry, qty, pp, sp, line), bid, key in resolved:
        if bid is None:
            if key not in created:
                created[key] = conn.insert(
                    "INSERT INTO batches (medicine_id, batch_no, expiry_date, "
                    "qty_units, purchase_price, sale_price, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (mid, batch_no, expiry, 0, pp, sp, now_iso()))
            bid = created[key]
            conn.execute("UPDATE batches SET qty_units=qty_units+? WHERE id=?",
                         (qty, bid))
        conn.execute(
            "INSERT INTO purchase_items (purchase_id, medicine_id, batch_id, "
            "batch_no, expiry_date, qty_units, purchase_price, sale_price, "
            "line_total) VALUES (?,?,?,?,?,?,?,?,?)",
            (int(purchase_id), mid, bid, batch_no, expiry, qty, pp, sp, line))
    conn.execute(
        "UPDATE purchases SET supplier_id=?, purchase_date=?, total=?, paid=?, "
        "notes=? WHERE id=?",
        (int(supplier_id), purchase_date, total, paid, notes, int(purchase_id)))
    return int(purchase_id)


def delete_purchase(conn, purchase_id):
    """Delete a purchase, reversing its stock exactly. Blocked if any of
    its stock was already sold. Supplier payments are supplier-level and
    are never touched; the computed supplier balance stays exact."""
    purchase = conn.fetchone("SELECT * FROM purchases WHERE id=?",
                             (int(purchase_id),))
    if not purchase:
        raise SaleError("Purchase not found.")
    _items, old_qty, batches = _purchase_old_items(conn, int(purchase_id))
    for b in batches.values():
        med = conn.fetchone("SELECT name FROM medicines WHERE id=?",
                            (b["medicine_id"],))
        b["med_name"] = med["name"] if med else "Medicine"
    deltas = {bid: -qty for bid, qty in old_qty.items()}
    _check_stock_reversal(batches, old_qty, deltas, "delete")
    for bid, delta in deltas.items():
        conn.execute("UPDATE batches SET qty_units=qty_units+? WHERE id=?",
                     (delta, bid))
    conn.execute("DELETE FROM purchase_items WHERE purchase_id=?",
                 (int(purchase_id),))
    conn.execute("DELETE FROM purchases WHERE id=?", (int(purchase_id),))
    return int(purchase_id)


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


def _ledger_finish(opening_entry, entries):
    """Chronological entries (opening pinned first) with running balance."""
    entries.sort(key=lambda e: (str(e["date"])[:10], str(e.pop("_ts", "")),
                                e.pop("_seq", 0)))
    if opening_entry:
        entries.insert(0, opening_entry)
    running = 0.0
    for e in entries:
        running = money(running + e["debit"] - e["credit"])
        e["running"] = running
    return entries


def supplier_ledger(conn, supplier_id):
    """Gross supplier ledger: stock purchased vs payments, baqi running.

    Debit = purchase total, credit = paid at purchase + later payments.
    Summary balance == supplier_balance() (opening included)."""
    sup = conn.fetchone("SELECT * FROM suppliers WHERE id=?", (supplier_id,))
    if not sup:
        return None
    opening = money(sup["opening_balance"])
    entries, seq = [], 0
    total_purchased = paid_at_purchase = payments = 0.0
    purchases = conn.fetchall(
        "SELECT * FROM purchases WHERE supplier_id=? ORDER BY id", (supplier_id,))
    for p in purchases:
        seq += 1
        total_purchased = money(total_purchased + money(p["total"]))
        paid_at_purchase = money(paid_at_purchase + money(p["paid"]))
        entries.append({"date": str(p["purchase_date"])[:10],
                        "label": f"Stock purchased — {p['invoice_no'] or 'Purchase'}",
                        "debit": money(p["total"]), "credit": money(p["paid"]),
                        "ref_type": "purchase", "ref_id": p["id"],
                        "_ts": p["created_at"], "_seq": seq})
    for p in conn.fetchall(
            "SELECT * FROM supplier_payments WHERE supplier_id=? ORDER BY id",
            (supplier_id,)):
        seq += 1
        payments = money(payments + money(p["amount"]))
        entries.append({"date": str(p["payment_date"])[:10],
                        "label": "Payment" + (f" — {p['notes']}" if p["notes"] else ""),
                        "debit": 0.0, "credit": money(p["amount"]),
                        "ref_type": None, "ref_id": None,
                        "_ts": p["created_at"], "_seq": seq})
    opening_entry = None
    if opening != 0:
        opening_entry = {"date": str(sup["created_at"])[:10],
                         "label": "Opening balance", "debit": opening,
                         "credit": 0.0, "ref_type": None, "ref_id": None}
    total_paid = money(paid_at_purchase + payments)
    summary = {"opening": opening, "total_purchased": total_purchased,
               "paid_at_purchase": paid_at_purchase, "payments": payments,
               "total_paid": total_paid, "purchase_count": len(purchases),
               "balance": money(opening + total_purchased - total_paid)}
    return {"summary": summary,
            "entries": _ledger_finish(opening_entry, entries)}


def customer_ledger(conn, customer_id):
    """Gross customer ledger: sales (cash/udhaar) vs cash received.

    Debit = sale total, credit = cash paid at sale + later payments +
    sale-return udhaar adjustments. Balance == customer_balance()."""
    cust = conn.fetchone("SELECT * FROM customers WHERE id=?", (customer_id,))
    if not cust:
        return None
    opening = money(cust["opening_balance"])
    entries, seq = [], 0
    total_sales = cash_at_sale = udhaar_given = 0.0
    payments = returns_adjusted = 0.0
    sales = conn.fetchall(
        "SELECT * FROM sales WHERE customer_id=? ORDER BY id", (customer_id,))
    for s in sales:
        seq += 1
        total_sales = money(total_sales + money(s["total"]))
        cash_at_sale = money(cash_at_sale + money(s["paid"]))
        udhaar_given = money(udhaar_given + money(s["due"]))
        entries.append({"date": str(s["sale_date"])[:10],
                        "label": f"Sale — {s['invoice_no'] or 'Sale'}",
                        "debit": money(s["total"]), "credit": money(s["paid"]),
                        "ref_type": "sale", "ref_id": s["id"],
                        "_ts": s["created_at"], "_seq": seq})
    for r in conn.fetchall(
            "SELECT r.*, s.invoice_no FROM sale_returns r "
            "JOIN sales s ON s.id=r.sale_id "
            "WHERE s.customer_id=? AND r.due_adjusted>0 ORDER BY r.id",
            (customer_id,)):
        seq += 1
        returns_adjusted = money(returns_adjusted + money(r["due_adjusted"]))
        entries.append({"date": str(r["return_date"])[:10],
                        "label": "Sale return adjusted against udhaar"
                                 + (f" ({r['invoice_no']})" if r["invoice_no"] else ""),
                        "debit": 0.0, "credit": money(r["due_adjusted"]),
                        "ref_type": None, "ref_id": None,
                        "_ts": r["created_at"], "_seq": seq})
    for p in conn.fetchall(
            "SELECT * FROM customer_payments WHERE customer_id=? ORDER BY id",
            (customer_id,)):
        seq += 1
        payments = money(payments + money(p["amount"]))
        entries.append({"date": str(p["payment_date"])[:10],
                        "label": "Payment received"
                                 + (f" — {p['notes']}" if p["notes"] else ""),
                        "debit": 0.0, "credit": money(p["amount"]),
                        "ref_type": None, "ref_id": None,
                        "_ts": p["created_at"], "_seq": seq})
    opening_entry = None
    if opening != 0:
        opening_entry = {"date": str(cust["created_at"])[:10],
                         "label": "Opening balance", "debit": opening,
                         "credit": 0.0, "ref_type": None, "ref_id": None}
    cash_received = money(cash_at_sale + payments)
    summary = {"opening": opening, "total_sales": total_sales,
               "cash_at_sale": cash_at_sale, "udhaar_given": udhaar_given,
               "payments": payments, "returns_adjusted": returns_adjusted,
               "cash_received": cash_received, "sale_count": len(sales),
               "balance": money(opening + total_sales - cash_received
                                - returns_adjusted)}
    return {"summary": summary,
            "entries": _ledger_finish(opening_entry, entries)}


def company_stock_stats(conn):
    """Per medicine-company: medicines count, stock purchased value
    (Σ purchase qty × unit purchase cost) and current stock value."""
    rows = conn.fetchall(
        "SELECT co.id, co.name, "
        "(SELECT COUNT(*) FROM medicines m WHERE m.company_id=co.id) "
        "  AS medicines_count, "
        "COALESCE((SELECT SUM(pi.qty_units * pi.purchase_price) "
        "  FROM purchase_items pi JOIN medicines m ON m.id=pi.medicine_id "
        "  WHERE m.company_id=co.id), 0) AS stock_purchased, "
        "COALESCE((SELECT SUM(b.qty_units * b.purchase_price) "
        "  FROM batches b JOIN medicines m ON m.id=b.medicine_id "
        "  WHERE m.company_id=co.id), 0) AS stock_value "
        "FROM companies co ORDER BY co.name")
    for r in rows:
        r["medicines_count"] = int(r["medicines_count"] or 0)
        r["stock_purchased"] = money(r["stock_purchased"])
        r["stock_value"] = money(r["stock_value"])
    return rows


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
