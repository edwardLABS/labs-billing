"""Analysis worksheet (Ed, 2026-12-04/05).

Tests are done while a job is In progress; Accounting reads the COA and ticks what was tested on the job's
analysis worksheet (the "Analysis" button on every job). Each test is priced from the customer's analysis price
list for the job's office (else the office default list) on the job date; a price can be changed on the worksheet
(no reason needed; the approver sees "changed from"), and a one-off custom test can be added to one worksheet.

The master list (tests, their methods and each method's revisions) is edited by Admins only. Different revisions
of a test cost the same: the price is on the test, the revision is just recorded. A package is a saved set of
tests and quantities (no prices), edited on Price templates by Accounting and Admins, used to fill a worksheet.

On the invoice the worksheet becomes one "Analysis" line per job (default), or one line per test (a switch on each
invoice). Every test goes on the QuickBooks product for analysis of the job's office (an Admin can pick it). The
line keeps the tests as built, so the approver and anyone later can open "View tests". On a job with several
customers, each customer is priced from its own list times its share.
"""
import datetime
import json
import pathlib
import threading
import time

from . import config, connector, db, qbo
from .auth import ACCOUNTING, ACCOUNTS, ADMIN, MANAGER, BLError

SEED = pathlib.Path(__file__).with_name("analysis_seed.json")
_pf = threading.local()     # rows and price lists read once for many jobs (the queue, building an invoice)


# ---------------------------------------------------------------- master list

def seed():
    """Load the first master list (Ed's corrected list, 5 Dec 2026) into an empty database."""
    if db.row("SELECT id FROM analysis_tests LIMIT 1") or not SEED.exists():
        return
    data = json.loads(SEED.read_text(encoding="utf-8"))
    with db.transaction():
        for pos, t in enumerate(data):
            tid = db.insert("INSERT INTO analysis_tests (name, unit, fuel_types, billed_as, charge, note, active, position)"
                            " VALUES (?,?,?,?,?,?,1,?)", (t["name"], t.get("unit") or None, ", ".join(t.get("fuel_types") or []),
                                                         t.get("billed_as") or None, 1 if t.get("charge", True) else 0,
                                                         t.get("note") or None, (pos + 1) * 10))
            for mpos, m in enumerate(t.get("methods") or []):
                mid = db.insert("INSERT INTO analysis_methods (test_id, standard, method, procedure, active, position)"
                                " VALUES (?,?,?,?,1,?)", (tid, m.get("standard") or None, m["method"], m.get("procedure") or None,
                                                          (mpos + 1) * 10))
                for r in m.get("revisions") or []:
                    db.run("INSERT INTO analysis_revisions (method_id, revision, is_current) VALUES (?,?,?)",
                           (mid, r, 1 if r == m.get("current") else 0))


def method_label(m, revision=None):
    """ASTM D4052-22, ISO 12185:2024, IP 501 (2005), ASTM D93-26 Proc. B."""
    std, num = (m.get("standard") or "").strip(), (m.get("method") or "").strip()
    rev = revision if revision is not None else m.get("current_revision")
    text = f"{std} {num}".strip()
    if rev:
        text += f"-{rev}" if std == "ASTM" else f":{rev}" if std == "ISO" else f" ({rev})"
    if m.get("procedure"):
        text += f" Proc. {m['procedure']}"
    return text


def _master_rows():
    tests = db.rows("SELECT * FROM analysis_tests ORDER BY position, id")
    methods = db.rows("SELECT * FROM analysis_methods ORDER BY position, id")
    revs = db.rows("SELECT * FROM analysis_revisions ORDER BY id")
    by_method = {}
    for r in revs:
        by_method.setdefault(r["method_id"], []).append({"id": r["id"], "revision": r["revision"], "current": bool(r["is_current"])})
    by_test = {}
    for m in methods:
        m = dict(m, revisions=by_method.get(m["id"], []), active=bool(m["active"]))
        cur = next((r["revision"] for r in m["revisions"] if r["current"]), None)
        m["current_revision"] = cur
        m["label"] = method_label(m)
        by_test.setdefault(m["test_id"], []).append(m)
    out = []
    for t in tests:
        out.append(dict(t, active=bool(t["active"]), charge=bool(t["charge"]),
                        fuel_types=[f.strip() for f in (t["fuel_types"] or "").split(",") if f.strip()],
                        methods=by_test.get(t["id"], [])))
    return out


def master(user):
    user.require(MANAGER, *ACCOUNTS)
    return {"tests": _master_rows(), "fuel_types": FUEL_TYPES}


FUEL_TYPES = ["Diesel", "Fuel oil"]


def _clean(text, n=200):
    return " ".join(str(text or "").split())[:n]


def save_test(user, body):
    """Admin adds or changes a test of the master list. Hiding a test keeps it on worksheets already filled."""
    user.require(ADMIN)
    name = _clean(body.get("name"))
    if not name:
        raise BLError("Type the test's name.")
    fuels = body.get("fuel_types")
    fuels = ", ".join(_clean(f, 40) for f in (fuels if isinstance(fuels, list) else str(fuels or "").split(",")) if _clean(f, 40))
    vals = (name, _clean(body.get("unit"), 40) or None, fuels, _clean(body.get("billed_as")) or None,
            0 if body.get("charge") is False else 1, _clean(body.get("note"), 300) or None, 0 if body.get("active") is False else 1)
    tid = body.get("id")
    same = db.row("SELECT id FROM analysis_tests WHERE LOWER(name)=?", (name.lower(),))
    if same and str(same["id"]) != str(tid or ""):
        raise BLError(f"There is already a test called {name}.")
    if tid:
        if not db.row("SELECT id FROM analysis_tests WHERE id=?", (int(tid),)):
            raise BLError("Test not found.", status=404)
        db.run("UPDATE analysis_tests SET name=?, unit=?, fuel_types=?, billed_as=?, charge=?, note=?, active=? WHERE id=?",
               vals + (int(tid),))
    else:
        last = db.row("SELECT MAX(position) AS p FROM analysis_tests")
        tid = db.insert("INSERT INTO analysis_tests (name, unit, fuel_types, billed_as, charge, note, active, position)"
                        " VALUES (?,?,?,?,?,?,?,?)", vals + (((last or {}).get("p") or 0) + 10,))
    return {"ok": True, "id": int(tid), "tests": _master_rows()}


def save_method(user, body):
    """Admin adds or changes a method of a test, with its revisions (one is current: new worksheets start on it)."""
    user.require(ADMIN)
    test = db.row("SELECT id FROM analysis_tests WHERE id=?", (int(body.get("test_id") or 0),))
    if not test:
        raise BLError("Pick the test this method is for.")
    number = _clean(body.get("method"), 60)
    if not number:
        raise BLError("Type the method, for example D4052.")
    revs = body.get("revisions")
    revs = [_clean(r, 30) for r in (revs if isinstance(revs, list) else str(revs or "").split(","))]
    revs = list(dict.fromkeys(r for r in revs if r))
    current = _clean(body.get("current"), 30) or (revs[-1] if revs else "")
    if current and current not in revs:
        revs.append(current)
    vals = (_clean(body.get("standard"), 20) or None, number, _clean(body.get("procedure"), 20) or None,
            0 if body.get("active") is False else 1)
    mid = body.get("id")
    with db.transaction():
        if mid:
            if not db.row("SELECT id FROM analysis_methods WHERE id=? AND test_id=?", (int(mid), test["id"])):
                raise BLError("Method not found.", status=404)
            db.run("UPDATE analysis_methods SET standard=?, method=?, procedure=?, active=? WHERE id=?", vals + (int(mid),))
        else:
            last = db.row("SELECT MAX(position) AS p FROM analysis_methods WHERE test_id=?", (test["id"],))
            mid = db.insert("INSERT INTO analysis_methods (standard, method, procedure, active, test_id, position)"
                            " VALUES (?,?,?,?,?,?)", vals + (test["id"], ((last or {}).get("p") or 0) + 10))
        # Worksheets keep the revision as text, so the list can be replaced.
        db.run("DELETE FROM analysis_revisions WHERE method_id=?", (int(mid),))
        for r in revs:
            db.run("INSERT INTO analysis_revisions (method_id, revision, is_current) VALUES (?,?,?)",
                   (int(mid), r, 1 if r == current else 0))
    return {"ok": True, "id": int(mid), "tests": _master_rows()}


# ---------------------------------------------------------------- the QuickBooks product for analysis

def item_for(company, office):
    """The QuickBooks product/service analysis is billed on for an office: the Admin's pick, else the one product
    named "Analysis..." for that office (like "Analysis- Wilmington"). None when it can't be told."""
    found = qbo.items(company)
    saved = db.setting(f"analysis_item:{company}:{office}")
    if saved:
        pick = next((i for i in found if i["id"] == saved), None)
        if pick:
            return pick
    named = [i for i in found if i["name"].strip().lower().startswith("analysis")]
    office_name = (db.row("SELECT name FROM offices WHERE code=?", (office,)) or {}).get("name") or ""
    mine = [i for i in named if office_name and office_name.lower() in i["name"].lower()]
    if len(mine) == 1:
        return mine[0]
    if len(named) == 1:
        return named[0]
    return None


def items_setup(user):
    user.require(ADMIN)
    offices = db.rows("SELECT code, name FROM offices WHERE active=1 ORDER BY code")
    out = []
    for company in config.COMPANIES:
        try:
            choices = [{"id": i["id"], "name": i["name"]} for i in qbo.items(company)]
        except BLError as err:
            out.append({"company": company, "error": err.message, "offices": []})
            continue
        out.append({"company": company, "items": choices, "offices": [
            {"office": o["code"], "name": o["name"], "saved": db.setting(f"analysis_item:{company}:{o['code']}"),
             "used": (item_for(company, o["code"]) or {}).get("id")} for o in offices]})
    return out


def save_item(user, body):
    user.require(ADMIN)
    company, office, item_id = body.get("company"), body.get("office"), str(body.get("qb_item_id") or "")
    if company not in config.COMPANIES or not db.row("SELECT code FROM offices WHERE code=?", (office or "",)):
        raise BLError("Pick the company and office.")
    if not item_id:
        db.run("DELETE FROM settings WHERE key=?", (f"analysis_item:{company}:{office}",))
        return {"ok": True}
    if not any(i["id"] == item_id for i in qbo.items(company)):
        raise BLError("Pick a QuickBooks product/service from the list.")
    db.set_setting(f"analysis_item:{company}:{office}", item_id)
    return {"ok": True}


# ---------------------------------------------------------------- price lists

CURRENCIES = ("USD", "SGD")


def _date(value, label):
    try:
        return datetime.date.fromisoformat(str(value or "").strip()).isoformat()
    except ValueError:
        raise BLError(f"{label} must be a date, like 25 Nov 2026.")


def _rate(value):
    try:
        cents = int(round(float(str(value).replace(",", "").replace("$", "").strip()) * 100))
    except ValueError:
        raise BLError("Enter each price as a number, for example 85.00.")
    if cents < 0 or cents > 100_000_000:
        raise BLError("A price must be 0 or more and less than 1,000,000.")
    return cents


def price_list(user, register_id=None, office=None, currency=None):
    """One analysis price list: a customer's for one office, or the office default (register_id empty).
    Every price row with its dates, newest first per test; 'current' = in effect today."""
    user.require(MANAGER, *ACCOUNTS)
    if not db.row("SELECT code FROM offices WHERE code=?", (office or "",)):
        raise BLError("Pick an office.")
    user.require_office(office)
    currency = currency if currency in CURRENCIES else config.INVOICE_CURRENCY
    sql = "SELECT * FROM analysis_prices WHERE office=? AND currency=? AND "
    args = [office, currency]
    if register_id:
        sql += "register_id=?"
        args.append(int(register_id))
    else:
        sql += "register_id IS NULL"
    found = db.rows(sql + " ORDER BY test_id, eff_from DESC", args)
    today = datetime.date.today().isoformat()
    for r in found:
        r["current"] = r["eff_from"] <= today and (not r["eff_to"] or r["eff_to"] >= today)
        r["ended"] = bool(r["eff_to"] and r["eff_to"] < today)
    return {"prices": found, "currency": currency}


def priced_customers(user):
    user.require(MANAGER, *ACCOUNTS)
    return db.rows("SELECT register_id, MAX(customer_name) AS customer_name, COUNT(*) AS prices FROM analysis_prices"
                   " WHERE register_id IS NOT NULL GROUP BY register_id ORDER BY MAX(customer_name)")


def save_prices(user, body):
    """Accounting or Admin saves new prices for several tests at once, effective from one date. A new price ends the
    open price of the same test the day before, so older jobs keep the price they were done at."""
    user.require(ACCOUNTING, ADMIN)
    office = body.get("office")
    if not db.row("SELECT code FROM offices WHERE code=?", (office or "",)):
        raise BLError("Pick an office.")
    user.require_office(office)
    register_id, customer_name = body.get("register_id"), None
    if register_id:
        register_id = int(register_id)
        customer_name = connector.name(register_id)
        if not customer_name:
            raise BLError("That customer is not in the customer list.")
    else:
        register_id = None
    currency = body.get("currency") if body.get("currency") in CURRENCIES else config.INVOICE_CURRENCY
    eff_from = _date(body.get("eff_from"), "Effective from")
    tests = {t["id"]: t for t in db.rows("SELECT id, name FROM analysis_tests")}
    given = body.get("prices") or {}
    if not isinstance(given, dict):
        raise BLError("Nothing to save.")
    wanted = []
    for tid, value in given.items():
        if str(value).strip() == "":
            continue
        try:
            tid = int(tid)
        except ValueError:
            raise BLError("Unknown test.")
        if tid not in tests:
            raise BLError("Unknown test. Refresh the page.")
        wanted.append((tid, _rate(value)))
    if not wanted:
        raise BLError("Type at least one new price.")
    who = "register_id=?" if register_id else "register_id IS NULL"
    now = int(time.time())
    with db.transaction():
        for tid, cents in wanted:
            for old in db.rows(f"SELECT * FROM analysis_prices WHERE test_id=? AND office=? AND currency=? AND {who}",
                               (tid, office, currency) + ((register_id,) if register_id else ())):
                if old["eff_to"] and old["eff_to"] < eff_from:
                    continue
                if old["eff_from"] < eff_from:
                    end = (datetime.date.fromisoformat(eff_from) - datetime.timedelta(days=1)).isoformat()
                    db.run("UPDATE analysis_prices SET eff_to=?, ended_by=?, ended_at=? WHERE id=?", (end, user.name, now, old["id"]))
                elif old["eff_from"] == eff_from:
                    db.run("DELETE FROM analysis_prices WHERE id=?", (old["id"],))   # typed again for the same day: replace
                else:
                    raise BLError(f"{tests[tid]['name']} already has a price from {old['eff_from']}, after {eff_from}. "
                                  "End or remove that price first.")
            db.insert("INSERT INTO analysis_prices (test_id, register_id, customer_name, office, currency, rate_cents,"
                      " eff_from, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                      (tid, register_id, customer_name, office, currency, cents, eff_from, user.name, now))
    return {"ok": True, "saved": len(wanted)}


def end_price(user, price_id, eff_to):
    user.require(ACCOUNTING, ADMIN)
    p = db.row("SELECT * FROM analysis_prices WHERE id=?", (int(price_id),))
    if not p:
        raise BLError("Price not found.", status=404)
    user.require_office(p["office"])
    eff_to = _date(eff_to, "Last day")
    if eff_to < p["eff_from"]:
        raise BLError("The last day can't be before the price starts.")
    db.run("UPDATE analysis_prices SET eff_to=?, ended_by=?, ended_at=? WHERE id=?", (eff_to, user.name, int(time.time()), p["id"]))
    return {"ok": True}


def delete_price(user, price_id):
    """Admin removes a price typed by mistake. Invoices keep the prices they were built with."""
    user.require(ADMIN)
    db.run("DELETE FROM analysis_prices WHERE id=?", (int(price_id),))
    return {"ok": True}


def price_map(register_id, office, currency, when):
    """{test_id: rate_cents} in effect on the date: the customer's own price for the office, else the office default."""
    key = (register_id, office, currency, when)
    cache = getattr(_pf, "prices", None)
    if cache is not None and key in cache:
        return cache[key]
    found = db.rows("SELECT test_id, register_id, rate_cents, eff_from FROM analysis_prices WHERE office=? AND currency=?"
                    " AND eff_from<=? AND (eff_to IS NULL OR eff_to>=?) AND (register_id IS NULL OR register_id=?)"
                    " ORDER BY eff_from", (office, currency, when, when, register_id or -1))
    out = {}
    for r in found:
        if r["register_id"] is None:
            out.setdefault(r["test_id"], r["rate_cents"])
    for r in found:
        if r["register_id"] is not None:
            out[r["test_id"]] = r["rate_cents"]
    if cache is not None:
        cache[key] = out
    return out


# ---------------------------------------------------------------- packages

def packages(user, register_id=None):
    """Packages for a customer plus the ones for every customer."""
    user.require(MANAGER, *ACCOUNTS)
    found = db.rows("SELECT * FROM analysis_packages WHERE active=1 AND (register_id IS NULL OR register_id=?) ORDER BY name",
                    (int(register_id) if register_id else -1,))
    return _with_items(found)


def all_packages(user):
    user.require(MANAGER, *ACCOUNTS)
    return _with_items(db.rows("SELECT * FROM analysis_packages WHERE active=1 ORDER BY customer_name, name"))


def _with_items(found):
    if not found:
        return []
    ids = [p["id"] for p in found]
    marks = ",".join("?" * len(ids))
    items = {}
    for r in db.rows(f"SELECT * FROM analysis_package_items WHERE package_id IN ({marks}) ORDER BY package_id, position", ids):
        items.setdefault(r["package_id"], []).append({"test_id": r["test_id"], "method_id": r["method_id"], "qty": r["qty"]})
    return [dict(p, items=items.get(p["id"], [])) for p in found]


def save_package(user, body):
    user.require(ACCOUNTING, ADMIN)
    name = _clean(body.get("name"), 80)
    if not name:
        raise BLError("Name the package.")
    register_id, customer_name = body.get("register_id") or None, None
    if register_id:
        register_id = int(register_id)
        customer_name = connector.name(register_id)
        if not customer_name:
            raise BLError("That customer is not in the customer list.")
    tests = {t["id"] for t in db.rows("SELECT id FROM analysis_tests")}
    methods = {m["id"]: m["test_id"] for m in db.rows("SELECT id, test_id FROM analysis_methods")}
    items = []
    for it in body.get("items") or []:
        tid = int(it.get("test_id") or 0)
        if tid not in tests:
            raise BLError("A test in the package is not on the master list.")
        mid = int(it["method_id"]) if it.get("method_id") else None
        if mid and methods.get(mid) != tid:
            mid = None
        items.append((tid, mid, _qty(it.get("qty"))))
    if not items:
        raise BLError("Tick at least one test for the package.")
    now = int(time.time())
    pid = body.get("id")
    with db.transaction():
        if pid:
            if not db.row("SELECT id FROM analysis_packages WHERE id=? AND active=1", (int(pid),)):
                raise BLError("Package not found.", status=404)
            db.run("UPDATE analysis_packages SET name=?, register_id=?, customer_name=?, updated_by=?, updated_at=? WHERE id=?",
                   (name, register_id, customer_name, user.name, now, int(pid)))
        else:
            pid = db.insert("INSERT INTO analysis_packages (name, register_id, customer_name, active, updated_by, updated_at)"
                            " VALUES (?,?,?,1,?,?)", (name, register_id, customer_name, user.name, now))
        db.run("DELETE FROM analysis_package_items WHERE package_id=?", (int(pid),))
        db.insert_many("analysis_package_items", ("package_id", "position", "test_id", "method_id", "qty"),
                       [(int(pid), n, t, m, q) for n, (t, m, q) in enumerate(items)])
    return {"ok": True, "id": int(pid)}


def delete_package(user, package_id):
    user.require(ACCOUNTING, ADMIN)
    db.run("UPDATE analysis_packages SET active=0, updated_by=?, updated_at=? WHERE id=?",
           (user.name, int(time.time()), int(package_id)))
    return {"ok": True}


def _qty(value):
    try:
        q = float(str(value if value not in (None, "") else 1).replace(",", ""))
    except ValueError:
        raise BLError("Quantity must be a number.")
    if q <= 0 or q > 1000:
        raise BLError("Quantity must be more than 0.")
    return q


# ---------------------------------------------------------------- a job's worksheet

def job_rows(number):
    cache = getattr(_pf, "rows", None)
    if cache is not None and number in cache:
        return cache[number]
    found = db.rows("SELECT * FROM job_analysis_rows WHERE job_number=? ORDER BY position", (number,))
    if cache is not None:
        cache[number] = found
    return found


class prefetched:
    """Read the worksheets of many jobs in one query, and each price list once (Ready to bill, building invoices)."""

    def __init__(self, numbers):
        self.numbers = sorted(set(numbers))

    def __enter__(self):
        self.outer = getattr(_pf, "rows", None) is not None
        if self.outer:
            return self
        rows = {n: [] for n in self.numbers}
        for i in range(0, len(self.numbers), 400):
            part = self.numbers[i:i + 400]
            marks = ",".join("?" * len(part))
            for r in db.rows(f"SELECT * FROM job_analysis_rows WHERE job_number IN ({marks}) ORDER BY job_number, position", part):
                rows.setdefault(r["job_number"], []).append(r)
        _pf.rows, _pf.prices, _pf.tests = rows, {}, None
        return self

    def __exit__(self, *exc):
        if not self.outer:
            _pf.rows, _pf.prices, _pf.tests = None, None, None


def _tests():
    cached = getattr(_pf, "tests", None)
    if cached is not None:
        return cached
    tests = {t["id"]: t for t in db.rows("SELECT id, name, charge, unit FROM analysis_tests")}
    methods = {m["id"]: m for m in db.rows("SELECT * FROM analysis_methods")}
    out = (tests, methods)
    if getattr(_pf, "rows", None) is not None:
        _pf.tests = out
    return out


def priced(job, customer, currency):
    """The worksheet priced for one customer of the job: [{name, method, revision, qty, rate_cents, list_cents,
    custom, charge, full_cents, amount_cents}] plus the tests with no price ("missing")."""
    rows = job_rows(job["job_number"])
    if not rows:
        return [], []
    tests, methods = _tests()
    when = job.get("job_date") or datetime.date.today().isoformat()
    plist = price_map(customer["register_id"], job["office"], currency, when)
    pct = float(customer.get("share_pct") or 0)
    out, missing = [], []
    for r in rows:
        t = tests.get(r["test_id"]) if r["test_id"] else None
        name = t["name"] if t else (r["custom_name"] or "Custom test")
        m = methods.get(r["method_id"]) if r["method_id"] else None
        method = method_label(m, r["revision"] or "") if m else (r["method_text"] or "")
        charge = bool(t["charge"]) if t else True
        listed = plist.get(r["test_id"]) if t else None
        rate = r["rate_cents"] if r["rate_cents"] is not None else (listed if charge else 0)
        if rate is None:
            missing.append(name)
        full = None if rate is None else int(round(float(r["qty"]) * rate))
        amount = None if full is None else (int((full * pct + 50) // 100) if full >= 0 else -int((-full * pct + 50) // 100))
        out.append({"row_id": r["id"], "test_id": r["test_id"], "name": name, "method": method, "revision": r["revision"],
                    "qty": r["qty"], "rate_cents": rate, "list_cents": listed if t else None, "custom": not t,
                    "charge": charge, "changed": t is not None and r["rate_cents"] is not None and r["rate_cents"] != listed,
                    "full_cents": full, "amount_cents": amount})
    return out, missing


def invoice_lines(job, customer, currency, per_test):
    """The invoice lines the worksheet adds for one customer: one 'Analysis' line, or one line per charged test.
    [] when the job has no worksheet. Raises when a test has no price for this customer."""
    tests, missing = priced(job, customer, currency)
    if not tests:
        return []
    if missing:
        raise BLError(f"{job['job_number']} analysis: no {currency} price for {', '.join(missing)} for "
                      f"{customer['customer_name']} in office {job['office']}. Type the price on the job's Analysis "
                      "worksheet, or add it to the analysis price list.", code="needs_price")
    item = item_for(job["company"], job["office"])
    if not item:
        raise BLError(f"Billing can't tell which QuickBooks product analysis goes on for office {job['office']} in "
                      f"{job['company']}. An Admin picks it on Price templates > Test list.", code="setup")
    pct = float(customer.get("share_pct") or 0)
    detail = [{k: t[k] for k in ("name", "method", "qty", "rate_cents", "list_cents", "custom", "charge", "changed",
                                 "amount_cents")} for t in tests]
    base = {"job_number": job["job_number"], "row_id": customer["row_id"], "kind": "analysis", "cost_id": None,
            "qb_item_id": item["id"], "qb_item_name": item["name"], "share_pct": pct}
    if per_test:
        out = []
        for t, d in zip(tests, detail):
            if not t["charge"] and not t["full_cents"]:
                continue   # calculated / included tests (no charge) are not printed one by one
            qty = f" x {t['qty']:g}" if t["qty"] != 1 else ""
            text = f"{job['job_number']} {t['name']}{' (' + t['method'] + ')' if t['method'] else ''}{qty}"
            out.append(dict(base, description=text[:4000], full_cents=t["full_cents"], amount_cents=t["amount_cents"],
                            detail=json.dumps([d])))
        return out
    about = " ".join(str(job.get("description") or "").split())
    text = f"{job['job_number']} Analysis" + (f" - {about}" if about and about.lower() != "analysis" else "")
    return [dict(base, description=text[:4000], full_cents=sum(t["full_cents"] for t in tests),
                 amount_cents=sum(t["amount_cents"] for t in tests), detail=json.dumps(detail))]


def summary(job, customer, currency):
    """For Ready to bill: how many tests the worksheet has and this customer's amount (None while a price is missing)."""
    tests, missing = priced(job, customer, currency)
    if not tests:
        return None
    return {"tests": len(tests), "missing": missing,
            "amount_cents": None if missing else sum(t["amount_cents"] for t in tests)}


def save_rows(number, rows, actor):
    """Replace the job's worksheet rows. rows: [{test_id | custom_name, method_id | method_text, revision, qty, rate}]."""
    tests, methods = _tests()
    clean = []
    for n, r in enumerate(rows or [], 1):
        tid = int(r.get("test_id") or 0) or None
        custom = _clean(r.get("custom_name"), 120)
        if tid and tid not in tests:
            raise BLError(f"Row {n}: that test is not on the master list. Refresh the page.")
        if not tid and not custom:
            raise BLError(f"Row {n}: pick a test, or type the name of a custom test.")
        mid = int(r.get("method_id") or 0) or None
        if mid and (mid not in methods or methods[mid]["test_id"] != tid):
            raise BLError(f"Row {n}: pick a method of that test.")
        rate = r.get("rate")
        rate = None if rate in (None, "") else _rate(rate)
        if not tid and rate is None:
            raise BLError(f"Row {n}: type the price of the custom test {custom}.")
        clean.append((number, n, tid, None if tid else custom, mid, None if mid else (_clean(r.get("method_text"), 80) or None),
                      _clean(r.get("revision"), 30) or None, _qty(r.get("qty")), rate, actor, int(time.time())))
    if len(clean) > 200:
        raise BLError("At most 200 tests on one worksheet.")
    db.run("DELETE FROM job_analysis_rows WHERE job_number=?", (number,))
    db.insert_many("job_analysis_rows", ("job_number", "position", "test_id", "custom_name", "method_id", "method_text",
                                         "revision", "qty", "rate_cents", "updated_by", "updated_at"), clean)


# ---------------------------------------------------------------- price lists Ed sent as files

PRICE_SEED = pathlib.Path(__file__).with_name("analysis_price_seed.json")


def load_price_seeds():
    """Load the customer price lists Ed sent (analysis_price_seed.json) once each: for every customer whose name
    matches, in each office. Needs the customer list from the connector, so it retries until that answers.
    Returns True when nothing is left to load."""
    if not PRICE_SEED.exists():
        return True
    import logging
    log = logging.getLogger(__name__)
    done = True
    for seed in json.loads(PRICE_SEED.read_text(encoding="utf-8")):
        flag = f"analysis_price_seed:{seed['key']}"
        if db.setting(flag):
            continue
        try:
            found = connector.customers(seed["customer_match"])
        except Exception as err:   # connector not answering yet
            log.warning("Analysis price list %s not loaded yet: %s", seed["key"], err)
            done = False
            continue
        tests = {t["name"]: t["id"] for t in db.rows("SELECT id, name FROM analysis_tests")}
        now = int(time.time())
        rows = []
        for c in found:
            for office in seed["offices"]:
                for name, dollars in seed["prices"].items():
                    if name in tests:
                        rows.append((tests[name], c["id"], c["name"], office, seed["currency"], int(round(dollars * 100)),
                                     seed["eff_from"], "price list " + seed["key"], now))
        with db.transaction():
            if db.setting(flag):
                continue
            db.insert_many("analysis_prices", ("test_id", "register_id", "customer_name", "office", "currency", "rate_cents",
                                               "eff_from", "created_by", "created_at"), rows)
            db.set_setting(flag, json.dumps({"customers": [c["name"] for c in found], "prices": len(rows), "at": now}))
        log.warning("Analysis price list %s loaded: %d prices for %s", seed["key"], len(rows), ", ".join(c["name"] for c in found))
    return done


def start_price_seeds():
    def run():
        for _ in range(60):
            try:
                if load_price_seeds():
                    return
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Loading analysis price lists failed")
            time.sleep(60)
    threading.Thread(target=run, daemon=True, name="analysis-price-seeds").start()


def reorder_tests(user, ids):
    """Admin drags the tests into the order they should show (Ed, 2026-12-05). Worksheets list the tests in this
    order and save their rows in it, so an invoice shown one line per test follows it too."""
    user.require(ADMIN)
    try:
        ids = [int(i) for i in ids or []]
    except (TypeError, ValueError):
        raise BLError("Unknown test. Refresh the page.")
    have = [t["id"] for t in db.rows("SELECT id FROM analysis_tests ORDER BY position, id")]
    if sorted(ids) != sorted(have):
        raise BLError("The test list changed. Refresh the page and drag again.", code="stale")
    with db.transaction():
        for n, tid in enumerate(ids, 1):
            db.run("UPDATE analysis_tests SET position=? WHERE id=?", (n * 10, tid))
    return {"ok": True, "tests": _master_rows()}
