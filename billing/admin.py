"""Admin settings: people and their offices, offices, QuickBooks connections, each office's
QuickBooks Location, the tax code put on invoice lines, and the product/service for each cost type."""
import json
import logging
import re
import time

from . import config, db, joblog, qbo, sync
from .auth import ADMIN, BLError

log = logging.getLogger(__name__)

COST_TYPES = ["Packaging", "Shipping", "Mileage", "Other"]


def billing_tax_code(company):
    from . import billing
    return billing.tax_code(company)


def users(user):
    user.require(ADMIN)
    found = db.rows("SELECT email, name, offices, last_seen FROM users ORDER BY LOWER(COALESCE(name, email))")
    for u in found:
        u["offices"] = [o for o in u["offices"].split(",") if o]
    return found


def save_user(user, body):
    user.require(ADMIN)
    email = str(body.get("email") or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        raise BLError("Enter the person's sign-in email address.")
    valid = {o["code"] for o in db.rows("SELECT code FROM offices")}
    offices = sorted({str(o).upper() for o in body.get("offices") or []})
    if any(o not in valid for o in offices):
        raise BLError("Unknown office.")
    name = str(body.get("name") or "").strip()[:200] or None
    if db.row("SELECT email FROM users WHERE email=?", (email,)):
        db.run("UPDATE users SET offices=?, name=COALESCE(?, name) WHERE email=?", (",".join(offices), name, email))
    else:
        db.run("INSERT INTO users (email, name, offices) VALUES (?,?,?)", (email, name, ",".join(offices)))
    return {"ok": True}


def offices():
    return db.rows("SELECT code, name, active FROM offices ORDER BY code")


def _cost_types():
    seen = {k["cost_type"] for j in (joblog.ready_jobs() if _safe() else []) for k in j.get("costs") or []}
    return sorted(set(COST_TYPES) | seen)


def _safe():
    try:
        joblog.ready_jobs()
        return True
    except BLError:
        return False


def _billing():
    from . import billing
    return billing


def quickbooks(user):
    """Everything an admin sets up per QuickBooks company."""
    user.require(ADMIN)
    out = []
    for key, name in config.COMPANIES.items():
        entry = {"key": key, "name": name, "connection": qbo.connection(key), "tax_code": billing_tax_code(key) or "none",
                 "global_tax": db.setting("global_tax:" + key) == "1",
                 "taxable_code": _billing().taxable_code(key),
                 "taxable": {o["code"]: _billing().office_taxable(key, o["code"]) for o in db.rows("SELECT code FROM offices")},
                 "locations": {r["office"]: r for r in db.rows("SELECT * FROM locations WHERE company=?", (key,))},
                 "country_location": key in config.COUNTRY_LOCATION_COMPANIES,
                 "payment_info": db.setting("payment_info:" + key) or "",
                 "bank_accounts": bank_accounts(key), "bank_default": db.setting("bank_default:" + key) or "",
                 "cost_items": {}, "error": None, "field_names": qbo.field_names(key), "field_roles": qbo.FIELD_ROLES,
                 "location_values": {o["code"]: qbo.location_value(key, o["code"], o["name"])
                                     for o in db.rows("SELECT code, name FROM offices ORDER BY code")}}
        for t in ["*"] + _cost_types():
            raw = db.setting(f"cost_item:{key}:{t}")
            entry["cost_items"][t] = json.loads(raw) if raw else None
        if entry["connection"]["connected"]:
            entry["realm_problem"] = qbo.realm_problem(key, entry["connection"].get("realm_id"))
            try:
                entry["qb_locations"] = qbo.locations(key)
                entry["qb_items"] = qbo.all_items(key)
                entry["allowed_items"] = qbo.allowed_items(key)
                entry["qb_tax_codes"] = qbo.tax_codes(key)
                entry["custom_fields"] = qbo.sales_custom_fields(key) + qbo.invoice_custom_fields(key)
                qbo.forget_fields(key)
                entry["fields"] = {role: (dict(f, dropdown=qbo.is_dropdown(key, f["id"])) if f else None)
                                   for role, f in qbo.invoice_fields(key).items()}
            except BLError as err:
                entry["error"] = err.message
        out.append(entry)
    from . import billing
    return {"companies": out, "cost_types": _cost_types(), "last_check": sync.last_check(),
            "numbers": {"mode": config.INVOICE_NUMBERS, "runs": billing.number_runs()},
            "background_error": db.setting("background_error"), "qbo_mode": config.QBO_MODE}


BANK_FIELDS = [("payment_by", "Payment by"), ("account_name", "Account name"), ("bank_name", "Bank name"),
               ("bank_address", "Bank address"), ("aba", "ABA"), ("routing", "Routing"),
               ("account_number", "Account number"), ("swift", "SWIFT"), ("currency", "Currency")]


def bank_accounts(company):
    """Bank accounts an Admin lists for a company (Ed, 2026-12-03); the default one prints on invoices."""
    try:
        return json.loads(db.setting("bank_accounts:" + company) or "[]")
    except ValueError:
        return []


def default_bank(company):
    accts = bank_accounts(company)
    want = db.setting("bank_default:" + company) or ""
    return next((a for a in accts if a.get("id") == want), accts[0] if len(accts) == 1 else None)


def set_bank_accounts(company, accounts, default_id):
    clean = []
    for i, a in enumerate(accounts[:20]):
        if not isinstance(a, dict):
            continue
        row = {k: str(a.get(k) or "").strip()[:300 if k == "bank_address" else 120] for k, _ in BANK_FIELDS}
        if not any(row.values()):
            continue
        row["id"] = str(a.get("id") or "").strip()[:40] or f"b{int(time.time() * 1000)}{i}"
        clean.append(row)
    ids = [a["id"] for a in clean]
    if len(set(ids)) != len(ids):
        raise BLError("Two bank accounts have the same id.")
    default_id = str(default_id or "")
    if clean and default_id not in ids:
        if len(clean) == 1:
            default_id = ids[0]
        else:
            raise BLError("Pick which bank account is the default.")
    db.set_setting("bank_accounts:" + company, json.dumps(clean))
    db.set_setting("bank_default:" + company, default_id if clean else "")


def save_quickbooks(user, body):
    user.require(ADMIN)
    company = body.get("company")
    if company not in config.COMPANIES:
        raise BLError("Unknown company.")
    if isinstance(body.get("field_names"), dict):
        qbo.set_field_names(company, body["field_names"])
    if isinstance(body.get("location_values"), dict):
        qbo.set_location_values(company, body["location_values"])
    if "payment_info" in body:      # printed at the foot of billing's invoice PDF (Ed, 2026-12-03)
        db.set_setting("payment_info:" + company, str(body.get("payment_info") or "").strip()[:2000])
    if isinstance(body.get("bank_accounts"), list):
        set_bank_accounts(company, body["bank_accounts"], body.get("bank_default"))
    if "allowed_items" in body:     # a list of item ids, or null = allow every item
        qbo.set_allowed_items(company, body["allowed_items"] if isinstance(body["allowed_items"], list) else None)
    qb_locations = qbo.locations(company) if any((body.get("locations") or {}).values()) else []
    qb_taxes = qbo.tax_codes(company) if body.get("tax_code") not in (None, "", "none") or body.get("taxable_code") else []
    with db.transaction():
        for office, loc_id in (body.get("locations") or {}).items():
            if not loc_id:
                db.run("DELETE FROM locations WHERE company=? AND office=?", (company, office))
                continue
            loc = next((l for l in qb_locations if l["id"] == str(loc_id)), None)
            if not loc or not db.row("SELECT code FROM offices WHERE code=?", (office,)):
                raise BLError("Unknown office or QuickBooks location.")
            db.run("DELETE FROM locations WHERE company=? AND office=?", (company, office))
            db.run("INSERT INTO locations (company, office, qb_location_id, qb_location_name) VALUES (?,?,?,?)",
                   (company, office, loc["id"], loc["name"]))
        if body.get("tax_code") == "none":
            db.set_setting("tax_code:" + company, "none")
        elif body.get("tax_code"):
            if not any(t["id"] == str(body["tax_code"]) for t in qb_taxes):
                raise BLError("Unknown tax code.")
            db.set_setting("tax_code:" + company, str(body["tax_code"]))
        if body.get("taxable_code"):
            if not any(t["id"] == str(body["taxable_code"]) for t in qb_taxes):
                raise BLError("Unknown tax code.")
            db.set_setting("taxable_code:" + company, str(body["taxable_code"]))
        for office, on in (body.get("taxable") or {}).items():
            if not db.row("SELECT code FROM offices WHERE code=?", (office,)):
                raise BLError("Unknown office.")
            db.set_setting(f"taxable:{company}:{office}", "1" if on else "0")
        if "global_tax" in body:
            db.set_setting("global_tax:" + company, "1" if body["global_tax"] else "0")
    return quickbooks(user)


def seed_fake():
    """Desktop testing: pretend QuickBooks is already set up."""
    if config.QBO_MODE != "fake" or db.setting("fake_seeded"):
        return
    for company in config.COMPANIES:
        locs = qbo.locations(company)
        for office, loc in zip(("H", "W", "R"), locs):
            db.run("INSERT INTO locations (company, office, qb_location_id, qb_location_name) VALUES (?,?,?,?)",
                   (company, office, loc["id"], loc["name"]))
    db.set_setting("fake_seeded", "1")


# ---------------------------------------------------------------- going live (Ed, 2026-11-29 / 2026-12-02)

ERASE_TABLES = ("invoice_events", "invoice_lines", "invoices", "invoice_sequences", "qb_changes", "job_price_lines",
                "job_prices", "row_price_lines", "row_prices", "fake_qbo")
# Settings that belong to the test invoices and drafts. Ed, 2026-12-02: keep everything entered on the Admin pages
# (users, price templates, QuickBooks settings and sign-in, locations, printed fields, tax, cost items, pick-list).
ERASE_SETTINGS = ("cost_pick:", "cost_edit:", "row_ref:", "renumber_from:", "last_check", "background_error", "fake_")


def erase_test_data(user, confirm):
    """Admin, once, before connecting the live QuickBooks files: erase every invoice, price set on a job and number
    run. A copy of everything erased is kept in the erase_backups table first. Admin page entries are kept."""
    user.require(ADMIN)
    if confirm != "ERASE":
        raise BLError("Type ERASE to confirm.")
    counts, backup = {}, {}
    with db.transaction():
        db.run("CREATE TABLE IF NOT EXISTS erase_backups (at BIGINT NOT NULL, by_name TEXT, data TEXT NOT NULL)")
        for t in ERASE_TABLES:
            backup[t] = db.rows(f"SELECT * FROM {t}")
            counts[t] = len(backup[t])
        backup["settings"] = [r for prefix in ERASE_SETTINGS
                              for r in db.rows("SELECT key, value FROM settings WHERE key LIKE ?", (prefix + "%",))]
        counts["settings"] = len(backup["settings"])
        db.run("INSERT INTO erase_backups (at, by_name, data) VALUES (?,?,?)",
               (int(time.time()), user.name, json.dumps(backup, default=str)))
        for t in ERASE_TABLES:
            db.run(f"DELETE FROM {t}")
        for prefix in ERASE_SETTINGS:
            db.run("DELETE FROM settings WHERE key LIKE ?", (prefix + "%",))
    qbo.forget_lists()
    log.warning("Billing test data erased by %s: %s", user.name, counts)
    return {"erased": counts}


def remap_items(user, company):
    """Admin, after connecting a live file: point each price template line at the live product/service with the same
    name. Returns the names that have no match, to fix on the Price templates page."""
    user.require(ADMIN)
    if company not in config.COMPANIES:
        raise BLError("Unknown company.")
    live = {i["name"].strip().lower(): i for i in qbo.all_items(company)}
    moved, missing = 0, set()
    with db.transaction():
        for r in db.rows("SELECT id, qb_item_id, qb_item_name FROM price_lines WHERE company=?", (company,)):
            item = live.get((r["qb_item_name"] or "").strip().lower())
            if not item:
                missing.add(r["qb_item_name"])
            elif item["id"] != r["qb_item_id"]:
                db.run("UPDATE price_lines SET qb_item_id=?, qb_item_name=? WHERE id=?", (item["id"], item["name"], r["id"]))
                moved += 1
    return {"moved": moved, "missing": sorted(missing)}
