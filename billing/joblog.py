"""The job log: Ready to bill jobs, changing a job's QuickBooks company, and writing invoice #s back.

"live": HTTPS calls to the hosted job log with billing's app identity ("Billing" role).
"fake": built-in sample jobs, for desktop testing.

A job as billing sees it:
{job_number, office, company, description, scope_id, scope, job_date,
 customers: [{row_id, register_id, customer_name, customer_ref, billing_instructions, share_pct, qb_invoice, qb_invoice_id}],
 costs: [{id, cost_type, description, amount_cents, payer}]}   payer = "split" or a customer row_id
"""
import json
import threading
import time

from . import config, db, services
from .auth import BLError

_cache = {"at": 0, "jobs": None}
_cache_lock = threading.Lock()


def _live(method, path, body=None):
    status, data = services.call("job log", config.JOBLOG_URL, config.JOBLOG_SCOPE, method, path, body)
    if status >= 400:
        raise BLError((data or {}).get("error") or f"The job log refused the request (HTTP {status}).",
                      code="joblog", status=409 if status == 409 else 400)
    return data


def _normalise(job):
    customers = job.get("customers") or []
    for c in customers:
        if c.get("share_pct") is None and len(customers) == 1:
            c["share_pct"] = 100.0
    return job


def ready_jobs(force=False):
    """Every Ready to bill job (all offices). Cached for a few seconds."""
    with _cache_lock:
        if not force and _cache["jobs"] is not None and time.time() - _cache["at"] < config.REFRESH_SECONDS:
            return _cache["jobs"]
        if config.JOBLOG_MODE == "live":
            found = _live("GET", "/api/svc/billing/ready")
        else:
            found = [j for j in (json.loads(r["data"]) for r in db.rows("SELECT data FROM fake_jobs ORDER BY job_number"))
                     if j["status"] == "Ready to bill"]
        found = [_normalise(j) for j in found]
        _cache.update(at=time.time(), jobs=found)
        return found


def ready_age():
    """Seconds since the Ready to bill list was fetched, or None if it isn't cached."""
    with _cache_lock:
        return None if _cache["jobs"] is None else time.time() - _cache["at"]


def forget():
    with _cache_lock:
        _cache["jobs"] = None


def job(number, force=False):
    return next((j for j in ready_jobs(force) if j["job_number"] == number), None)


def reports(number):
    """PDF reports uploaded on a job (COA / Inspection / Other), each with a fresh read-only link to Azure storage
    (valid ~10 min). Billing never downloads the file: the browser opens the link (Ed, 2026-12-04)."""
    if config.JOBLOG_MODE == "live":
        import urllib.parse
        found = _live("GET", "/api/svc/billing/reports?job=" + urllib.parse.quote(number, safe="")) or []
        found = found.get("reports", []) if isinstance(found, dict) else found
    else:
        j = _fake(number) or {}
        found = [dict(r, url=f"/sample-report.pdf?r={r.get('id')}") for r in j.get("reports") or []]
    out = []
    for r in found:
        url = str(r.get("url") or "")
        if not (url.startswith("https://") or (config.JOBLOG_MODE != "live" and url.startswith("/sample-report.pdf"))):
            url = ""
        out.append({"id": r.get("id"), "name": r.get("name") or "", "type": r.get("type") or "", "url": url,
                    "uploaded_at": r.get("uploaded_at")})
    return out


def set_company(number, company, actor):
    forget()
    if config.JOBLOG_MODE == "live":
        return _live("POST", "/api/svc/billing/entity", {"job_number": number, "billing_entity": company, "actor": actor})
    data = _fake(number)
    if any(c.get("qb_invoice") for c in data["customers"]):
        raise BLError("This job already has an invoice #, so its company is locked.")
    data["company"] = company
    _fake_save(data)
    return {"ok": True}


def mark_invoiced(row_ids, invoice_number, qb_invoice_id, actor):
    forget()
    if config.JOBLOG_MODE == "live":
        return _live("POST", "/api/svc/billing/invoiced", {"row_ids": row_ids, "invoice_number": invoice_number,
                                                          "qb_invoice_id": qb_invoice_id, "actor": actor})
    for data in _fake_all():
        changed = False
        for c in data["customers"]:
            if c["row_id"] in row_ids:
                if c.get("qb_invoice") and c["qb_invoice"] != invoice_number:
                    raise BLError(f"Row {c['row_id']} already has invoice # {c['qb_invoice']}.", code="joblog", status=409)
                c["qb_invoice"], c["qb_invoice_id"] = invoice_number, qb_invoice_id
                changed = True
        if changed:
            if all(c.get("qb_invoice") for c in data["customers"]):
                data["status"] = "Billed"
            _fake_save(data)
    return {"ok": True}


def renumber(row_ids, old_invoice_number, invoice_number, qb_invoice_id, actor):
    """The invoice's number was changed in QuickBooks from billing (Ed, 2026-12-02): rows that have the old number
    get the new one. Idempotent: rows that already have the new number are fine."""
    forget()
    if config.JOBLOG_MODE == "live":
        return _live("POST", "/api/svc/billing/renumber", {"row_ids": row_ids, "old_invoice_number": old_invoice_number,
                                                          "invoice_number": invoice_number, "qb_invoice_id": qb_invoice_id,
                                                          "actor": actor})
    for data in _fake_all():
        changed = False
        for c in data["customers"]:
            if c["row_id"] in row_ids and c.get("qb_invoice") != invoice_number:
                if c.get("qb_invoice") != old_invoice_number:
                    raise BLError(f"Row {c['row_id']} has invoice # {c.get('qb_invoice') or 'none'}, not {old_invoice_number}.",
                                  code="joblog", status=409)
                c["qb_invoice"], c["qb_invoice_id"] = invoice_number, qb_invoice_id
                changed = True
        if changed:
            _fake_save(data)
    return {"ok": True}


def clear_invoice(row_id, reason, actor):
    forget()
    if config.JOBLOG_MODE == "live":
        return _live("POST", "/api/svc/billing/clear", {"row_id": row_id, "reason": reason, "actor": actor})
    for data in _fake_all():
        for c in data["customers"]:
            if c["row_id"] == row_id:
                c["qb_invoice"] = c["qb_invoice_id"] = None
                data["status"] = "Ready to bill"
                _fake_save(data)
                return {"ok": True}
    return {"ok": True}


def add_supplemental(row_ids, invoice_number, qb_invoice_id, actor):
    """Record a supplemental invoice # on customer rows that already have their main invoice.
    The job stays Billed; the main invoice # is not touched. Idempotent for the same number."""
    forget()
    if config.JOBLOG_MODE == "live":
        return _live("POST", "/api/svc/billing/supplemental", {"row_ids": row_ids, "invoice_number": invoice_number,
                                                               "qb_invoice_id": qb_invoice_id, "actor": actor})
    for data in _fake_all():
        changed = False
        for c in data["customers"]:
            if c["row_id"] in row_ids:
                extra = c.setdefault("supplemental_invoices", [])
                if not any(x["invoice_number"] == invoice_number for x in extra):
                    extra.append({"invoice_number": invoice_number, "qb_invoice_id": qb_invoice_id})
                    changed = True
        if changed:
            _fake_save(data)
    return {"ok": True}


def remove_supplemental(row_ids, invoice_number, reason, actor):
    """A supplemental invoice was voided: take its # off the rows. The main invoice # stays."""
    forget()
    if config.JOBLOG_MODE == "live":
        return _live("POST", "/api/svc/billing/supplemental/clear", {"row_ids": row_ids, "invoice_number": invoice_number,
                                                                     "reason": reason, "actor": actor})
    for data in _fake_all():
        changed = False
        for c in data["customers"]:
            if c["row_id"] in row_ids and c.get("supplemental_invoices"):
                c["supplemental_invoices"] = [x for x in c["supplemental_invoices"] if x["invoice_number"] != invoice_number]
                changed = True
        if changed:
            _fake_save(data)
    return {"ok": True}


# ---------------------------------------------------------------- desktop stand-in

def _fake(number):
    found = db.row("SELECT data FROM fake_jobs WHERE job_number=?", (number,))
    if not found:
        raise BLError("Job not found.", status=404)
    return json.loads(found["data"])


def _fake_all():
    return [json.loads(r["data"]) for r in db.rows("SELECT data FROM fake_jobs")]


def _fake_save(data):
    db.run("DELETE FROM fake_jobs WHERE job_number=?", (data["job_number"],))
    db.run("INSERT INTO fake_jobs (job_number, data) VALUES (?,?)", (data["job_number"], json.dumps(data)))


def _c(row_id, register_id, name, share, ref=None, instructions=None):
    return {"row_id": row_id, "register_id": register_id, "customer_name": name, "customer_ref": ref,
            "billing_instructions": instructions, "share_pct": share, "qb_invoice": None, "qb_invoice_id": None}


SAMPLE_JOBS = [
    {"job_number": "H26A012", "office": "H", "company": "labs", "description": "Bunker sampling, MV Ocean Star", "installation_id": 11, "installation": "Houston Ship Channel",
     "scope_id": 1, "scope": "Sampling", "job_date": "2026-11-03",
     "customers": [_c(1201, 1, "Acme Marine", 60, "PO-4471", "Email invoice to ap@acme.example"),
                   _c(1202, 2, "Gulf Shipping", 40)],
     "costs": [{"id": 11, "cost_type": "Shipping", "description": "Courier to lab", "amount_cents": 12000, "payer": "split"},
               {"id": 12, "cost_type": "Packaging", "description": None, "amount_cents": 4000, "payer": 1202}]},
    {"job_number": "H26A019", "office": "H", "company": "labs", "description": "Tank gauging, Barge 22", "installation_id": 11, "installation": "Houston Ship Channel",
     "scope_id": 6, "scope": "Gauging", "job_date": "2026-11-10",
     "customers": [_c(1901, 1, "Acme Marine", 100, "PO-4471")], "costs": []},
    {"job_number": "H26A021", "office": "H", "company": "labs-sg", "description": "Lab testing of retained sample",
     "scope_id": 5, "scope": "Testing only", "job_date": "2026-11-14",
     "customers": [_c(2101, 3, "Delta Oil", 100)], "costs": []},
    {"job_number": "W26A044", "office": "W", "company": "labs", "description": "Discharge survey, MT Pacific",
     "reports": [{"id": 1, "name": "W26A044 COA 1.pdf", "type": "COA"}, {"id": 2, "name": "W26A044 Inspection 1.pdf", "type": "Inspection"}], "installation_id": 51, "installation": "Port of Long Beach",
     "scope_id": 4, "scope": "Discharge", "job_date": "2026-11-18",
     "customers": [_c(4401, 4, "Chevron Marine Products", 100, "CMP-889")],
     "costs": [{"id": 13, "cost_type": "Mileage", "description": "142 miles", "amount_cents": 8550, "payer": "split"}]},
    {"job_number": "R26A007", "office": "R", "company": "labs", "description": "Loading survey",
     "scope_id": 3, "scope": "Loading", "job_date": "2026-11-20",
     "customers": [_c(701, 1, "Acme Marine", 100, "PO-4502")], "costs": []},
]


def seed_fake():
    if config.JOBLOG_MODE != "fake" or db.rows("SELECT job_number FROM fake_jobs LIMIT 1"):
        return
    for data in SAMPLE_JOBS:
        _fake_save(dict(data, status="Ready to bill"))


def add_fake_job():
    """Test tool: a new Ready to bill job in Houston for Acme Marine and Gulf Shipping."""
    n = len(db.rows("SELECT job_number FROM fake_jobs")) + 100
    number = f"H26B{n % 1000:03d}"
    rid = 9000 + n * 2
    data = {"job_number": number, "office": "H", "company": "labs", "description": "Sample and testing",
            "scope_id": 2, "scope": "Sample and Testing", "job_date": time.strftime("%Y-%m-%d"),
            "status": "Ready to bill",
            "customers": [_c(rid, 1, "Acme Marine", 50, "PO-4471"), _c(rid + 1, 2, "Gulf Shipping", 50)],
            "costs": [{"id": rid, "cost_type": "Shipping", "description": None, "amount_cents": 10001, "payer": "split"}]}
    _fake_save(data)
    forget()
    return number


FAKE_SCOPES = [{"id": 1, "name": "Sampling", "active": True}, {"id": 2, "name": "Sample and Testing", "active": True},
               {"id": 3, "name": "Loading", "active": True}, {"id": 4, "name": "Discharge", "active": True},
               {"id": 5, "name": "Testing only", "active": True}, {"id": 6, "name": "Gauging", "active": True}]
_scopes = {"at": 0, "list": None}


def scopes_age():
    return None if config.JOBLOG_MODE != "live" or _scopes["list"] is None else time.time() - _scopes["at"]


def scopes(force=False):
    """Every job scope with its stable id, retired ones included (active false)."""
    if config.JOBLOG_MODE != "live":
        return FAKE_SCOPES
    if force or _scopes["list"] is None or time.time() - _scopes["at"] > 300:
        found = _live("GET", "/api/svc/billing/scopes")
        _scopes.update(at=time.time(), list=[{"id": s["id"], "name": s["name"], "active": bool(s.get("active", True))}
                                             for s in found])
    return _scopes["list"]
