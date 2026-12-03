"""Reports: unbilled work by office, billed in a month, and unpaid invoices by age.

Each report only covers the offices the person can see. More can be added here later."""
import datetime

from . import billing, config, db, qbo
from .auth import ACCOUNTS, MANAGER, BLError

AGES = ["Not due yet", "1-30 days late", "31-60 days late", "61-90 days late", "Over 90 days late"]


def _office_name(code):
    found = db.row("SELECT name FROM offices WHERE code=?", (code,))
    return found["name"] if found else code


def unbilled(user):
    """Ready to bill work that has no confirmed invoice yet, per office."""
    rows = billing.queue(user)
    out = {}
    for r in rows:
        o = out.setdefault(r["office"], {"office": r["office"], "office_name": _office_name(r["office"]), "jobs": set(),
                                         "shares": 0, "priced": {}, "unpriced": 0, "on_invoice": 0, "oldest": None})
        o["jobs"].add(r["job_number"])
        o["shares"] += 1
        if r["amount_cents"] is None:
            o["unpriced"] += 1
        else:   # amounts per currency, never added across currencies
            cur = (r.get("price") or {}).get("currency") or config.INVOICE_CURRENCY
            o["priced"][cur] = o["priced"].get(cur, 0) + r["amount_cents"]
        if r["invoice"]:
            o["on_invoice"] += 1
        if r["job_date"] and (not o["oldest"] or r["job_date"] < o["oldest"]):
            o["oldest"] = r["job_date"]
    result = []
    for o in sorted(out.values(), key=lambda x: x["office"]):
        o["jobs"] = len(o["jobs"])
        result.append(o)
    return result


def billed(user, month=""):
    """Invoices confirmed in QuickBooks with an invoice date in the month, per office, company and currency."""
    month = month or billing.today_local().strftime("%Y-%m")
    try:
        start = datetime.date.fromisoformat(month + "-01")
    except ValueError:
        raise BLError("Pick a month as YYYY-MM.")
    end = (start + datetime.timedelta(days=32)).replace(day=1)
    offices = user.visible_offices()
    if not offices:
        return {"month": month, "rows": [], "invoices": []}
    found = db.rows("SELECT id, ref, inv_number, qb_doc_number, office, company, customer_name, invoice_date, total_cents,"
                    " qb_tax_cents, qb_total_cents, parent_id, currency FROM invoices WHERE status='confirmed' AND office IN ("
                    + ",".join("?" * len(offices)) + ") AND invoice_date>=? AND invoice_date<? ORDER BY invoice_date, id",
                    list(offices) + [start.isoformat(), end.isoformat()])
    groups = {}
    for f in found:
        f["currency"] = f["currency"] or config.INVOICE_CURRENCY
        g = groups.setdefault((f["office"], f["company"], f["currency"]),
                              {"office": f["office"], "office_name": _office_name(f["office"]), "company": f["company"],
                               "currency": f["currency"], "invoices": 0, "before_tax_cents": 0, "tax_cents": 0,
                               "total_cents": 0})
        g["invoices"] += 1
        g["before_tax_cents"] += f["total_cents"]
        g["tax_cents"] += f["qb_tax_cents"] or 0
        g["total_cents"] += f["qb_total_cents"] if f["qb_total_cents"] is not None else f["total_cents"]
    return {"month": month, "rows": [groups[k] for k in sorted(groups)], "invoices": found}


def _age(due, today):
    late = (today - datetime.date.fromisoformat(due)).days if due else 0
    if late <= 0:
        return AGES[0]
    return AGES[1] if late <= 30 else AGES[2] if late <= 60 else AGES[3] if late <= 90 else AGES[4]


def unpaid(user):
    """Billing's invoices that still have a balance in QuickBooks, by how late they are."""
    user.require(*ACCOUNTS)
    offices = user.visible_offices()
    today = billing.today_local()
    invoices, problems = [], []
    for company in config.COMPANIES:
        mine = {str(r["qb_invoice_id"]): r for r in db.rows(
            "SELECT id, ref, inv_number, qb_doc_number, office, company, customer_name, invoice_date, qb_invoice_id, currency"
            " FROM invoices WHERE company=? AND status IN ('confirmed', 'mismatch') AND qb_invoice_id IS NOT NULL", (company,))
            if r["office"] in offices}
        if not mine or not qbo.connected(company):
            continue
        try:
            open_ = qbo.open_balances(company)
        except BLError as err:
            problems.append(f"{company}: {err.message}")
            continue
        for b in open_:
            inv = mine.get(str(b["id"]))
            if inv:
                invoices.append({**inv, "currency": inv["currency"] or config.INVOICE_CURRENCY,
                                 "balance_cents": b["balance_cents"], "due_date": b["due_date"],
                                 "office_name": _office_name(inv["office"]), "age": _age(b["due_date"], today)})
    invoices.sort(key=lambda x: (x["due_date"] or "", x["id"]))
    totals = {}   # per currency: {age: cents}
    for i in invoices:
        t = totals.setdefault(i["currency"], {a: 0 for a in AGES})
        t[i["age"]] += i["balance_cents"]
    if not totals:
        totals[config.INVOICE_CURRENCY] = {a: 0 for a in AGES}
    return {"ages": AGES, "totals": totals, "invoices": invoices, "problems": problems,
            "total_cents": {c: sum(t.values()) for c, t in totals.items()}}


def all_reports(user, month=""):
    user.require(MANAGER, *ACCOUNTS)
    out = {"unbilled": unbilled(user), "billed": billed(user, month)}
    if user.has(*ACCOUNTS):
        out["unpaid"] = unpaid(user)
    return out
