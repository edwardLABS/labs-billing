"""Web app (WSGI): the billing page and its JSON API.

Hosted it is served by gunicorn behind Azure App Service sign-in; on a desktop run.py serves it.
/qbo/webhook is called by Intuit, not by a person: it is checked with Intuit's signature instead
of sign-in, so App Service sign-in must let that one path through (see README).
"""
import json
import pathlib
import re
import time
import urllib.parse

from . import admin, analysis, auth, billing, config, connector, db, joblog, prices, qbo, reports, sync, timing, warm
from .auth import ACCOUNTING, ACCOUNTS, ADMIN, BLError

STATIC = pathlib.Path(__file__).parent / "static"


class Response(Exception):
    def __init__(self, code, body=b"", content_type="application/json", headers=None):
        self.code, self.body, self.content_type, self.headers = code, body, content_type, headers or {}


def _raw_body(environ):
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > 1_000_000:
        raise BLError("Request is too large.")
    return environ["wsgi.input"].read(length) if length else b""


def _read_body(environ):
    raw = _raw_body(environ)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise BLError("Request body must be JSON.")
    if not isinstance(data, dict):
        raise BLError("Request body must be a JSON object.")
    return data


def _same_origin(environ):
    origin = environ.get("HTTP_ORIGIN")
    if not origin:
        return True
    return urllib.parse.urlparse(origin).netloc == environ.get("HTTP_HOST", "")


def me(user):
    warning = None
    if not user.admin and not user.offices:
        warning = "You are not assigned to an office yet. Ask an admin to add you on the Admin page."
    if not user.has(auth.MANAGER, *ACCOUNTS):
        warning = "Billing is for Managers, Accounting, Accounting Managers and Admins. Your role doesn't include billing."
    return {
        "user": {"name": user.name, "roles": sorted(user.roles), "offices": user.visible_offices(), "admin": user.admin},
        "auth_mode": config.AUTH_MODE, "modes": {"joblog": config.JOBLOG_MODE, "connector": config.CONNECTOR_MODE,
                                                 "qbo": config.QBO_MODE},
        "offices": admin.offices(), "companies": [{"key": k, "name": v} for k, v in config.COMPANIES.items()],
        "scopes": joblog.scopes(), "units": prices.UNITS, "warning": warning,
        "counts": {"approval": billing.pending_approval(user), "changes": sync.open_count(user)},
        "theme": theme(user),
    }


# Light / dark mode, saved per signed-in person so it follows them to any computer (Ed, 2026-12-04).
THEMES = ("light", "dark")


def _theme_key(user):
    return "theme:" + (user.name or "").strip().lower()


def theme(user):
    found = db.setting(_theme_key(user))
    return found if found in THEMES else "light"


def set_theme(user, value):
    if value not in THEMES:
        raise BLError("Pick light or dark.")
    db.set_setting(_theme_key(user), value)
    return {"theme": value}


def _get(path, q, environ):
    if path == "/":
        raise Response(200, (STATIC / "index.html").read_bytes(), "text/html")
    if path in ("/privacy", "/terms"):     # public (excluded from sign-in), linked from the Intuit app listing
        raise Response(200, (STATIC / (path[1:] + ".html")).read_bytes(), "text/html")
    if path == "/sample-report.pdf" and config.JOBLOG_MODE != "live":   # desktop test mode only
        raise Response(200, (STATIC / "sample-report.pdf").read_bytes(), "application/pdf")
    if path == "/logo.png":
        raise Response(200, (STATIC / "logo.png").read_bytes(), "image/png", {"Cache-Control": "max-age=86400"})
    if path == "/qbo/callback":
        user = auth.current_user(environ)
        user.require(ADMIN)
        if q.get("error"):
            raise Response(302, b"", headers={"Location": "/#/admin?qbo=declined"})
        try:
            company = qbo.finish_connect(q.get("state"), q.get("code"), q.get("realmId"))
        except BLError as err:
            raise Response(302, b"", headers={"Location": "/#/admin?qbo_error=" + urllib.parse.quote(err.message)})
        raise Response(302, b"", headers={"Location": "/#/admin?qbo=" + urllib.parse.quote(company)})
    user = auth.current_user(environ)
    if path == "/api/me":
        return me(user)
    if path == "/api/queue":
        return billing.queue(user, q.get("office", ""), q.get("company", ""), force=q.get("refresh") == "1")
    m = re.fullmatch(r"/api/jobs/([A-Za-z0-9][A-Za-z0-9.\-]*)/reports", path)
    if m:
        return billing.job_reports(user, m.group(1))
    m = re.fullmatch(r"/api/jobs/([A-Za-z0-9][A-Za-z0-9.\-]*)/analysis", path)
    if m:
        return billing.worksheet(user, m.group(1))
    if path == "/api/analysis/master":
        return analysis.master(user)
    if path == "/api/analysis/prices":
        return analysis.price_list(user, q.get("register_id"), q.get("office"), q.get("currency"))
    if path == "/api/analysis/prices/customers":
        return analysis.priced_customers(user)
    if path == "/api/analysis/packages":
        return analysis.all_packages(user)
    if path == "/api/analysis/items":
        return analysis.items_setup(user)
    if path == "/api/invoices":
        return billing.history(user, q.get("office", ""), q.get("company", ""), q.get("month", ""),
                               q.get("status", ""), q.get("q", ""))
    m = re.fullmatch(r"/api/invoices/(\d+)", path)
    if m:
        return billing.detail(user, int(m.group(1)))
    m = re.fullmatch(r"/api/invoices/(\d+)/pdf", path)
    if m:
        name, body = billing.invoice_pdf(user, int(m.group(1)))
        how = "attachment" if q.get("download") == "1" else "inline"
        raise Response(200, body, "application/pdf", {"Content-Disposition": f'{how}; filename="{name}"'})
    m = re.fullmatch(r"/api/invoices/(\d+)/addable", path)
    if m:
        return billing.addable(user, int(m.group(1)))
    if path == "/api/prices":
        return prices.list_lines(user, q.get("register_id"), q.get("office"), q.get("company"))
    if path == "/api/prices/customers":
        return prices.customers_with_templates(user)
    if path == "/api/customers":
        user.require(auth.MANAGER, *ACCOUNTS)
        return connector.customers(q.get("q", ""))
    if path == "/api/items":
        user.require(auth.MANAGER, *ACCOUNTS)
        if q.get("company") not in config.COMPANIES:
            raise BLError("Pick a company.")
        return qbo.items(q["company"])
    if path == "/api/changes":
        return sync.changes(user, q.get("all") == "1")
    if path == "/api/reports":
        return reports.all_reports(user, q.get("month", ""))
    if path == "/api/admin/users":
        return admin.users(user)
    if path == "/api/admin/quickbooks":
        return admin.quickbooks(user)
    if path == "/api/admin/qbo-invoice-fields":
        user.require(ADMIN)
        return qbo.raw_custom_fields(q.get("company", ""), q.get("doc", ""))
    raise Response(404, json.dumps({"error": "Not found."}).encode())


def _testing_only():
    if "fake" not in (config.JOBLOG_MODE, config.QBO_MODE) or config.AUTH_MODE != "local":
        raise Response(404, json.dumps({"error": "Not found."}).encode())


def _post(path, environ):
    if path == "/qbo/webhook":
        return sync.on_webhook(_raw_body(environ), environ.get("HTTP_INTUIT_SIGNATURE", ""))
    if not _same_origin(environ):
        raise BLError("Requests from other sites are not allowed.", status=403)
    body = _read_body(environ)
    user = auth.current_user(environ)
    if path == "/api/me/theme":
        return set_theme(user, body.get("theme"))
    m = re.fullmatch(r"/api/jobs/([A-Za-z0-9][A-Za-z0-9.\-]*)/analysis", path)
    if m:
        return billing.save_worksheet(user, m.group(1), body)
    if path == "/api/analysis/tests":
        return analysis.save_test(user, body)
    if path == "/api/analysis/tests/order":
        return analysis.reorder_tests(user, body.get("ids"))
    if path == "/api/analysis/methods":
        return analysis.save_method(user, body)
    if path == "/api/analysis/prices":
        return analysis.save_prices(user, body)
    m = re.fullmatch(r"/api/analysis/prices/(\d+)/(end|delete)", path)
    if m:
        if m.group(2) == "delete":
            return analysis.delete_price(user, int(m.group(1)))
        return analysis.end_price(user, int(m.group(1)), body.get("eff_to"))
    if path == "/api/analysis/packages":
        return analysis.save_package(user, body)
    m = re.fullmatch(r"/api/analysis/packages/(\d+)/delete", path)
    if m:
        return analysis.delete_package(user, int(m.group(1)))
    if path == "/api/analysis/items":
        return analysis.save_item(user, body)
    m = re.fullmatch(r"/api/jobs/([A-Za-z0-9][A-Za-z0-9.\-]*)/(price|company)", path)   # 65656.1 (Ed, 2026-12-03)
    if m:
        if m.group(2) == "price":
            return billing.set_price(user, m.group(1), body)
        return billing.change_company(user, m.group(1), body.get("company"))
    if path == "/api/invoices":
        raise Response(201, json.dumps(billing.build(user, body.get("rows") or [])).encode())
    m = re.fullmatch(r"/api/invoices/(\d+)/([a-z-]+)", path)
    if m:
        inv_id, action = int(m.group(1)), m.group(2)
        actions = {
            "submit": lambda: billing.submit(user, inv_id),
            "approve": lambda: billing.approve(user, inv_id),
            "send-back": lambda: billing.send_back(user, inv_id, body.get("note")),
            "cancel": lambda: billing.cancel(user, inv_id, body.get("reason", "")),
            "retry": lambda: billing.retry(user, inv_id),
            "recheck": lambda: billing.recheck(user, inv_id),
            "void": lambda: billing.void(user, inv_id, body.get("reason")),
            "change-sent": lambda: billing.change_sent(user, inv_id, body),
            "po-hold": lambda: billing.hold_po(user, inv_id, body.get("note")),
            "split": lambda: billing.split_invoice(user, inv_id, body),
            "po-release": lambda: billing.release_po(user, inv_id),
            "correct": lambda: billing.start_correction(user, inv_id),
            "corr-line": lambda: billing.correction_line(user, inv_id, body.get("position"), body),
            "corr-discount": lambda: billing.correction_discount(user, inv_id, body.get("kind"), body.get("value")),
            "corr-submit": lambda: billing.submit_correction(user, inv_id, body.get("reason")),
            "corr-send-back": lambda: billing.send_back_correction(user, inv_id, body.get("note")),
            "corr-cancel": lambda: billing.cancel_correction(user, inv_id),
            "corr-approve": lambda: billing.approve_correction(user, inv_id),
            "remove-job": lambda: billing.remove_job(user, inv_id, body.get("job_number")),
            "add-jobs": lambda: billing.add_jobs(user, inv_id, body.get("rows")),
            "refresh": lambda: billing.refresh_draft(user, inv_id),
            "date": lambda: billing.set_date(user, inv_id, body.get("date")),
            "number": lambda: billing.set_number(user, inv_id, body.get("number")),
            "po": lambda: billing.set_po(user, inv_id, body.get("po")),
            "analysis-detail": lambda: billing.set_analysis_detail(user, inv_id, body.get("per_test")),
            "location": lambda: billing.set_location(user, inv_id, body.get("location_id")),
            "cost-item": lambda: billing.set_cost_item(user, inv_id, body.get("job_number"), body.get("cost_id"),
                                                       body.get("qb_item_id")),
            "add-charge": lambda: billing.add_charge(user, inv_id, body),
            "remove-charge": lambda: billing.remove_charge(user, inv_id, body.get("position")),
            "edit-charge": lambda: billing.edit_charge(user, inv_id, body.get("position"), body),
            "edit-line": lambda: billing.edit_line(user, inv_id, body.get("position"), body),
            "discount": lambda: billing.set_discount(user, inv_id, body.get("kind"), body.get("value")),
        }
        if action in actions:
            return actions[action]()
    if path == "/api/prices":
        return prices.add_line(user, body)
    m = re.fullmatch(r"/api/prices/(\d+)/(end|delete)", path)
    if m:
        if m.group(2) == "delete":
            return prices.delete_line(user, int(m.group(1)))
        return prices.end_line(user, int(m.group(1)), body.get("eff_to"))
    m = re.fullmatch(r"/api/changes/(\d+)/resolve", path)
    if m:
        return sync.resolve(user, int(m.group(1)), body.get("note"))
    if path == "/api/admin/users":
        return admin.save_user(user, body)
    if path == "/api/admin/quickbooks":
        return admin.save_quickbooks(user, body)
    if path == "/api/admin/erase-test-data":
        return admin.erase_test_data(user, body.get("confirm"))
    if path == "/api/admin/remap-items":
        return admin.remap_items(user, body.get("company"))
    if path == "/api/admin/numbers":
        return billing.set_next_number(user, body.get("run"), body.get("next"))
    if path == "/api/admin/qbo-connect":
        user.require(ADMIN)
        if body.get("company") not in config.COMPANIES:
            raise BLError("Unknown company.")
        return {"url": qbo.connect_url(body["company"], user.name)}
    if path == "/api/admin/qbo-disconnect":
        user.require(ADMIN)
        if body.get("company") not in config.COMPANIES:
            raise BLError("Unknown company.")
        return qbo.disconnect(body["company"], user.name)
    if path == "/api/admin/qbo-field-probe":
        user.require(ADMIN)
        if body.get("company") not in config.COMPANIES:
            raise BLError("Unknown company.")
        return qbo.probe_custom_field(body["company"], body.get("field_id"), list(body.get("values") or []))
    if path == "/api/admin/customer-terms":     # Ed, 2026-12-03: all customers -> Net 30 Upon Receipt
        user.require(ADMIN)
        if body.get("company") not in config.COMPANIES:
            raise BLError("Unknown company.")
        return qbo.set_customer_terms(body["company"], apply=bool(body.get("apply")), limit=body.get("limit") or 40)
    if path == "/api/admin/check-now":
        user.require(*ACCOUNTS)
        return sync.nightly(actor=user.name)
    if path.startswith("/api/test/"):
        _testing_only()
        return _test_tool(path[len("/api/test/"):], body)
    raise Response(404, json.dumps({"error": "Not found."}).encode())


def _test_tool(name, body):
    """Desktop test tools: things that happen outside billing (in the job log or in QuickBooks)."""
    def inv():
        found = db.row("SELECT * FROM invoices WHERE id=?", (int(body.get("invoice_id") or 0),))
        if not found or not found["qb_invoice_id"]:
            raise BLError("Pick an invoice that has been sent to QuickBooks.")
        return found
    if name == "add-job":
        return {"job_number": joblog.add_fake_job()}
    if name == "qb-edit":
        i = inv()
        qbo.fake_edit(i["company"], i["qb_invoice_id"], int(body.get("add_cents") or 2500))
        return {"ok": True}
    if name == "qb-delete":
        i = inv()
        qbo.fake_delete(i["company"], i["qb_invoice_id"])
        return {"ok": True}
    if name == "qb-void":
        i = inv()
        qbo.void_invoice(i["company"], i["qb_invoice_id"])
        return {"ok": True}
    if name == "qb-no-number-next":
        db.set_setting("fake_no_number_next", "1")
        return {"ok": True}
    if name == "qb-set-number":
        i = inv()
        qbo.fake_set_number(i["company"], i["qb_invoice_id"], str(body.get("number") or i["inv_number"] or "1099"))
        return {"ok": True}
    if name == "sgd-customer":
        # Desktop test: Acme Marine Pte (labs-sg) is billed in SGD, as the connector would report. Again = back to USD.
        key = "fake_currency:1:labs-sg"
        now_sgd = db.setting(key) != "SGD"
        db.set_setting(key, "SGD" if now_sgd else "")
        return {"ok": True, "currency": "SGD" if now_sgd else "USD"}
    if name == "qb-pay":
        i = inv()
        db.set_setting(f"fake_paid:{i['company']}:{i['qb_invoice_id']}", "1")
        return {"ok": True}
    if name == "qb-tax-next":
        db.set_setting("fake_tax_next", "1")
        return {"ok": True}
    if name == "connector-realm":
        # Desktop test: pretend the connector is on another QuickBooks company ("" puts it back).
        from . import connector
        db.set_setting("fake_connector_realm:" + (body.get("company") or "labs"), str(body.get("realm_id") or ""))
        connector.forget_realms()
        return {"ok": True}
    if name == "qb-currency-next":
        db.set_setting("fake_currency_next", "1")
        return {"ok": True}
    if name == "qb-fail-next":
        db.set_setting("fake_fail_next", "1")
        return {"ok": True}
    if name == "qb-manual":
        data = qbo.fake_manual(body.get("company") or "labs", body.get("job_number") or "H26A019")
        return {"doc_number": data["doc_number"]}
    if name == "joblog-change":
        # Someone changes a cost amount in the job log after a draft was built.
        number = body.get("job_number") or "H26A012"
        row = db.row("SELECT data FROM fake_jobs WHERE job_number=?", (number,))
        if not row:
            raise BLError("No such job.")
        data = json.loads(row["data"])
        if not data["costs"]:
            data["costs"].append({"id": int(time.time()), "cost_type": "Other", "description": "Added later",
                                  "amount_cents": 0, "payer": "split"})
        data["costs"][0]["amount_cents"] += 1500
        joblog._fake_save(data)
        joblog.forget()
        return {"ok": True}
    if name == "simulate-webhook":
        i = inv()
        sync.check_invoice(i)
        return {"ok": True}
    raise Response(404, json.dumps({"error": "Not found."}).encode())


REASONS = {200: "OK", 201: "Created", 302: "Found", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
           404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 500: "Server Error", 503: "Service Unavailable"}


def app(environ, start_response):
    method = environ["REQUEST_METHOD"]
    path = environ.get("PATH_INFO", "/").rstrip("/") or "/"
    q = {k: v[0] for k, v in urllib.parse.parse_qs(environ.get("QUERY_STRING", "")).items()}
    timing.start()
    if path.startswith("/api/"):
        warm.touch()
    try:
        if method == "GET":
            result = Response(200, json.dumps(_get(path, q, environ)).encode())
        elif method == "POST":
            result = Response(200, json.dumps(_post(path, environ)).encode())
        else:
            result = Response(405, json.dumps({"error": "Method not allowed."}).encode())
    except Response as response:
        result = response
    except BLError as err:
        code = err.status if err.status in (401, 403, 404, 409, 503) else 400
        result = Response(code, json.dumps({"error": err.message, "code": err.code, **err.extra}).encode())
    except Exception as err:  # keep serving and say what went wrong
        environ["wsgi.errors"].write(f"Unexpected error on {method} {path}: {err!r}\n")
        result = Response(500, json.dumps({"error": "Unexpected error. It has been logged."}).encode())
    text = result.content_type.startswith(("text/", "application/json"))
    headers = [("Content-Type", result.content_type + ("; charset=utf-8" if text else "")),
               ("Content-Length", str(len(result.body))),
               ("Cache-Control", result.headers.pop("Cache-Control", "no-store")),
               ("X-Content-Type-Options", "nosniff"),
               ("X-Frame-Options", "DENY"),
               ("Referrer-Policy", "no-referrer")]
    headers += list(result.headers.items())
    total, server_timing, line = timing.summary()
    headers.append(("Server-Timing", server_timing))
    if total > 2 and path.startswith("/api/"):
        environ["wsgi.errors"].write(f"Slow {method} {path}: {total:.1f}s ({line})\n")
    start_response(f"{result.code} {REASONS.get(result.code, '')}", headers)
    return [result.body]


def _seed_prices():
    """Desktop testing: a few price templates so the sample jobs price themselves."""
    if config.QBO_MODE != "fake" or db.rows("SELECT id FROM price_lines LIMIT 1"):
        return
    now = int(time.time())
    items = {i["name"]: i for i in qbo.items("labs")}
    sample = [(1, "Acme Marine", None, 1, "Sampling", "Sampling services", "per job", 250000, "2026-01-01", None),
              (1, "Acme Marine", None, 1, "Sampling", "Sampling services", "per job", 230000, "2025-01-01", "2025-12-31"),
              (1, "Acme Marine", None, 6, "Gauging", "Gauging services", "per job", 120000, "2026-03-01", None),
              (1, "Acme Marine", None, 5, "Testing only", "Lab testing", "per sample", 8500, "2026-01-01", None),
              (None, None, "W", 4, "Discharge", "Discharge survey", "per job", 180000, "2026-01-01", None),
              (None, None, "H", 1, "Sampling", "Sampling services", "per job", 200000, "2026-01-01", None),
              # Two lines for one scope: the starting billing lines for Shell Marine's Sample and Testing jobs.
              (5, "Shell Marine", None, 2, "Sample and Testing", "Sampling services", "per job", 45000, "2026-01-01", None),
              (5, "Shell Marine", None, 2, "Sample and Testing", "Lab testing", "per sample", 8500, "2026-01-01", None)]
    for rid, name, office, sid, sname, iname, unit, rate, f, t in sample:
        db.insert("INSERT INTO price_lines (register_id, customer_name, office, company, scope_id, scope_name, qb_item_id,"
                  " qb_item_name, unit, rate_cents, eff_from, eff_to, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (rid, name, office, "labs", sid, sname, items[iname]["id"], iname, unit, rate, f, t, "sample data", now))


def create_app(background=True):
    """Check the settings, prepare the database and return the WSGI app."""
    found = config.problems()
    if found:
        raise SystemExit("Refusing to start:\n- " + "\n- ".join(found))
    db.init()
    analysis.seed()
    joblog.seed_fake()
    admin.seed_fake()
    _seed_prices()
    if background:
        analysis.start_price_seeds()
        sync.start_background()
        keep_lists_warm()
    return app


def keep_lists_warm():
    """While people use billing, re-read the lists from the job log, connector and QuickBooks just before
    they expire, so Ready to bill, customer lookups and drafts don't wait for them (see warm.py)."""
    warm.add("job log Ready to bill list", lambda: config.REFRESH_SECONDS, joblog.ready_age,
             lambda: joblog.ready_jobs(force=True))
    warm.add("job log scopes", 300, joblog.scopes_age, lambda: joblog.scopes(force=True))
    warm.add("connector customer list", 300, connector.list_age, lambda: connector._all(force=True))
    warm.add("connector companies", 300, connector.realms_age, lambda: connector.realms(force=True))
    warm.add("QuickBooks lists", qbo.LIST_SECONDS, qbo.oldest_list_age, qbo.refresh_lists)
    warm.start()
