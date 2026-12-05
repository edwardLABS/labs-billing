"""The billing queue, job prices, invoice drafts, approval, sending to QuickBooks and voiding.

Money is kept in whole cents everywhere. A job's price (qty x rate) and each of its additional
costs are split between its customers by share %. Each line is rounded to the cent and any
leftover cent goes to the first customer, so the customers' invoices always add up exactly to
the job total. A cost the job log says one customer pays goes 100% to that customer.

Invoice statuses:
  draft -> submitted -> approved -> sending -> confirmed
                                           |-> mismatch    (QuickBooks total or lines differ)
                                           |-> send_failed (no answer; retry finds it, never a duplicate)
  confirmed / mismatch -> voided           draft / submitted -> cancelled
"""
import contextlib
import datetime
import json
import re
import threading
import time

from . import analysis, config, connector, db, joblog, prices, qbo
from .auth import ACCOUNTING, ACCOUNTING_MANAGER, ACCOUNTS, ADMIN, MANAGER, BLError

OPEN = ("draft", "submitted", "approved", "sending", "send_failed", "confirmed", "mismatch")
EDITABLE = ("draft", "submitted")
LABELS = {"draft": "Draft", "submitted": "Waiting for approval", "approved": "Approved", "sending": "Sending",
          "send_failed": "Send failed", "confirmed": "Confirmed", "mismatch": "Total mismatch",
          "voided": "Voided", "cancelled": "Cancelled"}


def money(cents, currency=None):
    """$1,234.50 for the usual currency, SGD 1,234.50 for any other."""
    if currency and currency != config.INVOICE_CURRENCY:
        return f"{currency} {cents / 100:,.2f}"
    return f"${cents / 100:,.2f}"


def job_currency(job):
    """A job is priced in its (first) customer's currency."""
    first = job["customers"][0]["register_id"] if job["customers"] else None
    return connector.currency(first, job["company"]) if first else config.INVOICE_CURRENCY


def _pct(p):
    return f"{p:g}%"


# ---------------------------------------------------------------- settings used when building invoices

def location(company, office):
    return db.row("SELECT * FROM locations WHERE company=? AND office=?", (company, office))


def tax_code(company):
    """The tax code put on every line, or None when the company sends no tax code (tax-exempt)."""
    value = db.setting("tax_code:" + company)
    if value is None:
        value = "none" if company in config.NO_TAX_COMPANIES else "NON"
    return None if value == "none" else value


def office_taxable(company, office):
    """True when this office's invoices are taxable (Houston in labs: Texas sales tax)."""
    if tax_code(company) is None:
        return False
    value = db.setting(f"taxable:{company}:{office}")
    if value is None:
        return f"{company}:{office}" in config.TAXABLE_OFFICES
    return value == "1"


def taxable_code(company):
    """The tax code put on every line of a taxable invoice. QuickBooks works out the tax."""
    return db.setting("taxable_code:" + company) or "TAX"


def line_tax_code(company, office):
    return taxable_code(company) if office_taxable(company, office) else tax_code(company)


_pf = threading.local()


@contextlib.contextmanager
def _prefetched(numbers):
    """Read the saved prices and cost picks of many jobs in a few queries instead of a few per job."""
    if getattr(_pf, "on", None) is not None:
        yield
        return
    numbers = sorted(set(numbers))
    saved, lines, rsaved, rlines = {}, {}, {}, {}
    for i in range(0, len(numbers), 400):
        part = numbers[i:i + 400]
        marks = ",".join("?" * len(part))
        for r in db.rows(f"SELECT * FROM job_prices WHERE job_number IN ({marks})", part):
            saved[r["job_number"]] = r
        for r in db.rows(f"SELECT * FROM job_price_lines WHERE job_number IN ({marks}) ORDER BY job_number, position", part):
            lines.setdefault(r["job_number"], []).append(r)
        for r in db.rows(f"SELECT * FROM row_prices WHERE job_number IN ({marks})", part):
            rsaved[r["row_id"]] = r
        for r in db.rows(f"SELECT * FROM row_price_lines WHERE job_number IN ({marks}) ORDER BY row_id, position", part):
            rlines.setdefault(r["row_id"], []).append(r)
    picks = {r["key"]: r["value"] for r in db.rows("SELECT key, value FROM settings WHERE key LIKE ? OR key LIKE ?",
                                                   ("cost_pick:%", "cost_edit:%"))}
    _pf.on = {"saved": saved, "lines": lines, "rsaved": rsaved, "rlines": rlines, "picks": picks}
    try:
        with analysis.prefetched(numbers):
            yield
    finally:
        _pf.on = None


def cost_item(company, job_number, cost_id):
    """The QuickBooks product/service Accounting picked for one job log cost (Ed, 2026-11-29: Accounting finds
    the right product/service for each cost the manager adds; there is no fixed item per cost type)."""
    key = f"cost_pick:{company}:{job_number}:{cost_id}"
    pf = getattr(_pf, "on", None)
    raw = pf["picks"].get(key) if pf is not None else db.setting(key)
    return json.loads(raw) if raw else None


def cost_edit(company, job_number, cost_id, row_id):
    """A job log cost's description or amount as Accounting changed it on a draft, for one customer."""
    key = f"cost_edit:{company}:{job_number}:{cost_id}:{row_id}"
    pf = getattr(_pf, "on", None)
    raw = pf["picks"].get(key) if pf is not None else db.setting(key)
    return json.loads(raw) if raw else None


def country_location(company):
    """True when this company's Locations are countries picked per invoice (labs-sg)."""
    return company in config.COUNTRY_LOCATION_COMPANIES


def setup_problems(company, office):
    found = []
    label = config.COMPANIES.get(company, company)
    if not qbo.connected(company):
        found.append(f"Billing is not connected to QuickBooks company {label}.")
    if not country_location(company) and not location(company, office):
        found.append(f"No QuickBooks Location is set for office {office} in {label}.")
    return found


# ---------------------------------------------------------------- job prices

def _price_line(item_id, item_name, description, qty, rate_cents, unit=None, price_line_id=None, share_cents=None,
                share_pct=None):
    """share_cents: the customer's amount typed on a draft (otherwise rate x qty x share %).
    share_pct: this line's share typed in billing (Ed, 2026-12-02); None = the customer's share in the job log."""
    amount = None if qty is None else int(round(qty * rate_cents))
    return {"qb_item_id": item_id, "qb_item_name": item_name, "description": description or item_name, "qty": qty,
            "rate_cents": rate_cents, "unit": unit, "price_line_id": price_line_id, "amount_cents": amount,
            "share_cents": share_cents, "share_pct": share_pct}


def _customer(job, row_id):
    if row_id is None:
        return job["customers"][0] if job["customers"] else None
    return next((c for c in job["customers"] if c["row_id"] == int(row_id)), None)


def row_currency(job, row_id):
    c = _customer(job, row_id)
    return connector.currency(c["register_id"], job["company"]) if c else config.INVOICE_CURRENCY


def job_price(job, row_id=None):
    """One customer's price for the job (Ed, 2026-12-02: each customer has its own price, before the split):
    {lines: [{qb_item_id, qb_item_name, description, qty, rate_cents, unit, amount_cents}], total_cents, source,
    reason, needs, own} or None if it has no price yet. The customer's saved price wins; then a price saved for the
    whole job before per-customer prices; otherwise the customer's price template lines for the job's scope fill in
    (a per-unit line needs someone to enter the qty). row_id None = the job's first customer."""
    cust = _customer(job, row_id)
    rid = cust["row_id"] if cust else None
    pf = getattr(_pf, "on", None)
    own = (pf["rsaved"].get(rid) if pf is not None else
           db.row("SELECT * FROM row_prices WHERE row_id=?", (rid,))) if rid is not None else None
    if own:
        found = (pf["rlines"].get(rid, []) if pf is not None else
                 db.rows("SELECT * FROM row_price_lines WHERE row_id=? ORDER BY position", (rid,)))
        lines = [_price_line(l["qb_item_id"], l["qb_item_name"], l["description"], l["qty"], l["rate_cents"], l["unit"],
                             l["price_line_id"], l["amount_cents"], l.get("share_pct")) for l in found]
        return {"lines": lines, "total_cents": sum(l["amount_cents"] for l in lines), "source": own["source"],
                "reason": own["reason"], "set_by": own["set_by"], "needs": None, "own": True,
                "currency": own.get("currency") or row_currency(job, rid)}
    if pf is not None:
        saved = pf["saved"].get(job["job_number"])
    else:
        saved = db.row("SELECT * FROM job_prices WHERE job_number=?", (job["job_number"],))
    if saved:
        found = (pf["lines"].get(job["job_number"], []) if pf is not None else
                 db.rows("SELECT * FROM job_price_lines WHERE job_number=? ORDER BY position", (job["job_number"],)))
        lines = ([_price_line(l["qb_item_id"], l["qb_item_name"], l["description"], l["qty"], l["rate_cents"], l["unit"],
                              l["price_line_id"]) for l in found]
                 or [_price_line(saved["qb_item_id"], saved["qb_item_name"], job["scope"], saved["qty"], saved["rate_cents"])])
        return {"lines": lines, "total_cents": sum(l["amount_cents"] for l in lines), "source": saved["source"],
                "reason": saved["reason"], "set_by": saved["set_by"], "needs": None, "own": False,
                "currency": saved.get("currency") or job_currency(job)}
    first = cust["register_id"] if cust else None
    cur = row_currency(job, rid)
    template = prices.lookup_all(first, job["office"], job["company"], job["scope_id"], job.get("job_date"), cur)
    if not template:
        if analysis.job_rows(job["job_number"]):   # priced by its analysis worksheet alone
            return {"lines": [], "total_cents": 0, "source": "analysis", "reason": None, "set_by": None, "needs": None,
                    "currency": cur, "own": True}
        return None
    lines = [_price_line(t["qb_item_id"], t["qb_item_name"], t["qb_item_name"], 1 if t["unit"] == "per job" else None,
                         t["rate_cents"], t["unit"], t["id"]) for t in template]
    needs = "qty" if any(l["qty"] is None for l in lines) else None
    return {"lines": lines, "total_cents": None if needs else sum(l["amount_cents"] for l in lines),
            "source": "template", "reason": None, "set_by": None, "needs": needs, "currency": cur, "own": True}


LOCKED = ("approved", "sending", "send_failed", "confirmed", "mismatch")


def set_price(user, number, p):
    """Price one customer's part of a job (row_id; Ed, 2026-12-02: each customer has its own price): one or more
    billing lines, each a QuickBooks product/service with a qty and a rate before the split. A reason is optional."""
    user.require(ACCOUNTING, ADMIN)   # only Accounting prices jobs (Ed, 2026-11-27)
    job = joblog.job(number) or joblog.job(number, force=True)   # the price doesn't depend on fresh job log data
    if not job:
        raise BLError("That job is not Ready to bill.", status=404)
    user.require_office(job["office"])
    if p.get("row_id") in (None, "") and len(job["customers"]) != 1:
        raise BLError("Pick which customer of the job to price.")
    cust = _customer(job, p.get("row_id") if p.get("row_id") not in (None, "") else None)
    if not cust:
        raise BLError("That customer is no longer on the job. Refresh the page.", code="stale")
    if _rows_in_open_invoice([cust["row_id"]], statuses=LOCKED):
        raise BLError("This job is already on an approved or sent invoice for this customer. Void it first to change the price.")
    raw = p.get("lines")
    if raw is None:   # one line, the older form {qty, rate, qb_item_id}
        raw = [{"qb_item_id": p.get("qb_item_id"), "qty": p.get("qty", 1), "rate": p.get("rate"), "description": p.get("description")}]
    if not isinstance(raw, list) or not raw:
        raise BLError("Add at least one billing line.")
    if len(raw) > 30:
        raise BLError("At most 30 billing lines per job.")
    cur = row_currency(job, cust["row_id"])
    template = {t["qb_item_id"]: t for t in prices.lookup_all(cust["register_id"], job["office"], job["company"],
                                                              job["scope_id"], job.get("job_date"), cur)}
    items = {i["id"]: i for i in qbo.items(job["company"])}
    lines, manual = [], not template
    for n, l in enumerate(raw, 1):
        item = items.get(str(l.get("qb_item_id") or ""))
        if not item:
            raise BLError(f"Line {n}: pick a QuickBooks product/service from the list (an Admin sets which ones billing offers).")
        try:
            qty = float(str(l.get("qty", 1)).replace(",", ""))
        except ValueError:
            raise BLError(f"Line {n}: quantity must be a number.")
        if qty <= 0 or qty > 100000:
            raise BLError(f"Line {n}: quantity must be more than 0.")
        rate = prices.rate_cents(l.get("rate"))
        what = str(l.get("description") or "").strip()[:200] or item["name"]
        share = str(l.get("share") if l.get("share") is not None else "").replace("%", "").strip()
        if share:
            try:
                share = round(float(share), 4)
            except ValueError:
                raise BLError(f"Line {n}: share must be a number from 0 to 100.")
            if share < 0 or share > 100:
                raise BLError(f"Line {n}: share must be a number from 0 to 100.")
        share = None if share == "" or share == float(cust["share_pct"] or 0) else share
        t = template.get(item["id"])
        if not t or t["rate_cents"] != rate or (t["unit"] == "per job" and qty != 1):
            manual = True
        lines.append(_price_line(item["id"], item["name"], what, qty, rate, t["unit"] if t else None, t["id"] if t else None,
                                 share_pct=share))
    if {l["qb_item_id"] for l in lines} != set(template):
        manual = True
    reason = (p.get("reason") or "").strip()[:300]   # optional (Ed, 2026-12-02)
    total = sum(l["amount_cents"] for l in lines)
    with db.transaction():
        if "customer_ref" in p:   # Customer ref # / PO typed in billing (Ed, 2026-12-02); the job log's is the default
            ref = str(p.get("customer_ref") or "").strip()[:200]
            if ref == (cust.get("customer_ref") or ""):
                db.run("DELETE FROM settings WHERE key=?", (f"row_ref:{cust['row_id']}",))
            else:
                db.set_setting(f"row_ref:{cust['row_id']}", ref)
        _save_row_price(cust["row_id"], number, lines, "manual" if manual else "template", reason, user.name, cur)
        for inv in _invoices_with_row(cust["row_id"], EDITABLE):
            db.log(inv["id"], "Job price changed", user.name, {"job": number, "customer": cust["customer_name"],
                                                               "price": money(total, cur), "lines": len(lines),
                                                               "reason": reason or None, "edit": True})
    for inv in _invoices_with_row(cust["row_id"], EDITABLE):
        _rebuild(inv["id"], user.name, f"Price of {number} changed", force=False)   # Submit and Approve re-check the job log
    return {"ok": True}


def _save_row_price(row_id, number, lines, source, reason, actor, cur):
    db.run("DELETE FROM row_prices WHERE row_id=?", (row_id,))
    db.run("DELETE FROM row_price_lines WHERE row_id=?", (row_id,))
    db.run("INSERT INTO row_prices (row_id, job_number, source, reason, set_by, set_at, currency) VALUES (?,?,?,?,?,?,?)",
           (row_id, number, source, reason or None, actor, int(time.time()), cur))
    db.insert_many("row_price_lines", ("row_id", "job_number", "position", "qb_item_id", "qb_item_name", "description",
                                       "qty", "rate_cents", "unit", "price_line_id", "amount_cents", "share_pct"),
                   [(row_id, number, pos, l["qb_item_id"], l["qb_item_name"], l["description"], l["qty"], l["rate_cents"],
                     l["unit"], l["price_line_id"], l.get("share_cents"), l.get("share_pct")) for pos, l in enumerate(lines)])


# ---------------------------------------------------------------- splitting

def split(amount_cents, shares):
    """shares: [(row_id, pct)] in job order. Returns {row_id: cents}, adding up exactly to amount_cents."""
    out = {rid: int((amount_cents * pct + 50) // 100) if amount_cents >= 0 else -int((-amount_cents * pct + 50) // 100)
           for rid, pct in shares}
    if shares:
        out[shares[0][0]] += amount_cents - sum(out.values())
    return out


def share_of(full, pct):
    """A customer's share of their own price, rounded to the cent."""
    return int((full * pct + 50) // 100) if full >= 0 else -int((-full * pct + 50) // 100)


def service_price_lines(job, price):
    """The job's billing lines that go on the invoice. When the job has an analysis worksheet, a price line on the
    office's analysis product is left out: the worksheet bills the analysis (Ed, 2026-12-05), never twice."""
    lines = list(price["lines"])
    if lines and analysis.job_rows(job["job_number"]):
        item = analysis.item_for(job["company"], job["office"])
        if item:
            lines = [l for l in lines if str(l["qb_item_id"]) != str(item["id"])]
    return lines


def lines_for_row(job, price, row_id, per_test=False):
    """The invoice lines for one customer's share of a job: each billing line of the job, its analysis worksheet,
    then its costs. per_test: the worksheet as one line per test instead of one Analysis line."""
    shares = [(c["row_id"], float(c["share_pct"] or 0)) for c in job["customers"]]
    pct = dict(shares)[row_id]
    lines = []
    cur = price.get("currency")
    for pl in service_price_lines(job, price):
        full = pl["amount_cents"]
        lpct = pct if pl.get("share_pct") is None else float(pl["share_pct"])   # a share typed for this line wins
        if pl.get("share_cents") is not None:
            amount = pl["share_cents"]           # typed on the draft
        elif price.get("own", True):
            amount = share_of(full, lpct)        # this customer's own price, before the split
        else:
            amount = split(full, shares)[row_id]   # one price for the whole job (priced before 2026-12-02)
        # The invoice line: job number, the description entered on the price, then the job log's job description
        # (Ed, 2026-12-03: "80972 Analysis - Testing Submitted Sample, 4 samples").
        lines.append({"job_number": job["job_number"], "row_id": row_id, "kind": "service", "cost_id": None,
                      "description": service_description(job, pl["description"]),
                      "qb_item_id": pl["qb_item_id"], "qb_item_name": pl["qb_item_name"],
                      "full_cents": full, "share_pct": lpct if price.get("own", True) else pct, "amount_cents": amount})
    lines.extend(analysis.invoice_lines(job, _customer(job, row_id), cur or row_currency(job, row_id), per_test))
    for cost in job.get("costs") or []:
        if not cost.get("amount_cents"):
            continue
        item = cost_item(job["company"], job["job_number"], cost["id"])
        if cost["payer"] == "split":
            amount, cpct = split(cost["amount_cents"], shares)[row_id], pct
        elif int(cost["payer"]) == row_id:
            amount, cpct = cost["amount_cents"], 100.0
        else:
            continue
        what = cost["cost_type"] + (f" ({cost['description']})" if cost.get("description") else "")
        typed = cost_edit(job["company"], job["job_number"], cost["id"], row_id)
        if typed:
            what = typed.get("description") or what
            amount = typed["amount_cents"] if typed.get("amount_cents") is not None else amount
        lines.append({"job_number": job["job_number"], "row_id": row_id, "kind": "cost", "cost_id": cost["id"],
                      "description": f"{job['job_number']} {what}",
                      "qb_item_id": (item or {}).get("id"), "qb_item_name": (item or {}).get("name"),
                      "full_cents": cost["amount_cents"], "share_pct": cpct, "amount_cents": amount})
    return lines


# ---------------------------------------------------------------- the queue

def _rows_in_open_invoice(row_ids, statuses=OPEN):
    if not row_ids:
        return []
    return db.rows("SELECT l.row_id, i.id, i.ref, i.status FROM invoice_lines l JOIN invoices i ON i.id=l.invoice_id"
                   " WHERE l.kind<>'extra' AND i.status IN (" + ",".join("?" * len(statuses)) + ") AND l.row_id IN ("
                   + ",".join("?" * len(row_ids)) + ")", list(statuses) + [int(r) for r in row_ids])


def _invoices_with_row(row_id, statuses):
    return db.rows("SELECT DISTINCT i.id FROM invoices i JOIN invoice_lines l ON l.invoice_id=i.id"
                   " WHERE l.kind<>'extra' AND l.row_id=? AND i.status IN (" + ",".join("?" * len(statuses)) + ")",
                   [int(row_id)] + list(statuses))


def _invoices_with_job(number, statuses):
    return db.rows("SELECT DISTINCT i.id FROM invoices i JOIN invoice_lines l ON l.invoice_id=i.id"
                   " WHERE l.kind<>'extra' AND l.job_number=? AND i.status IN (" + ",".join("?" * len(statuses)) + ")",
                   [number] + list(statuses))


def queue(user, office="", company="", force=False):
    """One row per customer share of every Ready to bill job the user can see."""
    user.require(MANAGER, *ACCOUNTS)
    seen = set(user.visible_offices())
    jobs = [j for j in joblog.ready_jobs(force) if j["office"] in seen
            and (not office or j["office"] == office) and (not company or j["company"] == company)]
    all_rows = [c["row_id"] for j in jobs for c in j["customers"]]
    taken = {r["row_id"]: r for r in _rows_in_open_invoice(all_rows)}
    with _prefetched([j["job_number"] for j in jobs]):
        return _queue_rows(jobs, taken)


def _queue_rows(jobs, taken):
    out = []
    refs = _row_refs()
    for job in jobs:
        for c in job["customers"]:
            if c.get("qb_invoice"):
                continue   # already invoiced (another customer on the job may still be waiting)
            c = _with_ref(c, refs)
            price = job_price(job, c["row_id"])
            amount, problem = None, None
            billed_in = connector.currency(c["register_id"], job["company"])
            if price and price.get("total_cents") is not None:
                try:
                    amount = sum(l["amount_cents"] for l in lines_for_row(job, price, c["row_id"]))
                except BLError as err:   # an analysis test with no price, or no analysis product
                    problem = err.message
            inv = taken.get(c["row_id"])
            out.append({
                "row_id": c["row_id"], "job_number": job["job_number"], "office": job["office"], "company": job["company"],
                "description": job["description"], "scope": job["scope"], "scope_id": job["scope_id"],
                "job_date": job.get("job_date"), "register_id": c["register_id"], "customer_name": c["customer_name"],
                "customer_ref": c.get("customer_ref"), "job_ref": c.get("job_ref", c.get("customer_ref")),
                "share_pct": c["share_pct"], "amount_cents": amount,
                "installation": _installation(job), "installation_id": job.get("installation_id"),
                "location": _job_location(job) or None,
                "price": price, "invoice": {"id": inv["id"], "ref": inv["ref"], "status": LABELS[inv["status"]], "state": inv["status"]} if inv else None,
                "customers": len(job["customers"]),
                "currency": billed_in, "problem": problem,
                "analysis": analysis.summary(job, c, billed_in),
                "reports": [{"name": r.get("name"), "type": r.get("type")} for r in job.get("reports") or []],
            })
    return out


def change_company(user, number, company):
    user.require(MANAGER, ACCOUNTING, ADMIN)
    if company not in config.COMPANIES:
        raise BLError("Pick a QuickBooks company.")
    job = joblog.job(number, force=True)
    if not job:
        raise BLError("That job is not Ready to bill.", status=404)
    user.require_office(job["office"])
    if _rows_in_open_invoice([c["row_id"] for c in job["customers"]]):
        raise BLError("This job is on an invoice. Cancel or void that invoice before changing the company.")
    joblog.set_company(number, company, user.name)
    db.run("DELETE FROM job_prices WHERE job_number=?", (number,))   # prices and items belong to a company
    db.run("DELETE FROM job_price_lines WHERE job_number=?", (number,))
    db.run("DELETE FROM row_prices WHERE job_number=?", (number,))
    db.run("DELETE FROM row_price_lines WHERE job_number=?", (number,))
    return {"ok": True}


# ---------------------------------------------------------------- building drafts

def _row_refs():
    """Customer ref # / PO typed in billing for a customer row (Ed, 2026-12-02), over the job log's: {row_id: text}."""
    return {int(r["key"].split(":", 1)[1]): r["value"] or ""
            for r in db.rows("SELECT key, value FROM settings WHERE key LIKE ?", ("row_ref:%",))}


def _with_ref(c, refs):
    return dict(c, customer_ref=refs[c["row_id"]] or None, job_ref=c.get("customer_ref")) if c["row_id"] in refs else c


def _collect(row_ids, force=True):
    """[(job, customer row)] for the given rows, checking they can share one invoice."""
    jobs = joblog.ready_jobs(force)
    refs = _row_refs()
    picked = []
    for rid in row_ids:
        found = next(((j, c) for j in jobs for c in j["customers"] if c["row_id"] == int(rid)), None)
        if not found:
            raise BLError("A ticked line is no longer Ready to bill in the job log. Refresh the page.", code="stale")
        if found[1].get("qb_invoice"):
            raise BLError(f"{found[0]['job_number']} for {found[1]['customer_name']} already has an invoice #.")
        picked.append((found[0], _with_ref(found[1], refs)))
    if not picked:
        raise BLError("Tick at least one line.")
    if len({c["register_id"] for _, c in picked}) > 1:
        raise BLError("One invoice is for one customer. Tick lines for the same customer only.")
    if len({j["company"] for j, _ in picked}) > 1:
        raise BLError("One invoice can't mix QuickBooks companies (labs and labs-sg).")
    if len({j["office"] for j, _ in picked}) > 1:
        raise BLError("One invoice covers one office. Tick lines from the same office only.")
    if len({_installation_key(j) for j, _ in picked}) > 1:   # Ed, 2026-11-30: each invoice has one installation
        raise BLError("One invoice covers one installation. Tick jobs for the same installation only.")
    if len({_job_location(j).lower() for j, _ in picked}) > 1:     # labs-sg: one country (Location) per invoice
        raise BLError("One invoice covers one country. Tick jobs with the same Location only.")
    return picked


def _lines(picked, per_test=False):
    with _prefetched([j["job_number"] for j, _ in picked]):
        return _lines_now(picked, per_test)


def _lines_now(picked, per_test=False):
    lines = []
    for job, c in sorted(picked, key=lambda p: (p[0].get("job_date") or "", p[0]["job_number"])):
        price = job_price(job, c["row_id"])
        if not price or price.get("total_cents") is None:
            what = "a quantity" if price and price.get("needs") == "qty" else "a price"
            raise BLError(f"{job['job_number']} needs {what} before it can be invoiced.", code="needs_price")
        billed_in = connector.currency(c["register_id"], job["company"])
        if price.get("currency", config.INVOICE_CURRENCY) != billed_in:
            raise BLError(f"{job['job_number']} is priced in {price.get('currency')} but {c['customer_name']} is billed in "
                          f"{billed_in}. Price it again for {c['customer_name']}.", code="currency")
        # Ed, 2026-12-02: each line carries its job's date (QuickBooks line Service Date), so a batched invoice
        # still shows when each job was done.
        lines.extend(dict(l, service_date=job.get("job_date")) for l in lines_for_row(job, price, c["row_id"], per_test))
    return lines


def _need_items(lines):
    """Accounting picks a product/service for every cost line before the invoice moves on."""
    missing = [l for l in lines if not l["qb_item_id"]]
    if missing:
        raise BLError(f"Pick a QuickBooks product/service for {len(missing)} cost line(s) first: "
                      + "; ".join(l["description"].split(",")[0] for l in missing) + ".", code="needs_item")


def service_description(job, text):
    """'<job number> <price text> - <job description>'; the job description is left out when empty or the same."""
    text = " ".join(str(text or "").split())
    about = " ".join(str(job.get("description") or "").split())
    if about and about.lower() != text.lower():
        text = f"{text} - {about}" if text else about
    return f"{job['job_number']} {text}"[:4000]


def job_list(numbers, limit=700):
    """Job numbers for the invoice message, kept short: runs of numbers in a row become W26A000-W26A091,
    and a very long list is cut with a count (QuickBooks allows 1000 characters; every line shows its job)."""
    parts, run = [], []

    def close():
        if len(run) > 2:
            parts.append(f"{run[0]}-{run[-1]}")
        else:
            parts.extend(run)

    for n in sorted(numbers):
        prev = run[-1] if run else None
        # Only the standard OYYNNNN numbers form runs; custom job numbers (job log, 2026-12-02) are listed as they are.
        if prev and JOB_NUMBER.fullmatch(n) and JOB_NUMBER.fullmatch(prev) and prev[:-3] == n[:-3] and prev[-3:].isdigit() and n[-3:].isdigit() and int(n[-3:]) == int(prev[-3:]) + 1:
            run.append(n)
        else:
            close()
            run = [n]
    close()
    text = ", ".join(parts)
    if len(text) > limit:
        text = text[:limit].rsplit(", ", 1)[0] + f" and more ({len(numbers)} jobs in all)"
    return text


def job_reports(user, number):
    """Reports uploaded on a job in the job log, with short-lived links that open the PDF from storage."""
    user.require(MANAGER, *ACCOUNTS)
    j = joblog.job(number)
    if j:
        user.require_office(j["office"])
    else:
        seen = db.row("SELECT i.office FROM invoices i JOIN invoice_lines l ON l.invoice_id=i.id WHERE l.job_number=?"
                      " ORDER BY i.id DESC LIMIT 1", (number,))
        if not seen:
            raise BLError("Billing doesn't know this job.", code="not_found", status=404)
        user.require_office(seen["office"])
    return {"job_number": number, "reports": joblog.reports(number)}


def supplement_notes(picked):
    """Supplemental jobs (job log "Add supplemental job", Ed 2026-12-03): a new job like 26-W-A001.1 linked to a job
    that was already billed. It is billed as a normal new invoice; the draft notes the parent job and its invoice."""
    out = []
    for job, c in picked:
        parent = (job.get("parent_job_number") or "").strip()
        if not parent:
            continue
        found = db.rows("SELECT DISTINCT i.qb_doc_number, i.inv_number, i.register_id FROM invoices i"
                        " JOIN invoice_lines l ON l.invoice_id=i.id"
                        " WHERE l.job_number=? AND i.status NOT IN ('voided','cancelled') AND i.parent_id IS NULL"
                        " ORDER BY i.id", (parent,))
        mine = [f for f in found if f["register_id"] == c.get("register_id")]
        numbers = sorted({f["qb_doc_number"] or f["inv_number"] for f in mine if f["qb_doc_number"] or f["inv_number"]})
        line = f"Supplement to {parent}, invoice {', '.join(numbers) if numbers else 'not found in billing for this customer'}"
        if line not in out:
            out.append(line)
    return out


def _header(picked):
    job0, c0 = picked[0]
    refs = sorted({c.get("customer_ref") for _, c in picked if c.get("customer_ref")})
    instructions = sorted({c.get("billing_instructions") for _, c in picked if c.get("billing_instructions")})
    numbers = sorted({j["job_number"] for j, _ in picked})
    memo = "Jobs: " + job_list(numbers)
    memo += "".join("\n" + s for s in supplement_notes(picked))
    if refs:
        memo += "\nCustomer ref # / PO: " + ", ".join(refs)
    return {"company": job0["company"], "office": job0["office"], "register_id": c0["register_id"],
            "customer_name": c0["customer_name"], "customer_ref": ", ".join(refs) or None,
            "installation": _installation(job0) or None,
            "location": _job_location(job0) or None,
            "memo": memo, "instructions": "\n".join(instructions) or None,
            "currency": connector.currency(c0["register_id"], job0["company"])}


def build(user, row_ids):
    user.require(ACCOUNTING, ADMIN)
    picked = _collect(row_ids)
    for job, _ in picked:
        user.require_office(job["office"])
    taken = _rows_in_open_invoice([c["row_id"] for _, c in picked])
    if taken:
        raise BLError(f"A ticked line is already on invoice {taken[0]['ref']}.")
    head = _header(picked)
    problems = setup_problems(head["company"], head["office"])
    if problems:
        raise BLError(" ".join(problems) + " An admin sets this on the Admin page.", code="setup")
    connector.qb_customer(head["register_id"], head["company"])
    lines = _lines(picked)
    loc = _location_by_name(head)      # read from QuickBooks before taking the database lock
    now = int(time.time())
    with db.transaction():
        inv_id = db.insert(
            "INSERT INTO invoices (company, office, register_id, customer_name, status, total_cents, customer_ref, memo,"
            " note, built_by, built_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (head["company"], head["office"], head["register_id"], head["customer_name"], "draft",
             sum(l["amount_cents"] for l in lines), head["customer_ref"], head["memo"], head["instructions"],
             user.name, now, now))
        db.run("UPDATE invoices SET ref=?, currency=?, installation=? WHERE id=?",
               (f"LB{inv_id:06d}", head["currency"], head["installation"], inv_id))
        if loc:
            db.run("UPDATE invoices SET location_id=?, location_name=? WHERE id=?", (loc["id"], loc["name"], inv_id))
        _save_lines(inv_id, lines)
        _apply_po(inv_id)
        db.log(inv_id, "Draft built", user.name, {"jobs": sorted({l["job_number"] for l in lines}),
                                                  "total": money(sum(l["amount_cents"] for l in lines))})
    return detail(user, inv_id)


def _save_lines(inv_id, lines):
    db.run("DELETE FROM invoice_lines WHERE invoice_id=?", (inv_id,))
    db.insert_many("invoice_lines", ("invoice_id", "position", "job_number", "row_id", "kind", "cost_id", "description",
                                     "qb_item_id", "qb_item_name", "full_cents", "share_pct", "amount_cents", "service_date",
                                     "detail"),
                   [(inv_id, pos, l["job_number"], l["row_id"], l["kind"], l["cost_id"], l["description"],
                     l["qb_item_id"], l["qb_item_name"], l["full_cents"], l["share_pct"], l["amount_cents"],
                     l.get("service_date"), l.get("detail"))
                    for pos, l in enumerate(lines)])


def _stored_lines(inv_id):
    return db.rows("SELECT * FROM invoice_lines WHERE invoice_id=? ORDER BY position", (inv_id,))


def _fresh_lines(inv, force=True):
    """Recompute the invoice's lines from the job log and prices as they are now."""
    if inv.get("parent_id"):
        return _stored_lines(inv["id"])   # supplemental charges are typed in billing, not taken from the job log
    rows = sorted({l["row_id"] for l in _stored_lines(inv["id"])})
    return _lines(_collect(rows, force), bool(inv.get("analysis_detail")))


def _sync_dates(inv_id, stored, fresh):
    """Keep each line's job date as the job log has it now (a date change alone doesn't send a draft back)."""
    for s, f in zip(stored, fresh):
        if f.get("service_date") and s.get("service_date") != f["service_date"]:
            db.run("UPDATE invoice_lines SET service_date=? WHERE id=?", (f["service_date"], s["id"]))


def _same(stored, fresh):
    key = lambda l: (l["job_number"], l["row_id"], l["kind"], l["cost_id"], l["description"], l["qb_item_id"], l["amount_cents"],
                     l.get("detail") if l["kind"] == "analysis" else None)
    return [key(l) for l in stored] == [key(l) for l in fresh]


def _rebuild(inv_id, actor, why, edit=False, force=True):
    inv = _inv(inv_id)
    try:
        fresh = _fresh_lines(inv, force)
        head = None if inv.get("parent_id") else _header(_collect(sorted({l["row_id"] for l in fresh}), False))
    except BLError as err:
        db.run("UPDATE invoices SET status='draft', note=?, updated_at=? WHERE id=?", (err.message, int(time.time()), inv_id))
        return
    with db.transaction():
        if head:   # the customer ref # / PO and the message follow the job log (or the ref typed in billing)
            db.run("UPDATE invoices SET customer_ref=?, memo=? WHERE id=?", (head["customer_ref"], head["memo"], inv_id))
        _save_lines(inv_id, fresh)
        if head:
            _apply_po(inv_id)
        back = inv["status"] != "draft"
        db.run("UPDATE invoices SET status='draft', total_cents=?, updated_at=? WHERE id=?",
               (_total(inv, fresh), int(time.time()), inv_id))
        db.log(inv_id, why + (" (back to Draft)" if back else ""), actor, {"edit": True} if edit else None)


# ---------------------------------------------------------------- discount and totals

def discount_cents(inv, subtotal):
    """One discount per invoice, % or $ (Ed, 2026-12-02). QuickBooks rounds a % discount to the cent, half up."""
    kind, value = inv.get("discount_kind"), inv.get("discount_value")
    if not kind or not value or subtotal <= 0:
        return 0
    if kind == "pct":
        return int((subtotal * int(round(value * 10000)) + 500000) // 1000000)   # value is a % with up to 4 decimals
    return min(int(value), subtotal)


def _total(inv, lines):
    sub = sum(l["amount_cents"] for l in lines)
    return sub - discount_cents(inv, sub)


def set_discount(user, inv_id, kind, value):
    """Accounting sets (or clears) the invoice's discount on a draft: a % or a $ amount."""
    inv = _act(user, inv_id, "edit")
    lines = _stored_lines(inv["id"])
    kind, num, shown = _parse_discount(kind, value, sum(l["amount_cents"] for l in lines), inv.get("currency"), inv["company"])
    with db.transaction():
        db.run("UPDATE invoices SET discount_kind=?, discount_value=?, updated_at=? WHERE id=?",
               (kind, num, int(time.time()), inv["id"]))
        inv = _inv(inv["id"])
        db.run("UPDATE invoices SET total_cents=? WHERE id=?", (_total(inv, lines), inv["id"]))
        db.log(inv["id"], "Discount changed", user.name, {"discount": shown, "edit": True})
    return detail(user, inv["id"])


def _parse_discount(kind, value, sub, cur, company=None):
    """(kind, value, shown): kind pct|amt|None; value the % or the cents."""
    kind = (kind or "").strip()
    if kind in ("", "none") or str(value or "").strip() in ("", "0"):
        kind, num, shown = None, None, "none"
    elif company is not None and company not in config.DISCOUNT_COMPANIES:
        raise BLError(f"Discounts aren't used on {config.COMPANIES.get(company, company)} invoices.")
    elif kind == "pct":
        try:
            num = round(float(str(value).replace("%", "").replace(",", "").strip()), 4)
        except ValueError:
            raise BLError("Enter the discount % as a number, e.g. 10.")
        if not 0 < num <= 100:
            raise BLError("The discount % must be more than 0 and at most 100.")
        shown = f"{num:g}%"
    elif kind == "amt":
        num = prices.rate_cents(value)
        if num <= 0:
            raise BLError("The discount must be more than 0.")
        if num > sub:
            raise BLError(f"The discount can't be more than the invoice's lines ({money(sub, cur)}).")
        shown = money(num, cur)
    else:
        raise BLError("Pick % or $ for the discount.")
    return kind, num, shown


def edit_line(user, inv_id, position, body):
    """Change one line of a draft (Ed, 2026-12-02): its description, product/service and the customer's amount.
    The change is kept with that customer's price for the job (or the cost), so a refreshed or rebuilt draft keeps it,
    and the other customers on the job are not affected."""
    inv = _act(user, inv_id, "edit")
    if inv.get("parent_id"):
        return edit_charge(user, inv_id, position, body)
    lines = _stored_lines(inv["id"])
    line = next((l for l in lines if l["position"] == int(position)), None)
    if not line or line["kind"] not in ("service", "cost"):
        raise BLError("Line not found. Refresh the page.")
    prefix = line["job_number"] + " "
    text = str(body.get("description") or "").strip()
    text = (text[len(prefix):] if text.startswith(prefix) else text).strip()[:200]
    if not text:
        raise BLError("The description can't be empty.")
    item_id = str(body.get("qb_item_id") or line["qb_item_id"] or "")
    item = next((i for i in qbo.items(inv["company"]) if i["id"] == item_id), None)
    if not item:
        raise BLError("Pick the QuickBooks product/service.")
    amount = prices.rate_cents(body.get("amount"))
    if amount <= 0:
        raise BLError("The amount must be more than 0.")
    job = joblog.job(line["job_number"]) or joblog.job(line["job_number"], force=True)
    if not job:
        raise BLError("That job is no longer Ready to bill in the job log. Refresh the page.", code="stale")
    if line["kind"] == "service":
        # The job log's job description is added to the line by billing (Ed, 2026-12-03); keep only the typed part.
        about = " ".join(str(job.get("description") or "").split())
        text = " ".join(text.split())
        if about and text.lower().endswith(" - " + about.lower()):
            text = text[:-(len(about) + 3)].strip() or text
    cur = inv.get("currency")
    with db.transaction():
        if line["kind"] == "cost":
            db.set_setting(f"cost_pick:{inv['company']}:{line['job_number']}:{line['cost_id']}",
                           json.dumps({"id": item["id"], "name": item["name"]}))
            db.set_setting(f"cost_edit:{inv['company']}:{line['job_number']}:{line['cost_id']}:{line['row_id']}",
                           json.dumps({"description": text, "amount_cents": amount}))
        else:
            idx = sum(1 for l in lines if l["row_id"] == line["row_id"] and l["kind"] == "service"
                      and l["position"] < line["position"])
            price = job_price(job, line["row_id"])
            used = service_price_lines(job, price) if price else []
            if not price or idx >= len(used):
                raise BLError("The job's price changed. Refresh the page.", code="stale")
            pl = used[idx]
            idx = next(i for i, x in enumerate(price["lines"]) if x is pl)
            pct = float(_customer(job, line["row_id"])["share_pct"] or 0)
            if pl.get("share_pct") is not None:
                pct = float(pl["share_pct"])
            if price.get("own", True):
                computed = share_of(pl["amount_cents"], pct)
            else:
                computed = split(pl["amount_cents"], [(c["row_id"], float(c["share_pct"] or 0)) for c in job["customers"]])[line["row_id"]]
            new = []
            for i, x in enumerate(price["lines"]):
                x = dict(x)
                if not price.get("own", True) and x.get("share_cents") is None:
                    x["share_cents"] = split(x["amount_cents"], [(c["row_id"], float(c["share_pct"] or 0))
                                                                 for c in job["customers"]])[line["row_id"]]
                if i == idx:
                    x.update({"description": text, "qb_item_id": item["id"], "qb_item_name": item["name"],
                              "share_cents": None if amount == computed and price.get("own", True) else amount})
                new.append(x)
            _save_row_price(line["row_id"], line["job_number"], new, "manual", price.get("reason"), user.name,
                            price.get("currency") or cur)
        db.log(inv["id"], "Line changed", user.name, {"job": line["job_number"], "line": f"{prefix}{text}",
                                                      "product/service": item["name"], "amount": money(amount, cur),
                                                      "was": f"{line['description']} {money(line['amount_cents'], cur)}",
                                                      "edit": True})
    _rebuild(inv["id"], user.name, "Lines updated", edit=True, force=False)
    return detail(user, inv["id"])


# ---------------------------------------------------------------- reading invoices

def _inv(inv_id):
    found = db.row("SELECT * FROM invoices WHERE id=?", (int(inv_id),))
    if not found:
        raise BLError("Invoice not found.", status=404)
    return found


def preparers(inv):
    """Everyone who built or changed the invoice (shown on the invoice). Approving takes the Accounting
    Manager role; someone who has it may approve an invoice they built too (Ed, 2026-11-27)."""
    names = {inv["built_by"]}
    for e in db.rows("SELECT actor, detail FROM invoice_events WHERE invoice_id=? AND detail IS NOT NULL", (inv["id"],)):
        try:
            if json.loads(e["detail"]).get("edit"):
                names.add(e["actor"])
        except (ValueError, AttributeError):
            pass
    return {n for n in names if n}


def allowed(user, inv):
    mine = user.sees(inv["office"])
    acct = mine and user.has(ACCOUNTING, ADMIN)              # prepares
    mgr = mine and user.has(ACCOUNTING_MANAGER, ADMIN)       # approves, sends back, voids
    s = inv["status"]
    supp = bool(inv.get("parent_id"))
    corr = inv.get("corr_state")
    return {
        "add_charge": acct and ((not supp and s == "confirmed") or (supp and s == "draft" and not inv.get("split_pct"))),
        # Split invoice (Ed, 2026-12-05): Accounting splits an invoice in QuickBooks between billing parties.
        "split": acct and not supp and s == "confirmed" and not corr,
        "edit": acct and s in EDITABLE,
        "submit": acct and s == "draft",
        "approve": mgr and s == "submitted",
        "send_back": mgr and s in ("submitted",),
        "cancel": acct and s in EDITABLE,
        "retry": acct and s == "send_failed",
        "recheck": acct and s in ("mismatch", "confirmed"),
        "void": mgr and s in ("confirmed", "mismatch") and not corr,
        # Changing an invoice already in QuickBooks (Ed, 2026-12-02).
        "change_sent": mgr and s == "confirmed",
        "correct": acct and s == "confirmed" and not corr,
        "corr_edit": acct and s == "confirmed" and corr == "editing",
        "corr_approve": mgr and s == "confirmed" and corr == "submitted",
        "corr_send_back": mgr and s == "confirmed" and corr == "submitted",
        "corr_cancel": (acct or mgr) and bool(corr),
        # Hold for PO (Ed, 2026-12-03): in QuickBooks, waits for a revised P.O.; printing is off meanwhile.
        "po_hold": (acct or mgr) and s in ("confirmed", "mismatch") and not inv.get("po_hold_at"),
        "po_release": (acct or mgr) and bool(inv.get("po_hold_at")),
        "print": bool(inv.get("qb_invoice_id")) and s not in ("voided", "cancelled", "sending") and not inv.get("po_hold_at"),
    }


def detail(user, inv_id):
    inv = _inv(inv_id)
    user.require(MANAGER, *ACCOUNTS)
    user.require_office(inv["office"])
    inv["lines"] = _stored_lines(inv["id"])
    inv["subtotal_cents"] = sum(l["amount_cents"] for l in inv["lines"])
    inv["discount_cents"] = discount_cents(inv, inv["subtotal_cents"])
    inv["discount_allowed"] = inv["company"] in config.DISCOUNT_COMPANIES
    inv["events"] = db.rows("SELECT at, actor, action, detail FROM invoice_events WHERE invoice_id=? ORDER BY id", (inv["id"],))
    for e in inv["events"]:
        e["detail"] = json.loads(e["detail"]) if e["detail"] else None
    inv["status_label"] = "Hold for PO" if inv.get("po_hold_at") else LABELS[inv["status"]]
    inv["company_name"] = config.COMPANIES.get(inv["company"], inv["company"])
    inv["country_location"] = country_location(inv["company"])
    if not inv["country_location"]:
        loc = location(inv["company"], inv["office"])
        inv["location_name"] = loc["qb_location_name"] if loc else None
    elif inv["status"] in EDITABLE and user.has(ACCOUNTING, ADMIN):
        try:
            inv["countries"] = qbo.locations(inv["company"])
        except BLError as err:
            inv["countries_error"] = err.message
    inv["taxable"] = office_taxable(inv["company"], inv["office"])
    inv["can"] = allowed(user, inv)
    inv["preparers"] = sorted(preparers(inv))
    inv["check_detail"] = json.loads(inv["check_detail"]) if inv["check_detail"] else None
    inv["changes"] = db.rows("SELECT * FROM qb_changes WHERE invoice_id=? ORDER BY id DESC", (inv["id"],))
    inv["supplemental"] = bool(inv.get("parent_id")) and not inv.get("split_pct")
    inv["split_part"] = bool(inv.get("split_pct"))
    inv["parent"] = (db.row("SELECT id, ref, qb_doc_number, inv_number FROM invoices WHERE id=?", (inv["parent_id"],))
                     if inv.get("parent_id") else None)
    kids = db.rows("SELECT id, ref, status, total_cents, qb_doc_number, inv_number, split_pct, customer_name FROM invoices"
                   " WHERE parent_id=? ORDER BY id", (inv["id"],))
    for x in kids:
        x["status_label"] = LABELS[x["status"]]
    inv["supplements"] = [x for x in kids if not x.get("split_pct")]
    inv["splits"] = [x for x in kids if x.get("split_pct")]
    if user.has(ACCOUNTING, ADMIN) and (inv["can"]["add_charge"] or inv["can"]["edit"] or inv["can"]["corr_edit"]):
        inv["items"] = qbo.items(inv["company"])
        # An item already on a line stays pickable even when it is no longer on the Admin's list.
        have = {i["id"] for i in inv["items"]}
        for l in inv["lines"] + (json.loads(inv.get("corr_data") or "{}").get("lines") or []):
            if l.get("qb_item_id") and str(l["qb_item_id"]) not in have:
                have.add(str(l["qb_item_id"]))
                inv["items"] = inv["items"] + [{"id": str(l["qb_item_id"]), "name": l.get("qb_item_name") or str(l["qb_item_id"])}]
    if inv["country_location"] and inv["can"]["change_sent"] and "countries" not in inv:
        try:
            inv["countries"] = qbo.locations(inv["company"])
        except BLError as err:
            inv["countries_error"] = err.message
    corr = json.loads(inv.pop("corr_data") or "null")
    if corr and inv.get("corr_state"):
        sub = sum(l["amount_cents"] for l in corr["lines"])
        disc = discount_cents(corr, sub)
        inv["correction"] = {**corr, "state": inv["corr_state"], "subtotal_cents": sub, "discount_cents": disc,
                             "total_cents": sub - disc}
    inv["has_analysis"] = any(l["kind"] == "analysis" for l in inv["lines"])
    for l in inv["lines"]:
        l["tests"] = json.loads(l["detail"]) if l.get("detail") else None
    inv["job_reports"] = {}
    for n in sorted({l["job_number"] for l in inv["lines"] if l.get("job_number")}):
        try:
            j = joblog.job(n)
        except BLError:
            j = None
        if j and j.get("reports"):
            inv["job_reports"][n] = len(j["reports"])
    if inv["status"] in EDITABLE:
        try:
            inv["stale"] = not _same(inv["lines"], _fresh_lines(inv, force=False))
        except BLError as err:
            inv["stale"] = err.message
    return inv


def history(user, office="", company="", month="", status="", q=""):
    user.require(MANAGER, *ACCOUNTS)
    offices = user.visible_offices()
    if not offices:
        return []
    sql = ("SELECT i.*, (SELECT COUNT(*) FROM qb_changes c WHERE c.invoice_id=i.id AND c.resolved_at IS NULL) AS open_changes"
           " FROM invoices i WHERE i.office IN (" + ",".join("?" * len(offices)) + ")")
    args = list(offices)
    if status == "po_hold":
        sql += " AND i.po_hold_at IS NOT NULL"
        status = ""
    for col, val in (("office", office), ("company", company), ("status", status)):
        if val:
            sql += f" AND i.{col}=?"
            args.append(val)
    if month:
        start = int(time.mktime(time.strptime(month + "-01", "%Y-%m-%d")))
        y, m = map(int, month.split("-"))
        end = int(time.mktime(time.strptime(f"{y + m // 12}-{m % 12 + 1:02d}-01", "%Y-%m-%d")))
        sql += " AND i.built_at>=? AND i.built_at<?"
        args += [start, end]
    if q:
        sql += (" AND (LOWER(i.customer_name) LIKE ? OR LOWER(COALESCE(i.qb_doc_number,'')) LIKE ? OR LOWER(i.ref) LIKE ?"
                " OR i.id IN (SELECT invoice_id FROM invoice_lines WHERE LOWER(job_number) LIKE ?))")
        args += ["%" + q.lower().strip() + "%"] * 4
    found = db.rows(sql + " ORDER BY i.id DESC LIMIT 300", args)
    jobs = {}
    for r in db.rows("SELECT DISTINCT invoice_id, job_number FROM invoice_lines WHERE invoice_id IN ("
                     + ",".join(str(int(f["id"])) for f in found) + ")") if found else []:
        jobs.setdefault(r["invoice_id"], []).append(r["job_number"])
    for f in found:
        f["jobs"] = sorted(jobs.get(f["id"], []))
        f["status_label"] = "Hold for PO" if f.get("po_hold_at") else LABELS[f["status"]]
    return found


def pending_approval(user):
    offices = user.visible_offices()
    if not offices or not user.has(ACCOUNTING_MANAGER, ADMIN):
        return 0
    return db.row("SELECT COUNT(*) AS n FROM invoices WHERE status='submitted' AND office IN ("
                  + ",".join("?" * len(offices)) + ")", offices)["n"]


# ---------------------------------------------------------------- draft actions

def _act(user, inv_id, action):
    inv = _inv(inv_id)
    user.require(*ACCOUNTS)
    user.require_office(inv["office"])
    if not allowed(user, inv)[action]:
        mgr_only = ("approve", "send_back", "void", "change_sent", "corr_approve", "corr_send_back")
        if action in mgr_only and not user.has(ACCOUNTING_MANAGER, ADMIN):
            raise BLError("This needs the Accounting Manager role.", code="forbidden", status=403)
        if action not in mgr_only and not user.has(ACCOUNTING, ADMIN):
            raise BLError("This needs the Accounting role.", code="forbidden", status=403)
        raise BLError(f"This invoice is {LABELS[inv['status']]}; that isn't possible now.", code="state", status=409)
    return inv


def _charge_line(company, job_numbers, body):
    """One typed extra charge: job, what it is, QuickBooks item, amount."""
    job = str(body.get("job_number") or "").strip().upper()
    if job not in job_numbers:
        raise BLError("Pick one of the jobs on the invoice.")
    what = str(body.get("description") or "").strip()[:200]
    if not what:
        raise BLError("Say what the charge is for, e.g. Additional test: Sulfur.")
    item = next((i for i in qbo.items(company) if i["id"] == str(body.get("qb_item_id") or "")), None)
    if not item:
        raise BLError("Pick the QuickBooks product/service.")
    amount = prices.rate_cents(body.get("amount"))
    if amount <= 0:
        raise BLError("The amount must be more than 0.")
    return job, what, item, amount


def add_charge(user, inv_id, body):
    """An extra charge on jobs that were already invoiced (e.g. a test added to the COA later).
    On a confirmed invoice it starts a supplemental invoice for the same customer, company and office;
    on a supplemental draft it adds another line. The original invoice is never changed."""
    inv = _act(user, inv_id, "add_charge")
    parent = _inv(inv["parent_id"]) if inv.get("parent_id") else inv
    plines = _stored_lines(parent["id"])
    rows = {l["job_number"]: l["row_id"] for l in plines}
    job, what, item, amount = _charge_line(parent["company"], rows, body)
    reason = str(body.get("reason") or "").strip()[:300]
    line = {"job_number": job, "row_id": rows[job], "kind": "extra", "cost_id": None,
            "description": f"{job} {what}", "qb_item_id": item["id"], "qb_item_name": item["name"],
            "full_cents": amount, "share_pct": 100.0, "amount_cents": amount}
    now = int(time.time())
    with db.transaction():
        if inv.get("parent_id"):
            target = inv["id"]
            lines = _stored_lines(target) + [line]
            db.log(target, "Charge added", user.name, {"job": job, "charge": what, "amount": money(amount),
                                                      "reason": reason or None, "edit": True})
        else:
            number = parent.get("qb_doc_number") or parent.get("inv_number") or parent["ref"]
            target = db.insert(
                "INSERT INTO invoices (company, office, register_id, customer_name, status, total_cents, customer_ref, memo,"
                " note, built_by, built_at, updated_at, parent_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (parent["company"], parent["office"], parent["register_id"], parent["customer_name"], "draft", amount,
                 parent["customer_ref"], f"Additional charges to invoice {number}.", None, user.name, now, now, parent["id"]))
            db.run("UPDATE invoices SET ref=?, currency=?, location_id=?, location_name=?, installation=? WHERE id=?",
                   (f"LB{target:06d}", parent.get("currency"), parent.get("location_id"), parent.get("location_name"),
                    parent.get("installation"), target))
            lines = [line]
            db.log(target, "Supplemental invoice started", user.name, {"for invoice": number, "job": job, "charge": what,
                                                                         "amount": money(amount), "reason": reason or None})
            db.log(parent["id"], "Supplemental invoice started", user.name, {"supplemental": f"LB{target:06d}",
                                                                              "charge": what, "amount": money(amount)})
        for pos, l in enumerate(lines):
            l["position"] = pos
        _save_lines(target, lines)
        db.run("UPDATE invoices SET total_cents=?, status='draft', updated_at=? WHERE id=?",
               (_total(_inv(target), lines), now, target))
    return detail(user, target)


def edit_charge(user, inv_id, position, body):
    """Change one typed charge on a supplemental draft (job, what it is for, product/service, amount)."""
    inv = _act(user, inv_id, "edit")
    if not inv.get("parent_id"):
        raise BLError("Only supplemental charges are edited this way. Change the job's price instead.")
    lines = _stored_lines(inv["id"])
    old = next((l for l in lines if l["position"] == int(position)), None)
    if not old:
        raise BLError("Charge not found.")
    rows = {l["job_number"]: l["row_id"] for l in _stored_lines(inv["parent_id"])}
    job, what, item, amount = _charge_line(inv["company"], rows, body)
    reason = str(body.get("reason") or "").strip()[:300]
    old.update({"job_number": job, "row_id": rows[job], "description": f"{job} {what}", "qb_item_id": item["id"],
                "qb_item_name": item["name"], "full_cents": amount, "share_pct": 100.0, "amount_cents": amount})
    with db.transaction():
        _save_lines(inv["id"], lines)
        db.run("UPDATE invoices SET total_cents=?, status='draft', updated_at=? WHERE id=?",
               (_total(inv, lines), int(time.time()), inv["id"]))
        db.log(inv["id"], "Charge changed", user.name, {"job": job, "charge": what, "product/service": item["name"],
                                                       "amount": money(amount), "reason": reason or None, "edit": True})
    return detail(user, inv["id"])


def remove_charge(user, inv_id, position):
    inv = _act(user, inv_id, "edit")
    if not inv.get("parent_id"):
        raise BLError("Only supplemental charges can be removed one by one.")
    lines = _stored_lines(inv["id"])
    keep = [l for l in lines if l["position"] != int(position)]
    if len(keep) == len(lines):
        raise BLError("Charge not found.")
    if not keep:
        raise BLError("That is the only charge. Cancel the draft instead.")
    gone = next(l for l in lines if l["position"] == int(position))
    with db.transaction():
        _save_lines(inv["id"], keep)
        db.run("UPDATE invoices SET total_cents=?, status='draft', updated_at=? WHERE id=?",
               (_total(inv, keep), int(time.time()), inv["id"]))
        db.log(inv["id"], "Charge removed", user.name, {"charge": gone["description"], "edit": True})
    return detail(user, inv["id"])


def addable(user, inv_id):
    """Priced Ready to bill rows that could join this draft: same customer, QuickBooks company, office and installation."""
    inv = _act(user, inv_id, "edit")
    if inv.get("parent_id"):
        return []
    first = next((l["job_number"] for l in _stored_lines(inv["id"])), None)
    job = joblog.job(first) if first else None
    key = _installation_key(job) if job else None
    return [r for r in queue(user, inv["office"], inv["company"], force=True)
            if r["register_id"] == inv["register_id"] and not r["invoice"] and r["amount_cents"] is not None
            and (key is None or _installation_key(r) == key)]


def add_jobs(user, inv_id, row_ids):
    """Add more Ready to bill jobs (customer rows) to a draft built earlier."""
    inv = _act(user, inv_id, "edit")
    if inv.get("parent_id"):
        raise BLError("Add another charge instead.")
    new = [int(r) for r in (row_ids or [])]
    if not new:
        raise BLError("Tick at least one job to add.")
    have = {l["row_id"] for l in _stored_lines(inv["id"])}
    taken = [t for t in _rows_in_open_invoice(new) if t["id"] != inv["id"]]
    if taken:
        raise BLError(f"A ticked job is already on invoice {taken[0]['ref']}.")
    picked = _collect(sorted(have | set(new)))   # checks same customer, company and office
    for job, _ in picked:
        user.require_office(job["office"])
    head = _header(picked)
    if (head["register_id"], head["company"], head["office"]) != (inv["register_id"], inv["company"], inv["office"]):
        raise BLError("Only jobs for the same customer, QuickBooks company and office can go on this invoice.")
    lines = _lines(picked, bool(inv.get("analysis_detail")))
    added = sorted({j["job_number"] for j, c in picked if c["row_id"] in new})
    with db.transaction():
        _save_lines(inv["id"], lines)
        db.run("UPDATE invoices SET status='draft', total_cents=?, customer_ref=?, memo=?, note=?, installation=?, updated_at=?"
               " WHERE id=?", (_total(inv, lines), head["customer_ref"], head["memo"], head["instructions"],
                               head["installation"], int(time.time()), inv["id"]))
        _apply_po(inv["id"])
        db.log(inv["id"], "Jobs added", user.name, {"jobs": added, "edit": True})
    return detail(user, inv["id"])


def remove_job(user, inv_id, job_number):
    inv = _act(user, inv_id, "edit")
    if inv.get("parent_id"):
        raise BLError("Remove the charge instead.")
    rows = sorted({l["row_id"] for l in _stored_lines(inv["id"]) if l["job_number"] != job_number})
    if not rows:
        raise BLError("That is the only job on this invoice. Cancel the draft instead.")
    picked = _collect(rows)
    lines = _lines(picked, bool(inv.get("analysis_detail")))
    head = _header(picked)
    with db.transaction():
        _save_lines(inv["id"], lines)
        db.run("UPDATE invoices SET status='draft', total_cents=?, customer_ref=?, memo=?, note=?, installation=?, updated_at=?"
               " WHERE id=?", (_total(inv, lines), head["customer_ref"], head["memo"], head["instructions"],
                               head["installation"], int(time.time()), inv["id"]))
        _apply_po(inv["id"])
        db.log(inv["id"], "Job removed", user.name, {"job": job_number, "edit": True})
    return detail(user, inv["id"])


def today_local():
    """Today's date in the company's time zone (the server clock is UTC)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo(config.TIME_ZONE)).date()
    except Exception:   # no time zone data on this PC: Pacific standard time
        return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=8)).date()


def set_date(user, inv_id, text):
    """Accounting picks the invoice date on a draft. Empty = the day it is approved."""
    inv = _act(user, inv_id, "edit")
    text = (text or "").strip()
    if text:
        try:
            day = datetime.date.fromisoformat(text)
        except ValueError:
            raise BLError("Enter the date like 25 Nov 2026.")
        if day > today_local() + datetime.timedelta(days=31) or day < today_local() - datetime.timedelta(days=366):
            raise BLError("The invoice date must be within a year back or a month ahead.")
        text = day.isoformat()
    with db.transaction():
        db.run("UPDATE invoices SET invoice_date=?, updated_at=? WHERE id=?", (text or None, int(time.time()), inv["id"]))
        db.log(inv["id"], "Invoice date changed", user.name, {"date": text or "day it is approved", "edit": True})
    return detail(user, inv["id"])


def _location_by_name(head):
    """labs-sg: the live QuickBooks Location matching the job log's Location name, or None (then Accounting picks
    the country on the draft, as before)."""
    if not country_location(head["company"]) or not head.get("location"):
        return None
    want = head["location"].lower()
    return next((l for l in qbo.locations(head["company"]) if " ".join(l["name"].split()).lower() == want), None)


def set_location(user, inv_id, location_id):
    """labs-sg: Accounting picks the country (a QuickBooks Location) where the job was done."""
    inv = _act(user, inv_id, "edit")
    if not country_location(inv["company"]):
        raise BLError("This company's invoices use the office's Location.")
    loc = next((l for l in qbo.locations(inv["company"]) if l["id"] == str(location_id or "")), None)
    if not loc:
        raise BLError("Pick a country from the list.")
    with db.transaction():
        db.run("UPDATE invoices SET location_id=?, location_name=?, updated_at=? WHERE id=?",
               (loc["id"], loc["name"], int(time.time()), inv["id"]))
        db.log(inv["id"], "Country set", user.name, {"country": loc["name"], "edit": True})
    return detail(user, inv["id"])


def set_cost_item(user, inv_id, job_number, cost_id, item_id):
    """Accounting picks the QuickBooks product/service for one job log cost on the draft. The pick is kept for
    that cost, so it survives a refresh from the job log and a rebuilt draft."""
    inv = _act(user, inv_id, "edit")
    line = next((l for l in _stored_lines(inv["id"]) if l["kind"] == "cost" and l["job_number"] == str(job_number)
                 and str(l["cost_id"]) == str(cost_id)), None)
    if not line:
        raise BLError("That cost is not on this invoice.")
    item = next((i for i in qbo.items(inv["company"]) if i["id"] == str(item_id or "")), None)
    if not item:
        raise BLError("Pick a product/service from the list.")
    with db.transaction():
        db.set_setting(f"cost_pick:{inv['company']}:{line['job_number']}:{line['cost_id']}",
                       json.dumps({"id": item["id"], "name": item["name"]}))
        db.log(inv["id"], "Product/service picked", user.name,
               {"cost": line["description"].split(",")[0], "product/service": item["name"], "edit": True})
    _rebuild(inv["id"], user.name, "Lines updated", edit=True)
    return detail(user, inv["id"])


def refresh_draft(user, inv_id):
    inv = _act(user, inv_id, "edit")
    _rebuild(inv["id"], user.name, "Lines refreshed from the job log", edit=True)
    return detail(user, inv["id"])


def submit(user, inv_id):
    inv = _act(user, inv_id, "submit")
    _need_items(_stored_lines(inv["id"]))
    fresh = _fresh_lines(inv)
    if not _same(_stored_lines(inv["id"]), fresh):
        _rebuild(inv["id"], user.name, "Lines refreshed from the job log")
        raise BLError("The job details changed in the job log, so the lines were updated. Check them and submit again.",
                      code="stale", status=409)
    with db.transaction():
        db.run("UPDATE invoices SET status='submitted', submitted_by=?, submitted_at=?, updated_at=? WHERE id=?",
               (user.name, int(time.time()), int(time.time()), inv["id"]))
        db.log(inv["id"], "Submitted for approval", user.name, {"total": money(inv["total_cents"])})
    return detail(user, inv["id"])


def send_back(user, inv_id, note):
    inv = _act(user, inv_id, "send_back")
    note = (note or "").strip()[:500]
    if not note:
        raise BLError("Say what needs changing.")
    with db.transaction():
        db.run("UPDATE invoices SET status='draft', updated_at=? WHERE id=?", (int(time.time()), inv["id"]))
        db.log(inv["id"], "Sent back to Draft", user.name, {"note": note})
    return detail(user, inv["id"])


def cancel(user, inv_id, reason=""):
    inv = _act(user, inv_id, "cancel")
    with db.transaction():
        db.run("UPDATE invoices SET status='cancelled', updated_at=? WHERE id=?", (int(time.time()), inv["id"]))
        db.log(inv["id"], "Draft cancelled", user.name, {"reason": reason} if reason else None)
    return detail(user, inv["id"])


def _apply_po(inv_id):
    """The invoice's P.O. (Ed, 2026-12-05): on an invoice with several jobs the jobs' own P.O.s are not used; the P.O.
    field starts empty and Accounting types the batch's master P.O. on the draft. An invoice for one job keeps that
    job's P.O. unless Accounting typed another. The message's 'Customer ref # / PO' line follows the field."""
    inv = _inv(inv_id)
    if inv.get("parent_id"):
        return
    jobs = {l["job_number"] for l in _stored_lines(inv_id)}
    if inv.get("invoice_po") is not None:
        ref = inv["invoice_po"] or None
    elif len(jobs) > 1:
        ref = None
    else:
        ref = inv.get("customer_ref") or None
    db.run("UPDATE invoices SET customer_ref=?, memo=? WHERE id=?", (ref, _memo_with_ref(inv.get("memo"), ref), inv_id))


def set_analysis_detail(user, inv_id, per_test):
    """Analysis on the invoice (Ed, 2026-12-05): one Analysis line per job (default) or one line per test."""
    inv = _act(user, inv_id, "edit")
    if inv.get("parent_id"):
        raise BLError("This invoice has no analysis worksheet lines.")
    value = 1 if per_test in (True, 1, "1", "true", "test") else 0
    if value == (inv.get("analysis_detail") or 0):
        return detail(user, inv["id"])
    db.run("UPDATE invoices SET analysis_detail=?, updated_at=? WHERE id=?", (value, int(time.time()), inv["id"]))
    _rebuild(inv["id"], user.name, "Analysis shown " + ("one line per test" if value else "as one Analysis line"),
             edit=True, force=False)
    return detail(user, inv["id"])


def _worksheet_job(user, number):
    job = joblog.job(number) or joblog.job(number, force=True)
    if not job:
        raise BLError("That job is not Ready to bill in the job log, so its worksheet can't be opened here. "
                      "An invoice shows its tests under View tests.", status=404)
    user.require_office(job["office"])
    return job


def worksheet(user, number):
    """A job's analysis worksheet: its tests, and each customer's price for them (own list x share)."""
    user.require(MANAGER, *ACCOUNTS)
    job = _worksheet_job(user, number)
    rows = analysis.job_rows(number)
    locked = _rows_in_open_invoice([c["row_id"] for c in job["customers"]], statuses=LOCKED)
    customers = []
    for c in job["customers"]:
        cur = row_currency(job, c["row_id"])
        tests, missing = analysis.priced(job, c, cur)
        customers.append({"row_id": c["row_id"], "register_id": c["register_id"], "customer_name": c["customer_name"],
                          "share_pct": c["share_pct"], "currency": cur, "tests": tests, "missing": missing,
                          "total_cents": None if missing else sum(t["amount_cents"] for t in tests),
                          "list": analysis.price_map(c["register_id"], job["office"], cur,
                                                     job.get("job_date") or datetime.date.today().isoformat())})
    item = analysis.item_for(job["company"], job["office"])
    price_item = None
    if rows and item:
        for c in job["customers"]:
            p = job_price(job, c["row_id"])
            if p and any(str(l["qb_item_id"]) == str(item["id"]) for l in p["lines"]):
                price_item = item["name"]
    return {"job_number": number, "office": job["office"], "company": job["company"], "job_date": job.get("job_date"),
            "description": job.get("description"), "scope": job.get("scope"),
            "rows": [{k: r[k] for k in ("id", "test_id", "custom_name", "method_id", "method_text", "revision", "qty",
                                        "rate_cents", "updated_by", "updated_at")} for r in rows],
            "customers": customers, "item": item, "price_item_replaced": price_item,
            "locked": [{"id": t["id"], "ref": t["ref"], "status": LABELS[t["status"]]} for t in locked],
            "can_edit": user.has(ACCOUNTING, ADMIN) and not locked,
            "packages": analysis.packages(user, job["customers"][0]["register_id"] if len(job["customers"]) == 1 else None)}


def save_worksheet(user, number, body):
    """Accounting saves a job's worksheet; drafts with the job are rebuilt (like a changed job price)."""
    user.require(ACCOUNTING, ADMIN)
    job = _worksheet_job(user, number)
    if _rows_in_open_invoice([c["row_id"] for c in job["customers"]], statuses=LOCKED):
        raise BLError("This job is already on an approved or sent invoice. Void it first to change its tests.")
    with db.transaction():
        analysis.save_rows(number, body.get("rows") or [], user.name)
        n = len(analysis.job_rows(number))
        for c in job["customers"]:
            for inv in _invoices_with_row(c["row_id"], EDITABLE):
                db.log(inv["id"], "Analysis worksheet changed", user.name, {"job": number, "tests": n, "edit": True})
    done = set()
    for c in job["customers"]:
        for inv in _invoices_with_row(c["row_id"], EDITABLE):
            if inv["id"] not in done:
                done.add(inv["id"])
                _rebuild(inv["id"], user.name, f"Analysis of {number} changed", force=False)
    return worksheet(user, number)


def set_po(user, inv_id, text):
    """Accounting types the invoice's P.O. on a draft (the master P.O. of a batch). Empty = back to the default."""
    inv = _act(user, inv_id, "edit")
    if inv.get("parent_id"):
        raise BLError("A supplemental invoice keeps the P.O. of its invoice.")
    text = " ".join(str(text or "").split())[:200]
    with db.transaction():
        db.run("UPDATE invoices SET invoice_po=?, updated_at=? WHERE id=?", (text or None, int(time.time()), inv["id"]))
        _apply_po(inv["id"])
        db.log(inv["id"], "P.O. set" if text else "P.O. cleared", user.name, {"P.O.": text or None, "edit": True})
    return detail(user, inv["id"])


def set_number(user, inv_id, text):
    """Ed, 2026-12-02: a draft can carry its own invoice number (some customers need another format).
    Empty = the next number in billing's run, given at approval. A custom number does not use up the run."""
    inv = _act(user, inv_id, "edit")
    text = str(text or "").strip()
    if text:
        text = check_number(inv, text)
    if (text or None) == (inv.get("inv_number") or None):
        return detail(user, inv["id"])
    with db.transaction():
        db.run("UPDATE invoices SET inv_number=?, updated_at=? WHERE id=?", (text or None, int(time.time()), inv["id"]))
        db.log(inv["id"], "Invoice number set" if text else "Invoice number cleared", user.name,
               {"invoice number": text or "next in the run, given at approval", "edit": True})
    return detail(user, inv["id"])


def approve(user, inv_id):
    """Approve and send to QuickBooks right away. Nothing goes to QuickBooks before this."""
    inv = _act(user, inv_id, "approve")
    if country_location(inv["company"]) and not inv.get("location_id"):
        raise BLError("Pick the country where the job was done before approving.", code="needs_country")
    if inv.get("inv_number"):
        check_number(inv, inv["inv_number"])     # still free in billing and QuickBooks
    _need_items(_stored_lines(inv["id"]))
    fresh = _fresh_lines(inv)
    if not _same(_stored_lines(inv["id"]), fresh):
        _rebuild(inv["id"], user.name, "Job details changed in the job log")
        raise BLError("The job details changed in the job log after this was submitted, so it went back to Draft "
                      "with the new lines. It needs to be submitted and approved again.", code="stale", status=409)
    if not inv.get("parent_id"):
        _sync_dates(inv["id"], _stored_lines(inv["id"]), fresh)
    with db.transaction():
        number = inv.get("inv_number") or next_number(inv["office"], inv["company"])
        day = inv.get("invoice_date") or today_local().isoformat()
        db.run("UPDATE invoices SET status='approved', approved_by=?, approved_at=?, inv_number=?, invoice_date=?, updated_at=?"
               " WHERE id=?", (user.name, int(time.time()), number, day, int(time.time()), inv["id"]))
        db.log(inv["id"], "Approved", user.name, {"total": money(inv["total_cents"]), "invoice number": number or "from QuickBooks",
                                                  "invoice date": day})
    _send(_inv(inv["id"]), user.name)
    return detail(user, inv["id"])


# ---------------------------------------------------------------- invoice numbers

PER_RUN = 26 * 26 * 999     # AA001 .. ZZ999


def number_head(office, company):
    """The fixed start of a run's numbers: INV-W- for labs Wilmington, INV-SG- for all of labs-sg."""
    return config.INVOICE_FORMATS.get(company, "INV-{office}-").replace("{office}", office)


def format_number(head, n):
    """n-th number of a run: AA001 .. AA999, then AB001. Never resets."""
    if n >= PER_RUN:
        raise BLError(f"{head} has used every invoice number up to {head}ZZ999. Ask an admin to change the format.")
    block = n // 999
    return f"{head}{chr(65 + block // 26)}{chr(65 + block % 26)}{n % 999 + 1:03d}"


def parse_number(head, text):
    """INV-W-AB017 -> its place in the run (for setting where a run continues)."""
    text = (text or "").strip().upper()
    m = re.fullmatch(re.escape(head) + r"([A-Z])([A-Z])(\d{3})", text)
    if not m or m.group(3) == "000":
        raise BLError(f"Use the form {format_number(head, 0)}.")
    return ((ord(m.group(1)) - 65) * 26 + ord(m.group(2)) - 65) * 999 + int(m.group(3)) - 1


def next_number(office, company):
    """Hand out the next number (inside the approval's transaction). Returns None when QuickBooks numbers."""
    if config.INVOICE_NUMBERS != "billing":
        return None
    head = number_head(office, company)
    found = db.row("SELECT next_n FROM invoice_sequences WHERE run=?", (head,))
    n = found["next_n"] if found else 0
    if found:
        db.run("UPDATE invoice_sequences SET next_n=? WHERE run=?", (n + 1, head))
    else:
        db.run("INSERT INTO invoice_sequences (run, next_n) VALUES (?,?)", (head, n + 1))
    return format_number(head, n)


NUMBER_CHARS = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-/._#]*")


def is_run_number(text):
    """True when text has the form of one of billing's own runs (INV-W-AA001, INV-SG-AB017...)."""
    heads = {r["run"] for r in number_runs()}
    return any(re.fullmatch(re.escape(h) + r"[A-Z]{2}\d{3}", text.strip().upper()) for h in heads)


def check_number(inv, text):
    """A custom invoice number: QuickBooks takes at most 21 characters; it must not be in use in billing or
    in this QuickBooks company, and must not look like billing's own run (that would clash later)."""
    text = (text or "").strip()
    if len(text) > 21:
        raise BLError("QuickBooks takes at most 21 characters for an invoice number.")
    if not NUMBER_CHARS.fullmatch(text):
        raise BLError("Use letters, digits and - / . _ # only (no spaces).")
    if is_run_number(text):
        raise BLError(f"{text} looks like one of billing's own numbers. Leave the box empty to use the next one, "
                      "or use a different format.")
    clash = db.row("SELECT id, ref FROM invoices WHERE id<>? AND company=? AND status<>'cancelled'"
                   " AND (UPPER(COALESCE(inv_number,''))=? OR UPPER(COALESCE(qb_doc_number,''))=?)",
                   (inv["id"], inv["company"], text.upper(), text.upper()))
    if clash:
        raise BLError(f"Invoice number {text} is already used by billing invoice {clash['ref']}.")
    found = [i for i in qbo.find_by_doc_number(inv["company"], text) if i != str(inv.get("qb_invoice_id") or "")]
    if found:
        raise BLError(f"Invoice number {text} is already used in QuickBooks.")
    return text


def number_runs():
    """One row per run: labs has one per office, labs-sg one for the whole company."""
    out, seen = [], set()
    offices = db.rows("SELECT code, name FROM offices ORDER BY code")
    for company, company_name in config.COMPANIES.items():
        for o in offices:
            head = number_head(o["code"], company)
            if head in seen:
                continue
            seen.add(head)
            per_office = "{office}" in config.INVOICE_FORMATS.get(company, "INV-{office}-")
            found = db.row("SELECT next_n FROM invoice_sequences WHERE run=?", (head,))
            out.append({"run": head, "company": company, "company_name": company_name,
                        "office_name": o["name"] if per_office else "All offices",
                        "next": format_number(head, found["next_n"] if found else 0)})
    return out


def set_next_number(user, run, text):
    """Admin: where a run continues, e.g. after numbers were used by hand. Never goes backwards."""
    user.require(ADMIN)
    if not any(r["run"] == run for r in number_runs()):
        raise BLError("Unknown number run.")
    n = parse_number(run, text)
    found = db.row("SELECT next_n FROM invoice_sequences WHERE run=?", (run,))
    if found and n < found["next_n"]:
        raise BLError(f"Numbers can't go backwards: {format_number(run, found['next_n'] - 1)} is already used.")
    db.run("DELETE FROM invoice_sequences WHERE run=?", (run,))
    db.run("INSERT INTO invoice_sequences (run, next_n) VALUES (?,?)", (run, n))
    return number_runs()


# ---------------------------------------------------------------- sending and checking

def invoice_field_values(inv):
    """[{id, name, type, value}] for each printed field this company has and this invoice has a value for."""
    office = db.row("SELECT name FROM offices WHERE code=?", (inv["office"],))
    values = {"po": inv.get("customer_ref") or "", "installation": inv.get("installation") or "",
              "location": qbo.location_value(inv["company"], inv["office"], office["name"] if office else "")}
    fields = qbo.invoice_fields(inv["company"]) if any(values.values()) else {}
    # A field QuickBooks showed to be a dropdown is left blank (it only takes its own option numbers).
    return [{**fields[role], "value": value} for role, value in values.items()
            if value and fields.get(role) and qbo.sendable(inv["company"], fields[role]["id"], value)]


def _job_location(job):
    """labs-sg: the QuickBooks Location (country) the job log recorded for the job, by name; "" when none."""
    return " ".join(str(job.get("location") or "").split())


def _installation(job):
    """The job log's Installation for a job (text, or {name: ...}); for labs-sg jobs, the job log's free-text Port."""
    v = job.get("installation") or job.get("port")
    if isinstance(v, dict):
        v = v.get("name") or v.get("label")
    return str(v).strip() if v else ""


def _installation_key(job):
    """Jobs share an invoice only with the same installation. The job log's installation_id decides (each office
    has its own list, so two offices can use the same name); the name is the fallback when there is no id."""
    if job.get("installation_id") is not None:
        return ("id", str(job["installation_id"]))
    return ("name", _installation(job).lower())


def _qb_payload(inv):
    if country_location(inv["company"]):
        if not inv.get("location_id"):
            raise BLError("No country is picked for this invoice.", code="needs_country")
        location_id = inv["location_id"]
    else:
        location_id = location(inv["company"], inv["office"])["qb_location_id"]
    customer = connector.qb_customer(inv["register_id"], inv["company"])
    lines = _stored_lines(inv["id"])
    disc = discount_cents(inv, sum(l["amount_cents"] for l in lines))
    return {"customer_id": customer["qb_id"], "location_id": location_id,
            "txn_date": inv.get("invoice_date") or today_local().isoformat(),
            "tax_code": line_tax_code(inv["company"], inv["office"]), "taxable": office_taxable(inv["company"], inv["office"]),
            "global_tax": tax_code(inv["company"]) is not None and db.setting("global_tax:" + inv["company"]) == "1",
            "memo": inv["memo"] or "", "ref": inv["ref"], "doc_number": inv.get("inv_number"),
            # Ed, 2026-11-30: printed invoice fields: customer ref # / PO, the office (labs Location), the installation.
            "fields": invoice_field_values(inv),
            "currency": inv.get("currency") or config.INVOICE_CURRENCY,   # QuickBooks takes it from the customer
            "lines": [{"item_id": l["qb_item_id"], "description": l["description"], "amount_cents": l["amount_cents"],
                       "service_date": l.get("service_date")} for l in lines],
            # One discount per invoice (Ed, 2026-12-02), on QuickBooks' Discount line.
            "discount": ({"percent": inv.get("discount_kind") == "pct", "value": inv["discount_value"], "amount_cents": disc}
                         if disc else None)}


def compare(inv, qb, expected=None):
    """Differences between what billing approved and what QuickBooks holds. [] = they match."""
    expected = expected or _qb_payload(inv)
    diffs = []
    if qb.get("voided"):
        return ["The invoice is voided in QuickBooks."]
    if str(qb["customer_id"]) != str(expected["customer_id"]):
        diffs.append(f"Customer is different in QuickBooks (ID {qb['customer_id']}, expected {expected['customer_id']}).")
    if str(qb.get("location_id") or "") != str(expected["location_id"]):
        diffs.append("Location (office) is different in QuickBooks.")
    if "custom_fields" in qb:
        for f in expected.get("fields") or []:
            got = qb["custom_fields"].get(str(f["id"])) or ""
            if got.strip() != f["value"][:31].strip():   # QuickBooks dropdown values can carry stray spaces
                diffs.append(f"{f['name']} is \"{got}\" in QuickBooks, expected \"{f['value'][:31]}\".")
    want = [l["amount_cents"] for l in expected["lines"]]
    got = [l["amount_cents"] for l in qb["lines"]]
    if len(want) != len(got):
        extra = [l for l in qb["lines"][len(want):]]
        diffs.append(f"QuickBooks has {len(got)} lines, billing approved {len(want)}."
                     + (" Extra: " + "; ".join(f"{l['description']} {money(l['amount_cents'])}" for l in extra) if extra else ""))
    for i, (w, g) in enumerate(zip(want, got)):
        if w != g:
            diffs.append(f"Line {i + 1} ({expected['lines'][i]['description']}) is {money(g)} in QuickBooks, approved {money(w)}.")
    for i, (w, g) in enumerate(zip(expected["lines"], qb["lines"])):
        if w.get("service_date") and "service_date" in g and g["service_date"] != w["service_date"]:
            diffs.append(f"Line {i + 1} ({w['description']}) has service date {g['service_date'] or 'empty'} in QuickBooks, "
                         f"job date {w['service_date']}.")
    want_disc = (expected.get("discount") or {}).get("amount_cents") or 0
    if "discount_cents" in qb and (qb["discount_cents"] or 0) != want_disc:
        diffs.append(f"Discount is {money(qb['discount_cents'] or 0)} in QuickBooks, approved {money(want_disc)}.")
    if inv.get("inv_number") and qb.get("doc_number") != inv["inv_number"]:
        diffs.append(f"Invoice number is {qb.get('doc_number') or 'empty'} in QuickBooks; billing gave it {inv['inv_number']}.")
    elif not qb.get("doc_number"):
        diffs.append("QuickBooks gave this invoice no invoice number (\"Custom transaction numbers\" may be on). "
                     "Type the number on the invoice in QuickBooks, then Check again.")
    elif inv.get("qb_doc_number") and inv["status"] == "confirmed" and qb["doc_number"] != inv["qb_doc_number"]:
        diffs.append(f"Invoice number is {qb['doc_number']} in QuickBooks; the job log has {inv['qb_doc_number']}.")
    want_cur = (inv.get("currency") or config.INVOICE_CURRENCY).upper()
    if qb.get("currency") and qb["currency"].upper() != want_cur:
        diffs.append(f"The invoice is in {qb['currency']} in QuickBooks, but billing priced it in {want_cur}. Check the "
                     f"customer's currency in QuickBooks and the connector, void this invoice in billing and build it again.")
    if inv.get("invoice_date") and qb.get("txn_date") and qb["txn_date"] != inv["invoice_date"]:
        diffs.append(f"Invoice date is {qb['txn_date']} in QuickBooks; billing approved {inv['invoice_date']}.")
    tax = qb.get("tax_cents") or 0
    if expected.get("taxable"):
        # QuickBooks adds the sales tax, so the total there is billing's approved total plus that tax.
        if qb["total_cents"] - tax != inv["total_cents"]:
            diffs.append(f"Total before tax is {money(qb['total_cents'] - tax)} in QuickBooks, approved {money(inv['total_cents'])}.")
    else:
        if tax:
            diffs.append(f"QuickBooks added {money(tax)} sales tax, but this office's invoices are not taxable.")
        if qb["total_cents"] != inv["total_cents"]:
            diffs.append(f"Total is {money(qb['total_cents'])} in QuickBooks, approved {money(inv['total_cents'])}.")
    return diffs


def _since():
    return (datetime.date.today() - datetime.timedelta(days=7)).isoformat()


def _send(inv, actor):
    try:
        qbo.check_realm(inv["company"])
        payload = _qb_payload(inv)
    except BLError as err:
        db.run("UPDATE invoices SET status='send_failed', note=?, updated_at=? WHERE id=?", (err.message, int(time.time()), inv["id"]))
        db.log(inv["id"], "Send failed", actor, {"error": err.message})
        return
    db.run("UPDATE invoices SET status='sending', qb_customer_id=?, updated_at=? WHERE id=?",
           (payload["customer_id"], int(time.time()), inv["id"]))
    try:
        qb = qbo.create_invoice(inv["company"], payload, request_id=f"labs-billing-{inv['ref']}")
    except BLError as err:
        # The invoice may or may not exist in QuickBooks now. Retry looks for it first.
        db.run("UPDATE invoices SET status='send_failed', note=?, updated_at=? WHERE id=?", (err.message, int(time.time()), inv["id"]))
        db.log(inv["id"], "Send failed", actor, {"error": err.message})
        return
    db.run("UPDATE invoices SET sent_at=?, qb_invoice_id=?, qb_doc_number=? WHERE id=?",
           (int(time.time()), qb["id"], qb["doc_number"], inv["id"]))
    db.log(inv["id"], "Sent to QuickBooks", actor, {"invoice": qb["doc_number"] or "no number yet"})
    if payload.get("fields_left_blank"):
        db.log(inv["id"], "Printed field left blank", actor, {
            "fields": ", ".join(payload["fields_left_blank"]),
            "why": "These are dropdown fields in QuickBooks, which only take one of their own options. Pick them in QuickBooks."})
    _verify(_inv(inv["id"]), actor, payload)


def _verify(inv, actor, payload=None):
    """Read the invoice back from QuickBooks and compare it with what was approved."""
    try:
        qb = qbo.get_invoice(inv["company"], inv["qb_invoice_id"])
    except qbo.NotFound:
        diffs = ["The invoice was not found in QuickBooks."]
        qb = None
    except BLError as err:
        db.log(inv["id"], "Read-back failed", actor, {"error": err.message})
        db.run("UPDATE invoices SET status='mismatch', check_detail=?, qb_total_cents=NULL, updated_at=? WHERE id=?",
               (json.dumps(["QuickBooks could not be read back: " + err.message + " Use Check again."]), int(time.time()), inv["id"]))
        return
    else:
        diffs = compare(inv, qb, payload)
    now = int(time.time())
    if diffs:
        db.run("UPDATE invoices SET status='mismatch', check_detail=?, qb_total_cents=?, qb_tax_cents=?, updated_at=? WHERE id=?",
               (json.dumps(diffs), qb["total_cents"] if qb else None, (qb.get("tax_cents") or 0) if qb else None, now, inv["id"]))
        db.log(inv["id"], "QuickBooks check: does not match", actor, {"differences": diffs})
        return
    # The printed number as QuickBooks has it now is the one written to the job log.
    db.run("UPDATE invoices SET status='confirmed', check_detail=NULL, qb_total_cents=?, qb_tax_cents=?, qb_doc_number=?,"
           " updated_at=? WHERE id=?", (qb["total_cents"], qb.get("tax_cents") or 0, qb["doc_number"], now, inv["id"]))
    db.log(inv["id"], "QuickBooks check: matches", actor, {"total": money(qb["total_cents"]), "invoice": qb["doc_number"],
                                                           "sales tax": money(qb["tax_cents"]) if qb.get("tax_cents") else None,
                                                           "note": ("QuickBooks added no sales tax. Check the customer's tax "
                                                                    "status in QuickBooks.") if office_taxable(inv["company"], inv["office"])
                                                           and not qb.get("tax_cents") else None})
    write_back(_inv(inv["id"]), actor)


def write_back(inv, actor):
    """Tell the job log the invoice # for each customer line. Retried until it works."""
    if inv["joblog_done"] or inv["status"] != "confirmed":
        return
    rows = sorted({l["row_id"] for l in _stored_lines(inv["id"])})
    old = db.setting(f"renumber_from:{inv['id']}")
    if old and old != inv["qb_doc_number"]:
        # The number was changed after it went to the job log (Ed, 2026-12-02): change it there too.
        try:
            if inv.get("parent_id"):
                joblog.remove_supplemental(rows, old, f"Invoice number changed to {inv['qb_doc_number']}", actor or "billing")
                joblog.add_supplemental(rows, inv["qb_doc_number"], inv["qb_invoice_id"], actor or "billing")
            else:
                joblog.renumber(rows, old, inv["qb_doc_number"], inv["qb_invoice_id"], actor or "billing")
        except BLError as err:
            db.run("UPDATE invoices SET joblog_error=? WHERE id=?", (err.message, inv["id"]))
            return
        db.run("DELETE FROM settings WHERE key=?", (f"renumber_from:{inv['id']}",))
        db.run("UPDATE invoices SET joblog_done=1, joblog_error=NULL WHERE id=?", (inv["id"],))
        db.log(inv["id"], "Invoice # changed in the job log", actor, {"from": old, "to": inv["qb_doc_number"]})
        return
    if old:
        db.run("DELETE FROM settings WHERE key=?", (f"renumber_from:{inv['id']}",))
    try:
        if inv.get("parent_id"):
            joblog.add_supplemental(rows, inv["qb_doc_number"], inv["qb_invoice_id"], actor or "billing")
        else:
            joblog.mark_invoiced(rows, inv["qb_doc_number"], inv["qb_invoice_id"], actor or "billing")
    except BLError as err:
        db.run("UPDATE invoices SET joblog_error=? WHERE id=?", (err.message, inv["id"]))
        return
    db.run("UPDATE invoices SET joblog_done=1, joblog_error=NULL WHERE id=?", (inv["id"],))
    db.log(inv["id"], "Invoice # written to the job log", actor, {"invoice": inv["qb_doc_number"]})


def retry(user, inv_id):
    inv = _act(user, inv_id, "retry")
    if inv["qb_invoice_id"]:
        _verify(inv, user.name)
        return detail(user, inv["id"])
    try:
        found = qbo.find_by_ref(inv["company"], inv["ref"], _since())
    except BLError as err:
        raise BLError("QuickBooks still can't be reached, so billing can't check whether the invoice was made. " + err.message)
    if found:
        db.run("UPDATE invoices SET status='sending', sent_at=?, qb_invoice_id=?, qb_doc_number=? WHERE id=?",
               (int(time.time()), found["id"], found["doc_number"], inv["id"]))
        db.log(inv["id"], "Found in QuickBooks after the failed send (no duplicate made)", user.name,
               {"invoice": found["doc_number"]})
        _verify(_inv(inv["id"]), user.name)
    else:
        _send(inv, user.name)
    return detail(user, inv["id"])


def recheck(user, inv_id):
    inv = _act(user, inv_id, "recheck")
    _verify(inv, user.name)
    return detail(user, inv["id"])


def void(user, inv_id, reason):
    inv = _act(user, inv_id, "void")
    reason = (reason or "").strip()[:300]
    if not reason:
        raise BLError("Give a reason for voiding.")
    if inv["qb_invoice_id"]:
        try:
            qb = qbo.get_invoice(inv["company"], inv["qb_invoice_id"])
            if not qb["voided"]:
                qbo.void_invoice(inv["company"], inv["qb_invoice_id"])
        except qbo.NotFound:
            pass   # deleted in QuickBooks already
    rows = sorted({l["row_id"] for l in _stored_lines(inv["id"])})
    if inv["joblog_done"] and inv.get("parent_id"):
        joblog.remove_supplemental(rows, inv["qb_doc_number"], f"Invoice {inv['qb_doc_number']} voided: {reason}", user.name)
    elif inv["joblog_done"]:
        for rid in rows:
            joblog.clear_invoice(rid, f"Invoice {inv['qb_doc_number']} voided: {reason}", user.name)
    now = int(time.time())
    with db.transaction():
        db.run("UPDATE invoices SET status='voided', void_reason=?, updated_at=? WHERE id=?", (reason, now, inv["id"]))
        db.run("UPDATE qb_changes SET resolved_by=?, resolved_at=?, resolution=? WHERE invoice_id=? AND resolved_at IS NULL",
               (user.name, now, "Invoice voided", inv["id"]))
        db.log(inv["id"], "Voided", user.name, {"reason": reason})
    return detail(user, inv["id"])


# Job numbers: W26A001 (until 2026-12-02) and 26-W-A001 (Ed, 2026-12-02: YY-office-letter+3 digits).
JOB_NUMBER = re.compile(r"\b(?:[A-Z]\d{2}[A-Z]\d{3}|\d{2}-[A-Z]-[A-Z]\d{3})\b")
_custom_jobs = {"at": 0, "numbers": set()}


def custom_job_numbers():
    """Job numbers that don't follow OYYNNNN (custom job numbers in the job log, 2026-12-02), known from billed lines
    and the Ready to bill list. Cached 10 minutes."""
    if time.time() - _custom_jobs["at"] > 600:
        found = {r["job_number"] for r in db.rows("SELECT DISTINCT job_number FROM invoice_lines")}
        try:
            found |= {j["job_number"] for j in joblog.ready_jobs()}
        except Exception:
            pass
        _custom_jobs.update(at=time.time(), numbers={n for n in found if n and not JOB_NUMBER.fullmatch(n)})
    return _custom_jobs["numbers"]


def jobs_mentioned(text):
    """Job numbers in a line of text: standard ones by their form, custom ones when billing knows them."""
    text = text or ""
    found = set(JOB_NUMBER.findall(text))
    for n in custom_job_numbers():
        # A dot inside a number belongs to it (65656.1, Ed 2026-12-03): 65656 is not found in "65656.1",
        # but a full stop after a number ("job 65656.") still ends it.
        if re.search(r"(?<![A-Za-z0-9.\-])" + re.escape(n) + r"(?![A-Za-z0-9\-]|\.[A-Za-z0-9])", text):
            found.add(n)
    return found


# ---------------------------------------------------------------- changing an invoice already in QuickBooks

def _paid_cents(inv):
    """What the customer has paid on the invoice in QuickBooks so far."""
    qb = qbo.get_invoice(inv["company"], inv["qb_invoice_id"])
    return max(0, qb["total_cents"] - qb.get("balance_cents", qb["total_cents"]))


def _update_qb(inv, actor, what, detail_, memo=False, restore=None):
    """Send the invoice as billing now holds it to the same QuickBooks invoice, then read it back.
    restore() puts billing's copy back as it was if QuickBooks refuses the change."""
    try:
        qbo.check_realm(inv["company"])
        payload = _qb_payload(inv)
        payload["memo"] = inv.get("memo") or ""
        qbo.update_invoice(inv["company"], inv["qb_invoice_id"], payload, memo=memo)
    except BLError as err:
        if restore:
            restore()
        db.log(inv["id"], what + " failed", actor, {"error": err.message})
        raise BLError("QuickBooks did not take the change, so nothing was changed: " + err.message)
    db.log(inv["id"], what, actor, detail_)
    _verify(_inv(inv["id"]), actor, payload)


def _split_number(base, company):
    """INV-W-AA012 -> INV-W-AA012.1 (then .2 ...): the next suffix not used in billing (Ed, 2026-12-05)."""
    used = {(r["inv_number"] or r["qb_doc_number"] or "").upper() for r in db.rows(
        "SELECT inv_number, qb_doc_number FROM invoices WHERE company=? AND (UPPER(COALESCE(inv_number,'')) LIKE ?"
        " OR UPPER(COALESCE(qb_doc_number,'')) LIKE ?)", (company, base.upper() + ".%", base.upper() + ".%"))}
    n = 1
    while f"{base}.{n}".upper() in used:
        n += 1
    return f"{base}.{n}"


def _pct_value(value):
    try:
        pct = round(float(str(value).replace("%", "").strip()), 4)
    except ValueError:
        raise BLError("Enter each share as a %, for example 50.")
    if not 0 < pct < 100:
        raise BLError("Each share must be more than 0% and less than 100%.")
    return pct


def split_invoice(user, inv_id, body):
    """Split an invoice in QuickBooks between billing parties (Ed, 2026-12-05): a batch invoice the customer asks to
    have billed 50% to party A and 50% to party B. Every line is split by the same %. Party A (this invoice) keeps
    its number with every line cut to its share; each other party gets a new invoice INV-...-AA012.1, .2 with the
    same lines at its share, at the same prices. An odd cent stays with party A. Accounting does it, no approval."""
    inv = _act(user, inv_id, "split")
    parties = body.get("parties") or []
    if not isinstance(parties, list) or not parties:
        raise BLError("Add the billing party to split with.")
    picked, seen = [], set()
    for p in parties:
        try:
            rid = int(p.get("register_id"))
        except (TypeError, ValueError, AttributeError):
            raise BLError("Pick each billing party from the customer list.")
        if rid in seen:
            raise BLError("Each billing party can only be picked once.")
        seen.add(rid)
        pct = _pct_value(p.get("pct"))
        file = connector.qb_customer(rid, inv["company"])          # raises when not set up in this QuickBooks company
        name = connector.name(rid) or file.get("display_name") or "Customer"
        cur = connector.currency(rid, inv["company"])
        if cur != (inv.get("currency") or config.INVOICE_CURRENCY):
            raise BLError(f"{name} is billed in {cur}, but this invoice is in {inv.get('currency') or config.INVOICE_CURRENCY}. "
                          "A split invoice must be in the same currency.")
        picked.append({"register_id": rid, "name": name, "pct": pct})
    keep = round(100 - sum(p["pct"] for p in picked), 4)
    if keep <= 0:
        raise BLError(f"The shares add up to {100 - keep:g}%. Leave some share for {inv['customer_name']} (this invoice).")
    if _paid_cents(inv):
        raise BLError("Part of this invoice is already paid in QuickBooks, so it can't be split.")
    base = inv.get("qb_doc_number") or inv.get("inv_number")
    if not base:
        raise BLError("This invoice has no number yet.")
    lines = _stored_lines(inv["id"])
    # Each other party's amount per line, rounded to the cent; party A keeps the rest (and so any odd cent).
    shares = []
    for p in picked:
        shares.append([int(l["amount_cents"] * int(round(p["pct"] * 10000)) // 1000000) for l in lines])
    kept = [l["amount_cents"] - sum(s[i] for s in shares) for i, l in enumerate(lines)]
    if any(a <= 0 for a in kept) or any(a <= 0 for s in shares for a in s):
        raise BLError("A line is too small to split that way (a share would be 0.00).")
    dkind, dval = inv.get("discount_kind"), inv.get("discount_value")
    dshares, dkept = [None] * len(picked), dval
    if dkind == "amt" and dval:
        dshares = [int(int(dval) * int(round(p["pct"] * 10000)) // 1000000) for p in picked]
        dkept = int(dval) - sum(dshares)
    elif dkind == "pct":
        dshares = [dval] * len(picked)
    numbers = []
    for p in picked:
        n = _split_number(base, inv["company"])
        while n in numbers:
            n = n.rsplit(".", 1)[0] + "." + str(int(n.rsplit(".", 1)[1]) + 1)
        numbers.append(check_number(inv, n))
    label = "/".join(f"{x:g}" for x in [keep] + [p["pct"] for p in picked])
    note = f"Split {label} with " + ", ".join(f"{n} ({p['name']})" for n, p in zip(numbers, picked)) + "."

    # 1) Party A: the same QuickBooks invoice, every line cut to its share.
    old_lines = [dict(l) for l in lines]
    old = {k: inv.get(k) for k in ("memo", "total_cents", "discount_value", "split_pct")}
    a_lines = []
    for l, amt in zip(lines, kept):
        a = dict(l)
        a["amount_cents"] = amt
        a["share_pct"] = round(l["share_pct"] * keep / 100, 4)
        a_lines.append(a)
    memo = ((inv.get("memo") or "") + "\n" + note).strip()

    def restore():
        _save_lines(inv["id"], old_lines)
        db.run("UPDATE invoices SET memo=?, total_cents=?, discount_value=?, split_pct=? WHERE id=?",
               (old["memo"], old["total_cents"], old["discount_value"], old["split_pct"], inv["id"]))
    with db.transaction():
        _save_lines(inv["id"], a_lines)
        db.run("UPDATE invoices SET memo=?, discount_value=?, updated_at=? WHERE id=?", (memo, dkept, int(time.time()), inv["id"]))
        db.run("UPDATE invoices SET total_cents=? WHERE id=?", (_total(_inv(inv["id"]), a_lines), inv["id"]))
    _update_qb(_inv(inv["id"]), user.name, "Split: this invoice cut to its share in QuickBooks",
               {"share": f"{keep:g}%", "was": money(old["total_cents"], inv.get("currency")),
                "now": money(_inv(inv["id"])["total_cents"], inv.get("currency")), "split with": ", ".join(numbers)},
               memo=True, restore=restore)

    # 2) Each other party: a new invoice with the same lines at its share, sent straight to QuickBooks.
    made = []
    now = int(time.time())
    for p, amounts, dshare, number in zip(picked, shares, dshares, numbers):
        b_lines = []
        for l, amt in zip(lines, amounts):
            b = dict(l)
            b["amount_cents"] = amt
            b["share_pct"] = round(l["share_pct"] * p["pct"] / 100, 4)
            b_lines.append(b)
        b_memo = "\n".join(x for x in (inv.get("memo") or "").split("\n") if not x.startswith("Split ")).strip()
        b_memo = (b_memo + f"\nSplit {label}: {p['pct']:g}% share of invoice {base} ({inv['customer_name']}).").strip()
        with db.transaction():
            bid = db.insert(
                "INSERT INTO invoices (company, office, register_id, customer_name, status, total_cents, customer_ref, memo,"
                " note, built_by, built_at, updated_at, parent_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (inv["company"], inv["office"], p["register_id"], p["name"], "approved", 0, inv.get("customer_ref"), b_memo,
                 None, user.name, now, now, inv["id"]))
            db.run("UPDATE invoices SET ref=?, currency=?, location_id=?, location_name=?, installation=?, split_pct=?,"
                   " inv_number=?, invoice_date=?, discount_kind=?, discount_value=?, approved_by=?, approved_at=? WHERE id=?",
                   (f"LB{bid:06d}", inv.get("currency"), inv.get("location_id"), inv.get("location_name"),
                    inv.get("installation"), p["pct"], number, inv.get("invoice_date"), dkind if dshare else None, dshare,
                    user.name, now, bid))
            _save_lines(bid, b_lines)
            db.run("UPDATE invoices SET total_cents=? WHERE id=?", (_total(_inv(bid), b_lines), bid))
            db.log(bid, "Split from invoice " + base, user.name, {"share": f"{p['pct']:g}%", "invoice number": number,
                                                                 "total": money(_inv(bid)["total_cents"], inv.get("currency"))})
        _send(_inv(bid), user.name)
        made.append(bid)
    db.log(inv["id"], "Split invoice made", user.name, {"invoices": ", ".join(numbers)})
    return detail(user, inv["id"])


def _memo_with_ref(memo, ref):
    """The invoice message keeps its 'Customer ref # / PO' line in step with the field."""
    kept = [l for l in (memo or "").split("\n") if not l.startswith("Customer ref # / PO:")]
    return "\n".join(kept + ([f"Customer ref # / PO: {ref}"] if ref else []))


def change_sent(user, inv_id, body):
    """Accounting Manager or Admin changes the invoice date, customer ref # / PO, installation or (labs-sg) country of
    an invoice already in QuickBooks. It is saved straight to QuickBooks (Ed, 2026-12-02), with a reason."""
    inv = _act(user, inv_id, "change_sent")
    reason = str(body.get("reason") or "").strip()[:300]
    if not reason:
        raise BLError("Say why the invoice is being changed.")
    new, shown = {}, []
    if "invoice_date" in body:
        text = str(body.get("invoice_date") or "").strip()
        try:
            day = datetime.date.fromisoformat(text).isoformat()
        except ValueError:
            raise BLError("Enter the invoice date like 25 Nov 2026.")
        if day != inv.get("invoice_date"):
            new["invoice_date"] = day
            shown.append(f"invoice date {inv.get('invoice_date') or '-'} → {day}")
    if "customer_ref" in body:
        ref = str(body.get("customer_ref") or "").strip()[:200] or None
        if ref != (inv.get("customer_ref") or None):
            new["customer_ref"] = ref
            new["memo"] = _memo_with_ref(inv.get("memo"), ref)
            shown.append(f"customer ref # / PO \"{inv.get('customer_ref') or ''}\" → \"{ref or ''}\"")
    if "installation" in body:
        text = str(body.get("installation") or "").strip()[:200] or None
        if text != (inv.get("installation") or None):
            new["installation"] = text
            shown.append(f"installation \"{inv.get('installation') or ''}\" → \"{text or ''}\"")
    if "location_id" in body and country_location(inv["company"]):
        loc_id = str(body.get("location_id") or "")
        if loc_id != str(inv.get("location_id") or ""):
            loc = next((l for l in qbo.locations(inv["company"]) if l["id"] == loc_id), None)
            if not loc:
                raise BLError("Pick a country from the list.")
            new["location_id"], new["location_name"] = loc["id"], loc["name"]
            shown.append(f"country {inv.get('location_name') or '-'} → {loc['name']}")
    renumber_key = f"renumber_from:{inv['id']}"
    pending = db.setting(renumber_key)
    if "doc_number" in body:
        text = str(body.get("doc_number") or "").strip()
        current = inv.get("qb_doc_number") or inv.get("inv_number") or ""
        if text and text != current:
            if text.upper() != current.upper():
                check_number(inv, text)
            new["inv_number"] = new["qb_doc_number"] = text
            shown.append(f"invoice number {current or '-'} → {text}")
            if inv["joblog_done"] or pending:
                # The job log has the old number: change it there after QuickBooks takes the new one.
                new["joblog_done"] = 0
        elif not text and "doc_number" in body and current:
            raise BLError("The invoice number can't be empty.")
    if not new:
        raise BLError("Nothing was changed.")
    old = {k: inv.get(k) for k in new}
    sets = ", ".join(f"{k}=?" for k in new)

    def restore():
        db.run(f"UPDATE invoices SET {sets} WHERE id=?", (*old.values(), inv["id"]))
        if "joblog_done" in new and not pending:
            db.run("DELETE FROM settings WHERE key=?", (renumber_key,))
    if "joblog_done" in new and not pending:
        db.set_setting(renumber_key, inv.get("qb_doc_number") or inv.get("inv_number"))
    db.run(f"UPDATE invoices SET {sets}, updated_at=? WHERE id=?", (*new.values(), int(time.time()), inv["id"]))
    _update_qb(_inv(inv["id"]), user.name, "Changed in QuickBooks from billing",
               {"changes": shown, "reason": reason}, memo="memo" in new, restore=restore)
    fresh = _inv(inv["id"])
    if "customer_ref" in new and fresh.get("po_hold_at") and fresh["status"] in ("confirmed", "mismatch"):
        _release_po(fresh["id"], user.name, "P.O. changed")
    return detail(user, inv["id"])


def hold_po(user, inv_id, note=None):
    """Hold for PO (Ed, 2026-12-03): the invoice is in QuickBooks but waits for the customer's revised P.O."""
    inv = _inv(inv_id)
    user.require(*ACCOUNTS)
    user.require_office(inv["office"])
    if not allowed(user, inv)["po_hold"]:
        raise BLError("Only an invoice that is in QuickBooks, and not already on hold, can be put on Hold for PO.",
                      code="forbidden", status=403)
    note = str(note or "").strip()[:300] or None
    with db.transaction():
        db.run("UPDATE invoices SET po_hold_at=?, po_hold_by=?, po_hold_note=?, updated_at=? WHERE id=?",
               (int(time.time()), user.name, note, int(time.time()), inv["id"]))
        db.log(inv["id"], "Hold for PO", user.name, {"note": note})
    return detail(user, inv["id"])


def _release_po(inv_id, actor, why):
    with db.transaction():
        db.run("UPDATE invoices SET po_hold_at=NULL, po_hold_by=NULL, po_hold_note=NULL, updated_at=? WHERE id=?",
               (int(time.time()), inv_id))
        db.log(inv_id, "Hold for PO released", actor, {"why": why})


def release_po(user, inv_id):
    inv = _inv(inv_id)
    user.require(*ACCOUNTS)
    user.require_office(inv["office"])
    if not allowed(user, inv)["po_release"]:
        raise BLError("This invoice is not on Hold for PO.", code="forbidden", status=403)
    _release_po(inv["id"], user.name, "Released by hand")
    return detail(user, inv["id"])


def _corr(inv):
    return json.loads(inv.get("corr_data") or "null")


def _save_corr(inv_id, state, data):
    db.run("UPDATE invoices SET corr_state=?, corr_data=?, updated_at=? WHERE id=?",
           (state, json.dumps(data) if data is not None else None, int(time.time()), inv_id))


def start_correction(user, inv_id):
    """Accounting starts a correction of the lines, amounts or discount of an invoice in QuickBooks. Nothing changes
    in QuickBooks until an Accounting Manager or Admin approves it (Ed, 2026-12-02)."""
    inv = _act(user, inv_id, "correct")
    paid = _paid_cents(inv)
    lines = [{k: l.get(k) for k in ("position", "job_number", "row_id", "kind", "cost_id", "description", "qb_item_id",
                                    "qb_item_name", "full_cents", "share_pct", "amount_cents", "service_date", "detail")}
             for l in _stored_lines(inv["id"])]
    data = {"lines": lines, "discount_kind": inv.get("discount_kind"), "discount_value": inv.get("discount_value"),
            "was_total_cents": inv["total_cents"], "paid_cents": paid, "started_by": user.name, "reason": None}
    with db.transaction():
        _save_corr(inv["id"], "editing", data)
        db.log(inv["id"], "Correction started", user.name,
               {"note": f"{money(paid, inv.get('currency'))} is paid, so the total can't change." if paid else None})
    return detail(user, inv["id"])


def correction_line(user, inv_id, position, body):
    inv = _act(user, inv_id, "corr_edit")
    data = _corr(inv)
    line = next((l for l in data["lines"] if l["position"] == int(position)), None)
    if not line:
        raise BLError("Line not found. Refresh the page.")
    prefix = line["job_number"] + " "
    text = str(body.get("description") or "").strip()
    text = (text[len(prefix):] if text.startswith(prefix) else text).strip()[:200]
    if not text:
        raise BLError("The description can't be empty.")
    item = next((i for i in qbo.items(inv["company"]) if i["id"] == str(body.get("qb_item_id") or line["qb_item_id"] or "")), None)
    if not item:
        raise BLError("Pick the QuickBooks product/service.")
    amount = prices.rate_cents(body.get("amount"))
    if amount <= 0:
        raise BLError("The amount must be more than 0.")
    line.update({"description": prefix + text, "qb_item_id": item["id"], "qb_item_name": item["name"], "amount_cents": amount})
    _save_corr(inv["id"], "editing", data)
    return detail(user, inv["id"])


def correction_discount(user, inv_id, kind, value):
    inv = _act(user, inv_id, "corr_edit")
    data = _corr(inv)
    sub = sum(l["amount_cents"] for l in data["lines"])
    data["discount_kind"], data["discount_value"], _ = _parse_discount(kind, value, sub, inv.get("currency"), inv["company"])
    _save_corr(inv["id"], "editing", data)
    return detail(user, inv["id"])


def _corr_changes(inv, data):
    """What the correction changes, in words. [] = nothing."""
    cur = inv.get("currency")
    old = {l["position"]: l for l in _stored_lines(inv["id"])}
    out = []
    for l in data["lines"]:
        o = old.get(l["position"])
        if not o:
            continue
        if o["description"] != l["description"]:
            out.append(f"\"{o['description']}\" → \"{l['description']}\"")
        if str(o["qb_item_id"]) != str(l["qb_item_id"]):
            out.append(f"{l['job_number']} product/service {o['qb_item_name']} → {l['qb_item_name']}")
        if o["amount_cents"] != l["amount_cents"]:
            out.append(f"{l['description']}: {money(o['amount_cents'], cur)} → {money(l['amount_cents'], cur)}")
    before = discount_cents(inv, sum(o["amount_cents"] for o in old.values()))
    after = discount_cents(data, sum(l["amount_cents"] for l in data["lines"]))
    if (inv.get("discount_kind"), inv.get("discount_value")) != (data.get("discount_kind"), data.get("discount_value")):
        out.append(f"discount {money(before, cur)} → {money(after, cur)}")
    return out


def _corr_total(data):
    sub = sum(l["amount_cents"] for l in data["lines"])
    return sub - discount_cents(data, sub)


def _check_paid(inv, data):
    """Once a payment is applied, the total is locked (Ed, 2026-12-02)."""
    paid = _paid_cents(inv)
    if paid and _corr_total(data) != inv["total_cents"]:
        raise BLError(f"{money(paid, inv.get('currency'))} is already paid on this invoice, so its total can't change. "
                      "Change only descriptions or products/services, or keep the total the same.", code="paid")


def submit_correction(user, inv_id, reason):
    inv = _act(user, inv_id, "corr_edit")
    data = _corr(inv)
    reason = str(reason or "").strip()[:300]
    if not reason:
        raise BLError("Say why the invoice is being corrected.")
    changes = _corr_changes(inv, data)
    if not changes:
        raise BLError("Nothing was changed yet.")
    _check_paid(inv, data)
    data.update(reason=reason, submitted_by=user.name)
    with db.transaction():
        _save_corr(inv["id"], "submitted", data)
        db.log(inv["id"], "Correction submitted for approval", user.name,
               {"changes": changes, "new total": money(_corr_total(data), inv.get("currency")), "reason": reason})
    return detail(user, inv["id"])


def send_back_correction(user, inv_id, note):
    inv = _act(user, inv_id, "corr_send_back")
    note = (note or "").strip()[:500]
    if not note:
        raise BLError("Say what needs changing.")
    with db.transaction():
        _save_corr(inv["id"], "editing", _corr(inv))
        db.log(inv["id"], "Correction sent back", user.name, {"note": note})
    return detail(user, inv["id"])


def cancel_correction(user, inv_id):
    inv = _act(user, inv_id, "corr_cancel")
    with db.transaction():
        _save_corr(inv["id"], None, None)
        db.log(inv["id"], "Correction cancelled", user.name)
    return detail(user, inv["id"])


def approve_correction(user, inv_id):
    """Apply the correction and send it to the same invoice in QuickBooks, then read it back."""
    inv = _act(user, inv_id, "corr_approve")
    data = _corr(inv)
    changes = _corr_changes(inv, data)
    _check_paid(inv, data)
    old_lines = _stored_lines(inv["id"])
    old = (inv.get("discount_kind"), inv.get("discount_value"), inv["total_cents"])
    total = _corr_total(data)

    def restore():
        _save_lines(inv["id"], old_lines)
        db.run("UPDATE invoices SET discount_kind=?, discount_value=?, total_cents=? WHERE id=?", (*old, inv["id"]))
    _save_lines(inv["id"], sorted(data["lines"], key=lambda l: l["position"]))
    db.run("UPDATE invoices SET discount_kind=?, discount_value=?, total_cents=?, updated_at=? WHERE id=?",
           (data.get("discount_kind"), data.get("discount_value"), total, int(time.time()), inv["id"]))
    _update_qb(_inv(inv["id"]), user.name, "Correction approved and sent to QuickBooks",
               {"changes": changes, "total": f"{money(old[2], inv.get('currency'))} → {money(total, inv.get('currency'))}",
                "reason": data.get("reason"), "prepared by": data.get("submitted_by") or data.get("started_by")},
               restore=restore)
    _save_corr(inv["id"], None, None)
    return detail(user, inv["id"])


def invoice_pdf(user, inv_id):
    """Billing's own printable invoice, read live from QuickBooks and drawn without Ship to (Ed, 2026-12-03).
    Returns (file name, PDF bytes)."""
    from . import pdf
    inv = _inv(inv_id)
    user.require(MANAGER, *ACCOUNTS)
    user.require_office(inv["office"])
    if inv.get("po_hold_at") and inv.get("qb_invoice_id") and inv["status"] not in ("voided", "cancelled"):
        raise BLError("This invoice is on Hold for PO. Change the P.O. or release the hold before printing it.")
    if not inv.get("qb_invoice_id") or inv["status"] in ("voided", "cancelled", "sending"):
        raise BLError("This invoice is not in QuickBooks yet. It can be printed once it is approved and sent.")
    try:
        data = qbo.print_data(inv["company"], inv["qb_invoice_id"])
    except qbo.NotFound:
        raise BLError("QuickBooks no longer has this invoice.")
    # "Invoice INV-W-AA001.pdf" (Ed, 2026-12-03)
    name = "Invoice " + re.sub(r"[^A-Za-z0-9._-]", "_", data.get("doc_number") or inv.get("qb_doc_number") or str(inv_id))
    from . import admin
    bank = admin.default_bank(inv["company"])
    data["bank"] = [(label, bank[k]) for k, label in admin.BANK_FIELDS if bank and bank.get(k)]
    data["payment_info"] = "" if bank else (db.setting("payment_info:" + inv["company"]) or "")
    return name + ".pdf", pdf.render(data)
