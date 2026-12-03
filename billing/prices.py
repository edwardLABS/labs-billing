"""Price templates: each customer's prices per QuickBooks company and job scope, with effective dates.

A scope can have several lines (one per QuickBooks product/service); together they are the starting
billing lines for a job of that scope. Lines with no customer are the office's defaults, used when the
customer has no lines for that scope. A new price for the same customer, company, scope and product ends
the open line the day before, so older jobs keep the price they were done at. Nothing is ever overwritten.
"""
import datetime
import logging
import time

from . import config, connector, db, joblog, qbo
from .auth import ACCOUNTING, ACCOUNTS, ADMIN, MANAGER, BLError

UNITS = ["per job", "per sample", "per hour", "per day", "per mile"]


def _date(value, label):
    try:
        return datetime.date.fromisoformat(str(value or "").strip()).isoformat()
    except ValueError:
        raise BLError(f"{label} must be a date, like 25 Nov 2026.")


def rate_cents(value):
    try:
        cents = int(round(float(str(value).replace(",", "").replace("$", "").strip()) * 100))
    except ValueError:
        raise BLError("Enter the rate as a number, for example 85.00.")
    if cents <= 0 or cents > 100_000_000:
        raise BLError("The rate must be more than 0 and less than 1,000,000.")
    return cents


def list_lines(user, register_id=None, office=None, company=None):
    user.require(MANAGER, *ACCOUNTS)
    sql, args = "SELECT * FROM price_lines WHERE 1=1", []
    if register_id:
        sql += " AND register_id=?"
        args.append(int(register_id))
    elif office:
        user.require_office(office)
        sql += " AND register_id IS NULL AND office=?"
        args.append(office)
    else:
        sql += " AND register_id IS NOT NULL"
    if company:
        sql += " AND company=?"
        args.append(company)
    found = db.rows(sql + " ORDER BY customer_name, office, company, scope_name, eff_from DESC", args)
    today = datetime.date.today().isoformat()
    for line in found:
        line["current"] = line["eff_from"] <= today and (not line["eff_to"] or line["eff_to"] >= today)
        line["ended"] = bool(line["eff_to"] and line["eff_to"] < today)
    return found


def customers_with_templates(user):
    user.require(MANAGER, *ACCOUNTS)
    return db.rows("SELECT register_id, MAX(customer_name) AS customer_name, COUNT(*) AS lines FROM price_lines"
                   " WHERE register_id IS NOT NULL GROUP BY register_id ORDER BY MAX(customer_name)")


def add_line(user, p):
    user.require(ACCOUNTING, ADMIN)
    company = p.get("company")
    if company not in config.COMPANIES:
        raise BLError("Pick a QuickBooks company.")
    register_id, office, customer_name = p.get("register_id"), None, None
    if register_id:
        register_id = int(register_id)
        customer_name = connector.name(register_id)
        if not customer_name:
            raise BLError("That customer is not in the customer list.")
    else:
        register_id = None
        office = p.get("office")
        if not db.row("SELECT code FROM offices WHERE code=?", (office or "",)):
            raise BLError("Pick a customer, or an office for an office default price.")
        user.require_office(office)
    scope = next((s for s in joblog.scopes() if str(s["id"]) == str(p.get("scope_id"))), None)
    if not scope:
        raise BLError("Pick the job scope this price is for.")
    item = next((i for i in qbo.items(company) if i["id"] == str(p.get("qb_item_id") or "")), None)
    if not item:
        raise BLError("Pick the QuickBooks product/service for this price.")
    unit = p.get("unit")
    if unit not in UNITS:
        raise BLError("Pick a unit.")
    rate = rate_cents(p.get("rate"))
    eff_from = _date(p.get("eff_from"), "Effective from")
    eff_to = _date(p["eff_to"], "Effective to") if p.get("eff_to") else None
    if eff_to and eff_to < eff_from:
        raise BLError("Effective to can't be before effective from.")
    same = ("company=? AND scope_id=? AND qb_item_id=? AND "
            + ("register_id=?" if register_id else "register_id IS NULL AND office=?"))
    key = (company, scope["id"], item["id"], register_id or office)
    now = int(time.time())
    with db.transaction():
        for old in db.rows("SELECT * FROM price_lines WHERE " + same, key):
            old_to = old["eff_to"] or "9999-12-31"
            new_to = eff_to or "9999-12-31"
            if old["eff_from"] > new_to or old_to < eff_from:
                continue   # no overlap
            if not old["eff_to"] and old["eff_from"] < eff_from:
                # The open price ends the day before the new one starts.
                end = (datetime.date.fromisoformat(eff_from) - datetime.timedelta(days=1)).isoformat()
                db.run("UPDATE price_lines SET eff_to=?, ended_by=?, ended_at=? WHERE id=?", (end, user.name, now, old["id"]))
                continue
            raise BLError(f"This overlaps the {scope['name']} / {item['name']} price from {old['eff_from']}"
                          f"{' to ' + old['eff_to'] if old['eff_to'] else ''}. Change the dates or end that price first.")
        new_id = db.insert(
            "INSERT INTO price_lines (register_id, customer_name, office, company, scope_id, scope_name, qb_item_id,"
            " qb_item_name, unit, rate_cents, eff_from, eff_to, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (register_id, customer_name, office, company, scope["id"], scope["name"], item["id"], item["name"],
             unit, rate, eff_from, eff_to, user.name, now))
    return {"id": new_id}


def end_line(user, line_id, eff_to):
    user.require(ACCOUNTING, ADMIN)
    line = db.row("SELECT * FROM price_lines WHERE id=?", (int(line_id),))
    if not line:
        raise BLError("Price line not found.", status=404)
    if line["office"]:
        user.require_office(line["office"])
    eff_to = _date(eff_to, "End date")
    if eff_to < line["eff_from"]:
        raise BLError("The end date can't be before the price starts.")
    db.run("UPDATE price_lines SET eff_to=?, ended_by=?, ended_at=? WHERE id=?", (eff_to, user.name, int(time.time()), line["id"]))
    return {"ok": True}


def delete_line(user, line_id):
    """Admin: remove a template line made by mistake (for example a test price). Lines that priced a job are kept;
    end those instead, so the job's price history stays complete."""
    user.require(ADMIN)
    line = db.row("SELECT * FROM price_lines WHERE id=?", (int(line_id),))
    if not line:
        raise BLError("Price line not found.", status=404)
    for table in ("job_prices", "job_price_lines", "row_price_lines"):
        if db.row(f"SELECT 1 AS x FROM {table} WHERE price_line_id=?", (line["id"],)):
            raise BLError("This price was already used to price a job, so it can't be deleted. End it instead.")
    db.run("DELETE FROM price_lines WHERE id=?", (line["id"],))
    logging.getLogger(__name__).warning("Price line %s deleted by %s: %s", line["id"], user.name,
                                        {k: line[k] for k in ("customer_name", "office", "company", "scope_name",
                                                              "qb_item_name", "rate_cents", "eff_from", "eff_to")})
    return {"ok": True}


def lookup_all(register_id, office, company, scope_id, job_date, currency=None):
    """All template lines in effect on the job date: the customer's own, else the office defaults.
    A customer's own lines are in that customer's currency. Office defaults are in the usual currency
    (USD), so they never fill in for a customer billed in another currency (SGD)."""
    when = job_date or datetime.date.today().isoformat()
    base = ("SELECT * FROM price_lines WHERE company=? AND scope_id=? AND eff_from<=?"
            " AND (eff_to IS NULL OR eff_to>=?) AND ")
    found = []
    if register_id:
        found = db.rows(base + "register_id=? ORDER BY id", (company, scope_id, when, when, register_id))
    if not found and (currency or config.INVOICE_CURRENCY) == config.INVOICE_CURRENCY:
        found = db.rows(base + "register_id IS NULL AND office=? ORDER BY id", (company, scope_id, when, when, office))
    return found


def lookup(register_id, office, company, scope_id, job_date):
    """The price line in effect on the job date: the customer's own first, else the office default."""
    when = job_date or datetime.date.today().isoformat()
    base = ("SELECT * FROM price_lines WHERE company=? AND scope_id=? AND eff_from<=?"
            " AND (eff_to IS NULL OR eff_to>=?) AND ")
    found = None
    if register_id:
        found = db.row(base + "register_id=? ORDER BY eff_from DESC", (company, scope_id, when, when, register_id))
    if not found:
        found = db.row(base + "register_id IS NULL AND office=? ORDER BY eff_from DESC", (company, scope_id, when, when, office))
    return found
