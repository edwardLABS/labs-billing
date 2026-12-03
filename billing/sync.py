"""Keeping billing and QuickBooks in step after invoices are sent.

- QuickBooks change notifications (webhooks) re-check an invoice within minutes of an edit, void or delete.
- A nightly check compares every invoice billing sent in the last CHECK_DAYS days with QuickBooks, and
  lists invoices that mention a job number but were made by hand in QuickBooks.
- Differences go on the "Changed in QuickBooks" list for Accounting. Nothing is overwritten on either side.
- Job log write-backs that failed are retried every minute.
"""
import datetime
import json
import threading
import time

from . import billing, config, db, qbo
from .auth import ACCOUNTS, MANAGER, BLError

KINDS = {"changed": "Changed in QuickBooks", "voided": "Voided in QuickBooks", "deleted": "Deleted in QuickBooks",
         "outside": "Made outside billing"}


def _record(kind, company, detail, invoice_id=None, qb_invoice_id=None, qb_doc_number=None):
    """Add a difference unless the same one is already open."""
    open_same = db.row("SELECT id FROM qb_changes WHERE kind=? AND company=? AND COALESCE(qb_invoice_id,'')=?"
                       " AND resolved_at IS NULL", (kind, company, qb_invoice_id or ""))
    if open_same:
        db.run("UPDATE qb_changes SET detail=? WHERE id=?", (json.dumps(detail), open_same["id"]))
        return False
    db.insert("INSERT INTO qb_changes (invoice_id, company, qb_invoice_id, qb_doc_number, kind, detail, found_at)"
              " VALUES (?,?,?,?,?,?,?)", (invoice_id, company, qb_invoice_id, qb_doc_number, kind, json.dumps(detail),
                                          int(time.time())))
    if invoice_id:
        db.log(invoice_id, KINDS[kind], "QuickBooks check", {"differences": detail})
    return True


def check_invoice(inv):
    """Compare one confirmed invoice with QuickBooks. Returns True if something differs."""
    try:
        qb = qbo.get_invoice(inv["company"], inv["qb_invoice_id"])
    except qbo.NotFound:
        return _record("deleted", inv["company"], ["The invoice was deleted in QuickBooks."], inv["id"],
                       inv["qb_invoice_id"], inv["qb_doc_number"]) or True
    if qb["voided"]:
        return _record("voided", inv["company"], ["The invoice was voided in QuickBooks, but the jobs still show it as billed."],
                       inv["id"], inv["qb_invoice_id"], inv["qb_doc_number"]) or True
    diffs = billing.compare(inv, qb, _expected(inv))
    if diffs:
        return _record("changed", inv["company"], diffs, inv["id"], inv["qb_invoice_id"], inv["qb_doc_number"]) or True
    return False


def _expected(inv):
    lines = db.rows("SELECT description, amount_cents FROM invoice_lines WHERE invoice_id=? ORDER BY position", (inv["id"],))
    return {"customer_id": inv["qb_customer_id"], "location_id": (billing.location(inv["company"], inv["office"]) or {}).get("qb_location_id"),
            "lines": lines}


def _outside(company, qb):
    """A QuickBooks invoice that billing didn't make but which mentions a job number."""
    if qbo.ref_of(qb) or qb["voided"]:
        return False
    jobs = sorted({m for l in qb["lines"] for m in billing.jobs_mentioned(l["description"])})
    if not jobs:
        return False
    return _record("outside", company, [f"Invoice {qb['doc_number'] or '(no number, QuickBooks ID ' + qb['id'] + ')'} ({billing.money(qb['total_cents'])}) mentions "
                                        f"{', '.join(jobs)} but was made in QuickBooks, not in billing. Void it, or "
                                        "bill those jobs only from billing."], None, qb["id"], qb["doc_number"] or "")


def nightly(actor="Nightly check"):
    started = time.time()
    since = (datetime.date.today() - datetime.timedelta(days=config.CHECK_DAYS)).isoformat()
    cutoff = int(time.time()) - config.CHECK_DAYS * 86400
    checked = found = 0
    errors = []
    for inv in db.rows("SELECT * FROM invoices WHERE status='confirmed' AND sent_at>=?", (cutoff,)):
        try:
            checked += 1
            found += 1 if check_invoice(inv) else 0
        except BLError as err:
            errors.append(f"{inv['ref']}: {err.message}")
    for company in config.COMPANIES:
        if not qbo.connected(company):
            continue
        try:
            for qb in qbo.recent_invoices(company, since):
                if _outside(company, qb):
                    found += 1
        except BLError as err:
            errors.append(f"{company}: {err.message}")
    result = {"at": int(time.time()), "by": actor, "checked": checked, "new_differences": found,
              "seconds": round(time.time() - started, 1), "errors": errors}
    db.set_setting("last_check", json.dumps(result))
    db.set_setting("last_check_day", datetime.datetime.now(datetime.timezone.utc).date().isoformat())
    return result


def on_webhook(body, signature):
    for company, qb_id, operation in qbo.webhook_changes(body, signature):
        inv = db.row("SELECT * FROM invoices WHERE company=? AND qb_invoice_id=?", (company, qb_id))
        try:
            if inv and inv["status"] == "confirmed":
                check_invoice(inv)
            elif not inv and operation in ("Create", "Update"):
                _outside(company, qbo.get_invoice(company, qb_id))
        except BLError:
            pass   # the nightly check will catch it
    return {"ok": True}


def changes(user, include_resolved=False):
    user.require(MANAGER, *ACCOUNTS)
    offices = set(user.visible_offices())
    sql = "SELECT c.*, i.ref, i.customer_name, i.office, i.status AS invoice_status FROM qb_changes c LEFT JOIN invoices i ON i.id=c.invoice_id"
    if not include_resolved:
        sql += " WHERE c.resolved_at IS NULL"
    found = db.rows(sql + " ORDER BY c.id DESC LIMIT 200")
    out = []
    for c in found:
        if c["office"] and c["office"] not in offices:
            continue
        if not c["office"] and not user.has(*ACCOUNTS):
            continue
        c["detail"] = json.loads(c["detail"]) if c["detail"] else []
        c["kind_label"] = KINDS[c["kind"]]
        out.append(c)
    return out


def open_count(user):
    try:
        return len(changes(user))
    except BLError:
        return 0


def resolve(user, change_id, note):
    user.require(*ACCOUNTS)
    c = db.row("SELECT c.*, i.office FROM qb_changes c LEFT JOIN invoices i ON i.id=c.invoice_id WHERE c.id=?", (int(change_id),))
    if not c:
        raise BLError("Not found.", status=404)
    if c["office"]:
        user.require_office(c["office"])
    note = (note or "").strip()[:300]
    if not note:
        raise BLError("Say how it was resolved.")
    db.run("UPDATE qb_changes SET resolved_by=?, resolved_at=?, resolution=? WHERE id=?", (user.name, int(time.time()), note, c["id"]))
    if c["invoice_id"]:
        db.log(c["invoice_id"], f"{KINDS[c['kind']]}: resolved", user.name, {"note": note})
    return {"ok": True}


def last_check():
    raw = db.setting("last_check")
    return json.loads(raw) if raw else None


# ---------------------------------------------------------------- background work

def _tick():
    for inv in db.rows("SELECT * FROM invoices WHERE status='confirmed' AND joblog_done=0"):
        try:
            billing.write_back(inv, "billing (retry)")
        except Exception:
            pass
    now = datetime.datetime.now(datetime.timezone.utc)
    if now.hour >= config.CHECK_HOUR_UTC and db.setting("last_check_day") != now.date().isoformat():
        nightly()


def start_background():
    def loop():
        while True:
            time.sleep(60)
            try:
                _tick()
            except Exception as err:  # keep going; shown on the Admin page
                db.set_setting("background_error", f"{time.strftime('%Y-%m-%d %H:%M')} {err!r}")
    threading.Thread(target=loop, daemon=True, name="billing-background").start()
