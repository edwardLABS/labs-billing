"""End-to-end tests against the built-in fake job log, connector and QuickBooks.
Run: python -m unittest discover tests"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
tmp = tempfile.mkdtemp()
os.environ.update({"BL_SETTINGS_FILE": os.path.join(tmp, "none.txt"),
                   "BL_DB_PATH": os.path.join(tmp, "test.db"), "BL_REFRESH_SECONDS": "0"})

from billing import billing, db, qbo  # noqa: E402
from billing.server import create_app  # noqa: E402
import run  # noqa: E402

run.create_app = lambda: create_app(background=False)
server = run.serve(port=0)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(path, body=None, role="Accounting", offices="H,W,R", name="Ann"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json", "X-Test-Role": role,
                                          "X-Test-Offices": offices, "X-Test-Name": name})
    try:
        with opener.open(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def queue(**q):
    return {(r["job_number"], r["customer_name"]): r for r in call("/api/queue?refresh=1")[1]}


def ready_numbers():
    return {json.loads(r["data"])["job_number"] for r in db.rows("SELECT data FROM fake_jobs")
            if json.loads(r["data"])["status"] == "Ready to bill"}


def pick_costs(inv, **who):
    """Accounting picks a product/service for each job log cost on the draft."""
    for l in list(inv["lines"]):
        if l["kind"] == "cost" and not l["qb_item_id"]:
            pick = next(i["id"] for i in inv["items"] if i["name"] == "Other charges")
            s, inv = call(f"/api/invoices/{inv['id']}/cost-item",
                          {"job_number": l["job_number"], "cost_id": l["cost_id"], "qb_item_id": pick}, **who)
            assert s == 200, inv
    return inv


def build_and_send(rows, builder="Ann", approver="Bob", country="Singapore"):
    s, inv = call("/api/invoices", {"rows": rows}, name=builder)
    assert s == 201, inv
    inv = pick_costs(inv, name=builder)
    if inv.get("country_location"):      # labs-sg: Accounting picks the country first
        pick = next(l["id"] for l in inv["countries"] if l["name"] == country)
        s, inv = call(f"/api/invoices/{inv['id']}/location", {"location_id": pick}, name=builder)
        assert s == 200, inv
    s, inv = call(f"/api/invoices/{inv['id']}/submit", {}, name=builder)
    assert s == 200, inv
    return call(f"/api/invoices/{inv['id']}/approve", {}, name=approver, role="AccountingManager")


def price_all(num, body, **who):
    """Price every customer on the job the same way (each customer has its own price)."""
    out = None
    for r in call("/api/queue?refresh=1", **who)[1]:
        if r["job_number"] == num:
            out = call(f"/api/jobs/{num}/price", dict(body, row_id=r["row_id"]), **who)
    return out


def row(job, customer):
    return queue()[(job, customer)]["row_id"]


class Theme(unittest.TestCase):
    def test_dark_mode_is_saved_per_person(self):
        self.assertEqual(call("/api/me", name="Dora")[1]["theme"], "light")
        self.assertEqual(call("/api/me/theme", {"theme": "dark"}, name="Dora"), (200, {"theme": "dark"}))
        self.assertEqual(call("/api/me", name="Dora")[1]["theme"], "dark")
        self.assertEqual(call("/api/me", name="Eli")[1]["theme"], "light")
        self.assertEqual(call("/api/me/theme", {"theme": "purple"}, name="Dora")[0], 400)
        call("/api/me/theme", {"theme": "light"}, name="Dora")
        self.assertEqual(call("/api/me", name="Dora")[1]["theme"], "light")


class Splits(unittest.TestCase):
    def test_leftover_cent_goes_to_first_customer(self):
        third = 100 / 3
        got = billing.split(10000, [(1, third), (2, third), (3, third)])
        self.assertEqual(got, {1: 3334, 2: 3333, 3: 3333})
        self.assertEqual(sum(billing.split(10001, [(1, 50), (2, 50)]).values()), 10001)

    def test_worked_example_from_the_design(self):
        q = queue()
        self.assertEqual(q[("H26A012", "Acme Marine")]["amount_cents"], 157200)
        # Each customer has its own price (Ed, 2026-12-02): Gulf Shipping has no template of its own, so the Houston
        # office's 2,000.00 applies: 40% = 800.00, plus 40% of the 120.00 shipping and all of the 40.00 packaging.
        self.assertEqual(q[("H26A012", "Gulf Shipping")]["amount_cents"], 88800)


class Building(unittest.TestCase):
    def test_one_customer_company_and_office_per_invoice(self):
        q = queue()
        s, r = call("/api/invoices", {"rows": [q[("H26A012", "Acme Marine")]["row_id"], q[("H26A012", "Gulf Shipping")]["row_id"]]})
        self.assertEqual(s, 400)
        self.assertIn("one customer", r["error"])
        s, r = call("/api/invoices", {"rows": [q[("H26A012", "Acme Marine")]["row_id"], q[("R26A007", "Acme Marine")]["row_id"]]})
        self.assertEqual(s, 400)

    def test_add_jobs_to_a_draft(self):
        groups = {}
        for r in queue().values():
            if r["amount_cents"] is not None and not r["invoice"]:
                groups.setdefault((r["register_id"], r["company"], r["office"], r["installation_id"], r["installation"]), []).append(r)
        rows = next(g for g in groups.values() if len({x["job_number"] for x in g}) >= 2)
        first, more = rows[0], [x for x in rows if x["job_number"] != rows[0]["job_number"]][0]
        s, inv = call("/api/invoices", {"rows": [first["row_id"]]})
        self.assertEqual(s, 201, inv)
        s, can = call(f"/api/invoices/{inv['id']}/addable")
        self.assertIn(more["row_id"], [x["row_id"] for x in can])
        self.assertNotIn(first["row_id"], [x["row_id"] for x in can])
        other = next(r for r in queue().values() if r["register_id"] != first["register_id"] and r["amount_cents"] is not None)
        self.assertEqual(call(f"/api/invoices/{inv['id']}/add-jobs", {"rows": [other["row_id"]]})[0], 400)
        s, inv2 = call(f"/api/invoices/{inv['id']}/add-jobs", {"rows": [more["row_id"]]})
        self.assertEqual(s, 200, inv2)
        self.assertEqual({l["job_number"] for l in inv2["lines"]}, {first["job_number"], more["job_number"]})
        self.assertGreater(inv2["total_cents"], inv["total_cents"])
        self.assertIn(more["job_number"], inv2["memo"])
        self.assertEqual(call(f"/api/invoices/{inv['id']}/cancel", {})[0], 200)

    def test_long_job_lists_stay_short_in_the_invoice_message(self):
        nums = [f"W26A{i:03d}" for i in range(92)] + ["W26A200", "W26A202"]
        self.assertEqual(billing.job_list(nums), "W26A000-W26A091, W26A200, W26A202")
        self.assertEqual(billing.job_list(["H26A001", "H26A002"]), "H26A001, H26A002")
        many = [f"W26{chr(65 + i // 1000)}{i % 1000:03d}" for i in range(0, 4000, 2)]
        text = billing.job_list(many)
        self.assertLessEqual(len(text), 760)
        self.assertTrue(text.endswith("(2000 jobs in all)"))

    def test_server_timing_header(self):
        req = urllib.request.Request(BASE + "/api/queue", headers={"X-Test-Role": "Accounting", "X-Test-Offices": "H,W,R"})
        with opener.open(req) as r:
            self.assertIn("total;dur=", r.headers.get("Server-Timing"))

    def test_unpriced_job_cannot_be_invoiced(self):
        s, r = call("/api/invoices", {"rows": [row("H26A021", "Delta Oil")]})
        self.assertEqual(s, 400)
        self.assertEqual(r["code"], "needs_price")

    def test_only_accounting_prices_and_manager_cannot_build(self):
        s, r = call("/api/jobs/R26A007/price", {"qty": 1, "rate": "950", "qb_item_id": "202", "reason": "Quoted by phone"},
                    role="Manager", offices="R")
        self.assertEqual(s, 403)
        s, r = call("/api/jobs/R26A007/price", {"qty": 1, "rate": "950", "qb_item_id": "202"}, role="Accounting", offices="R")
        self.assertEqual(s, 200, r)          # a reason is optional (Ed, 2026-12-02)
        self.assertEqual(queue()[("R26A007", "Acme Marine")]["amount_cents"], 95000)
        s, r = call("/api/invoices", {"rows": [row("R26A007", "Acme Marine")]}, role="Manager", offices="R")
        self.assertEqual(s, 403)

    def test_offices_limit_what_accounting_sees(self):
        rows = call("/api/queue", role="Accounting", offices="R")[1]
        self.assertTrue(rows and all(r["office"] == "R" for r in rows))


class ApproveAndSend(unittest.TestCase):
    def test_only_accounting_manager_approves_and_match_confirms(self):
        rid = row("W26A044", "Chevron Marine Products")
        s, inv = call("/api/invoices", {"rows": [rid]})
        inv = pick_costs(inv)
        call(f"/api/invoices/{inv['id']}/submit", {})
        s, r = call(f"/api/invoices/{inv['id']}/approve", {}, name="Bob")       # Accounting only
        self.assertEqual(s, 403)
        s, r = call("/api/invoices", {"rows": [rid]}, role="AccountingManager")  # can't build
        self.assertEqual(s, 403)
        s, r = call(f"/api/invoices/{inv['id']}/approve", {}, name="Bob", role="AccountingManager")
        self.assertEqual(r["status"], "confirmed", r)
        self.assertTrue(r["joblog_done"])
        self.assertNotIn("W26A044", ready_numbers())   # job log marked it Billed
        self.assertEqual(r["total_cents"], 180000 + 8550)

    def test_person_with_both_roles_can_build_and_approve_their_own(self):
        both = "Accounting+AccountingManager"
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "500", "qb_item_id": "201", "reason": "No template"})
        s, inv = call("/api/invoices", {"rows": [row(num, "Acme Marine")]}, name="Pat", role=both)
        inv = pick_costs(inv, name="Pat", role=both)
        self.assertEqual(s, 201, inv)
        call(f"/api/invoices/{inv['id']}/submit", {}, name="Pat", role=both)
        self.assertEqual(call(f"/api/invoices/{inv['id']}/approve", {}, name="Ann")[0], 403)   # Accounting only
        s, r = call(f"/api/invoices/{inv['id']}/approve", {}, name="Pat", role=both)
        self.assertEqual(r["status"], "confirmed", r)
        self.assertEqual(r["approved_by"], "Pat")
        # Voiding is the Accounting Manager's too.
        self.assertEqual(call(f"/api/invoices/{inv['id']}/void", {"reason": "Test"}, name="Ann")[0], 403)

    def test_invoice_without_a_printed_number_is_not_written_back(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "201", "reason": "No template"})
        call("/api/test/qb-no-number-next", {})
        s, r = build_and_send([row(num, "Gulf Shipping")])
        self.assertEqual(r["status"], "mismatch", r)
        self.assertTrue(any("number is empty" in d for d in r["check_detail"]), r["check_detail"])
        self.assertIn(num, ready_numbers())
        call("/api/test/qb-set-number", {"invoice_id": r["id"], "number": "INVH-WRONG"})
        s, r = call(f"/api/invoices/{r['id']}/recheck", {})
        self.assertEqual(r["status"], "mismatch")
        call("/api/test/qb-set-number", {"invoice_id": r["id"], "number": r["inv_number"]})
        s, r = call(f"/api/invoices/{r['id']}/recheck", {})
        self.assertEqual((r["status"], r["qb_doc_number"]), ("confirmed", r["inv_number"]))
        number = r["inv_number"]
        rows = [c for c in json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])["customers"]
                if c["customer_name"] == "Gulf Shipping"]
        self.assertEqual(rows[0]["qb_invoice"], number)

    def test_billing_numbers_per_office_for_labs_and_per_company_for_sg(self):
        before = {r["run"]: r["next"] for r in call("/api/admin/quickbooks", role="Admin")[1]["numbers"]["runs"]}
        self.assertEqual(sorted(before), ["INV-H-", "INV-R-", "INV-SG-", "INV-W-"])
        self.assertEqual(before["INV-W-"], "INV-W-AA001")
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "250", "qb_item_id": "201", "reason": "No template"})
        s, r = build_and_send([row(num, "Acme Marine")])
        self.assertEqual((r["status"], r["qb_doc_number"]), ("confirmed", before["INV-H-"]), r)
        self.assertEqual(billing.number_head("W", "labs"), "INV-W-")
        self.assertEqual(billing.number_head("H", "labs-sg"), "INV-SG-")
        self.assertEqual(billing.format_number("INV-SG-", 0), "INV-SG-AA001")
        self.assertEqual(billing.format_number("INV-W-", 998), "INV-W-AA999")
        self.assertEqual(billing.format_number("INV-W-", 999), "INV-W-AB001")
        self.assertEqual(billing.format_number("INV-W-", 26 * 999), "INV-W-BA001")
        for n in (0, 998, 999, 5000, 26 * 999):
            self.assertEqual(billing.parse_number("INV-W-", billing.format_number("INV-W-", n)), n)
        s, r = call("/api/admin/numbers", {"run": "INV-R-", "next": "INV-R-AA120"}, role="Admin")
        self.assertEqual(next(x for x in r if x["run"] == "INV-R-")["next"], "INV-R-AA120")
        self.assertEqual(call("/api/admin/numbers", {"run": "INV-R-", "next": "INV-R-AA100"}, role="Admin")[0], 400)

    def test_different_quickbooks_company_than_the_connector_is_refused(self):
        call("/api/test/connector-realm", {"company": "labs", "realm_id": "999"}, role="Admin")
        try:
            num = call("/api/test/add-job", {})[1]["job_number"]
            price_all(num, {"qty": 1, "rate": "100", "qb_item_id": "201", "reason": "No template"})
            s, r = build_and_send([row(num, "Acme Marine")])
            self.assertEqual(r["status"], "send_failed", r)
            self.assertIn("different QuickBooks company", r["note"])
            self.assertIsNone(r["qb_invoice_id"])
            qb = call("/api/admin/quickbooks", role="Admin")[1]
            self.assertIn("different QuickBooks company", next(c for c in qb["companies"] if c["key"] == "labs")["realm_problem"])
        finally:
            call("/api/test/connector-realm", {"company": "labs", "realm_id": ""}, role="Admin")
        s, r = call(f"/api/invoices/{r['id']}/retry", {})
        self.assertEqual(r["status"], "confirmed", r)

    def test_invoice_not_in_usd_is_a_mismatch(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "100", "qb_item_id": "201", "reason": "No template"})
        call("/api/test/qb-currency-next", {}, role="Admin")
        s, r = build_and_send([row(num, "Acme Marine")])
        self.assertEqual(r["status"], "mismatch", r)
        self.assertTrue(any("SGD" in d for d in r["check_detail"]), r["check_detail"])
        self.assertIn(num, ready_numbers())   # not written back

    def test_singapore_company_sends_no_tax_code_and_tax_is_a_mismatch(self):
        from billing import qbo
        self.assertIsNone(billing.tax_code("labs-sg"))
        self.assertEqual(billing.tax_code("labs"), "NON")
        sent = {}
        real = qbo._fake_create
        qbo._fake_create = lambda company, inv, request_id: sent.update(inv) or real(company, inv, request_id)
        try:
            num = call("/api/test/add-job", {})[1]["job_number"]
            self.assertEqual(call(f"/api/jobs/{num}/company", {"company": "labs-sg"})[0], 200)
            price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "601", "reason": "No template"})
            s, r = build_and_send([row(num, "Acme Marine")])
        finally:
            qbo._fake_create = real
        self.assertEqual(r["status"], "confirmed", r)
        self.assertEqual((sent["tax_code"], sent["global_tax"]), (None, False))
        self.assertEqual(r["qb_total_cents"], r["total_cents"])

    def test_no_office_is_taxed_by_default(self):
        for company in ("labs", "labs-sg"):
            for office in ("H", "W", "R"):
                self.assertFalse(billing.office_taxable(company, office), (company, office))
        self.assertEqual(billing.line_tax_code("labs", "H"), "NON")

    def test_a_taxed_office_is_taxed_on_every_line_and_quickbooks_tax_is_accepted(self):
        from billing import qbo
        db.set_setting("taxable:labs:H", "1")              # if an admin ever turns tax on for an office
        self.addCleanup(db.run, "DELETE FROM settings WHERE key='taxable:labs:H'")
        self.assertTrue(billing.office_taxable("labs", "H"))
        self.assertFalse(billing.office_taxable("labs-sg", "H"))
        sent = {}
        real = qbo._fake_create
        qbo._fake_create = lambda company, inv, request_id: sent.update(inv) or real(company, inv, request_id)
        try:
            num = call("/api/test/add-job", {})[1]["job_number"]
            price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "201", "reason": "No template"})
            s, r = build_and_send([row(num, "Acme Marine")])
        finally:
            qbo._fake_create = real
        self.assertEqual(r["status"], "confirmed", r.get("check_detail"))
        self.assertEqual(sent["tax_code"], "TAX")
        self.assertTrue(sent["taxable"])
        self.assertGreater(len(sent["lines"]), 1)          # service and shipping both go out with TAX
        self.assertEqual(r["qb_tax_cents"], round(r["total_cents"] * 0.0825))
        self.assertEqual(r["qb_total_cents"], r["total_cents"] + r["qb_tax_cents"])

    def test_quickbooks_adding_tax_is_a_mismatch_and_void_releases_jobs(self):
        db.set_setting("taxable:labs:H", "0")             # as if Houston were not taxable
        try:
            call("/api/test/qb-tax-next", {})
            s, r = build_and_send([row("H26A012", "Gulf Shipping")])
        finally:
            db.run("DELETE FROM settings WHERE key='taxable:labs:H'")
        self.assertEqual(r["status"], "mismatch")
        self.assertTrue(any("sales tax" in d for d in r["check_detail"]), r["check_detail"])
        self.assertIn("H26A012", ready_numbers())      # nothing written to the job log
        s, r = call(f"/api/invoices/{r['id']}/void", {"reason": "Tax added by mistake"}, role="AccountingManager")
        self.assertEqual(r["status"], "voided")
        self.assertIsNone(queue()[("H26A012", "Gulf Shipping")]["invoice"])

    def test_timeout_then_retry_never_makes_a_duplicate(self):
        db.run("DELETE FROM job_prices WHERE job_number='H26A019'")
        call("/api/test/qb-fail-next", {})
        before = db.row("SELECT COUNT(*) AS n FROM fake_qbo")["n"]
        s, r = build_and_send([row("H26A019", "Acme Marine")])
        self.assertEqual(r["status"], "send_failed")
        s, r = call(f"/api/invoices/{r['id']}/retry", {})
        self.assertEqual(r["status"], "confirmed", r)
        self.assertEqual(db.row("SELECT COUNT(*) AS n FROM fake_qbo")["n"], before + 1)

    def test_job_log_change_after_submit_sends_it_back(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        rid = row(num, "Acme Marine")
        price_all(num, {"qty": 1, "rate": "700", "qb_item_id": "201", "reason": "No template"})
        s, inv = call("/api/invoices", {"rows": [rid]})
        call(f"/api/invoices/{inv['id']}/submit", {})
        data = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])
        data["costs"][0]["amount_cents"] += 500
        db.run("UPDATE fake_jobs SET data=? WHERE job_number=?", (json.dumps(data), num))
        s, r = call(f"/api/invoices/{inv['id']}/approve", {}, name="Bob", role="AccountingManager")
        self.assertEqual(s, 409)
        self.assertEqual(call(f"/api/invoices/{inv['id']}")[1]["status"], "draft")


class Supplemental(unittest.TestCase):
    def test_extra_test_after_invoicing_is_a_supplemental_invoice(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "400", "qb_item_id": "201", "reason": "No template"})
        s, orig = call("/api/invoices", {"rows": [row(num, "Acme Marine")]})
        orig = pick_costs(orig)
        self.assertEqual(call(f"/api/invoices/{orig['id']}/add-charge", {})[0], 409)   # not invoiced yet
        call(f"/api/invoices/{orig['id']}/submit", {})
        s, orig = call(f"/api/invoices/{orig['id']}/approve", {}, name="Bob", role="AccountingManager")
        self.assertEqual(orig["status"], "confirmed", orig)
        charge = {"job_number": num, "description": "Additional test: Sulfur", "qb_item_id": "201", "amount": "85"}
        self.assertEqual(call(f"/api/invoices/{orig['id']}/add-charge", dict(charge, amount="0"))[0], 400)
        s, sup = call(f"/api/invoices/{orig['id']}/add-charge", charge)
        self.assertEqual((s, sup["status"], sup["total_cents"], sup["parent_id"]), (200, "draft", 8500, orig["id"]), sup)
        s, sup = call(f"/api/invoices/{sup['id']}/add-charge", dict(charge, description="Additional test: Water", amount="40.50"))
        self.assertEqual(sup["total_cents"], 12550)
        s, sup = call(f"/api/invoices/{sup['id']}/remove-charge", {"position": 1})
        self.assertEqual(sup["total_cents"], 8500)
        self.assertFalse(sup["stale"])
        s, sup = call(f"/api/invoices/{sup['id']}/edit-charge", dict(charge, position=0, amount="95.25"))
        self.assertEqual((s, sup["total_cents"], sup["lines"][0]["amount_cents"]), (200, 9525, 9525), sup)
        self.assertEqual(call(f"/api/invoices/{sup['id']}/edit-charge", dict(charge, position=0, amount="0"))[0], 400)
        self.assertEqual(call(f"/api/invoices/{orig['id']}/edit-charge", dict(charge, position=0))[0], 409)
        s, sup = call(f"/api/invoices/{sup['id']}/edit-charge", dict(charge, position=0))   # back to 85
        call(f"/api/invoices/{sup['id']}/submit", {})
        self.assertEqual(call(f"/api/invoices/{sup['id']}/approve", {})[0], 403)
        s, sup = call(f"/api/invoices/{sup['id']}/approve", {}, name="Bob", role="AccountingManager")
        self.assertEqual(sup["status"], "confirmed", sup)
        self.assertNotEqual(sup["qb_doc_number"], orig["qb_doc_number"])
        self.assertTrue(sup["qb_doc_number"].startswith("INV-H-"))
        self.assertEqual(sup["lines"][0]["description"], f"{num} Additional test: Sulfur")
        cust = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])["customers"][0]
        self.assertEqual(cust["qb_invoice"], orig["qb_doc_number"])          # main invoice # unchanged
        self.assertEqual([x["invoice_number"] for x in cust["supplemental_invoices"]], [sup["qb_doc_number"]])
        o = call(f"/api/invoices/{orig['id']}")[1]
        self.assertEqual((o["status"], o["total_cents"], len(o["supplements"])), ("confirmed", orig["total_cents"], 1))
        s, sup = call(f"/api/invoices/{sup['id']}/void", {"reason": "Customer cancelled the test"}, role="AccountingManager")
        cust = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])["customers"][0]
        self.assertEqual((cust["qb_invoice"], cust["supplemental_invoices"]), (orig["qb_doc_number"], []))


class QuickBooksCheck(unittest.TestCase):
    def test_changes_in_quickbooks_are_found_and_void_clears_job_log(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "400", "qb_item_id": "201", "reason": "No template"})
        s, r = build_and_send([row(num, "Gulf Shipping")])
        self.assertEqual(r["status"], "confirmed", r)
        call("/api/test/qb-edit", {"invoice_id": r["id"], "add_cents": 2500})
        call("/api/test/qb-manual", {"company": "labs", "job_number": "H26A021"})
        result = call("/api/admin/check-now", {}, role="Admin")[1]
        self.assertGreaterEqual(result["new_differences"], 2)
        kinds = {c["kind"] for c in call("/api/changes")[1]}
        self.assertTrue({"changed", "outside"} <= kinds)
        s, v = call(f"/api/invoices/{r['id']}/void", {"reason": "Edited in QuickBooks, re-issue"}, role="AccountingManager")
        self.assertEqual(v["status"], "voided")
        self.assertIsNone(queue()[(num, "Gulf Shipping")]["invoice"])
        self.assertTrue(all(c["invoice_id"] != r["id"] for c in call("/api/changes")[1]))


class Prices(unittest.TestCase):
    def test_invoice_date_defaults_to_approval_day_and_can_be_set(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "100", "qb_item_id": "201", "reason": "No template"})
        s, inv = call("/api/invoices", {"rows": [row(num, "Acme Marine")]})
        inv = pick_costs(inv)
        self.assertEqual(call(f"/api/invoices/{inv['id']}/date", {"date": "2020-01-01"})[0], 400)
        s, inv = call(f"/api/invoices/{inv['id']}/date", {"date": "2026-11-20"})
        self.assertEqual(inv["invoice_date"], "2026-11-20")
        call(f"/api/invoices/{inv['id']}/submit", {})
        s, r = call(f"/api/invoices/{inv['id']}/approve", {}, name="Bob", role="AccountingManager")
        self.assertEqual(r["status"], "confirmed", r)
        from billing import qbo
        qb = qbo.get_invoice(r["company"], r["qb_invoice_id"])
        self.assertEqual(qb["txn_date"], "2026-11-20")
        # Left empty, it is the approval day in Pacific time.
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "100", "qb_item_id": "201", "reason": "No template"})
        s, r = build_and_send([row(num, "Acme Marine")])
        self.assertEqual(r["invoice_date"], billing.today_local().isoformat())

    def test_job_with_several_billing_lines(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        lines = [{"qb_item_id": "200", "description": "Sampling", "qty": 1, "rate": "450"},
                 {"qb_item_id": "204", "description": "Lab analysis", "qty": 3, "rate": "85"},
                 {"qb_item_id": "209", "description": "Certificate of analysis", "qty": 1, "rate": "25"}]
        self.assertEqual(price_all(num, {"lines": [dict(lines[0], qb_item_id="")], "reason": "x"})[0], 400)
        s, r = price_all(num, {"lines": lines, "reason": "Customer asked for 3 tests"})
        self.assertEqual(s, 200, r)
        q = queue()[(num, "Acme Marine")]
        self.assertEqual(len(q["price"]["lines"]), 3)
        self.assertEqual(q["price"]["total_cents"], 45000 + 25500 + 2500)
        s, inv = call("/api/invoices", {"rows": [q["row_id"]]})
        service = [l for l in inv["lines"] if l["kind"] == "service"]
        self.assertEqual([l["qb_item_id"] for l in service], ["200", "204", "209"])
        self.assertEqual([l["amount_cents"] for l in service], [22500, 12750, 1250])     # 50% share of each line
        self.assertEqual(service[1]["description"], f"{num} Lab analysis - Sample and testing")   # + job description (Ed, 2026-12-03)   # exactly as entered (Ed, 2026-12-02)

    def test_new_price_ends_the_open_one(self):
        body = {"register_id": 2, "company": "labs", "scope_id": 3, "qb_item_id": "202", "unit": "per job", "rate": "1000",
                "eff_from": "2026-01-01"}
        self.assertEqual(call("/api/prices", body)[0], 200)
        self.assertEqual(call("/api/prices", dict(body, rate="1100", eff_from="2026-07-01"))[0], 200)
        lines = call("/api/prices?register_id=2&company=labs")[1]
        old = next(l for l in lines if l["rate_cents"] == 100000)
        self.assertEqual(old["eff_to"], "2026-06-30")
        s, r = call("/api/prices", dict(body, rate="900", eff_from="2026-03-01", eff_to="2026-04-01"))
        self.assertEqual(s, 400)
        self.assertEqual(call("/api/prices", body, role="Manager", offices="H")[0], 403)

    def test_admin_deletes_an_unused_price(self):
        body = {"register_id": 3, "company": "labs", "scope_id": 3, "qb_item_id": "202", "unit": "per job", "rate": "500",
                "eff_from": "2026-01-01"}
        self.assertEqual(call("/api/prices", body)[0], 200)
        line = call("/api/prices?register_id=3&company=labs")[1][0]
        self.assertEqual(call(f"/api/prices/{line['id']}/delete", {})[0], 403)               # Accounting may not
        self.assertEqual(call(f"/api/prices/{line['id']}/delete", {}, role="Admin")[0], 200)
        self.assertEqual(call("/api/prices?register_id=3&company=labs")[1], [])
        self.assertEqual(call(f"/api/prices/{line['id']}/delete", {}, role="Admin")[0], 404)



class CountryLocation(unittest.TestCase):
    def test_labs_sg_location_and_port_come_from_the_job_log(self):
        from billing import joblog
        both = "Accounting+AccountingManager"
        nums = [call("/api/test/add-job", {})[1]["job_number"] for _ in range(2)]
        for n, where in zip(nums, ["  china ", "Malaysia"]):
            call(f"/api/jobs/{n}/company", {"company": "labs-sg"})
            job = joblog._fake(n)
            job.update(location=where, port="Tanjung Pelepas", installation=None, installation_id=None)
            joblog._fake_save(job)
            price_all(n, {"qty": 1, "rate": "250", "qb_item_id": "601", "reason": "Quoted"})
        joblog.forget()
        q = queue()
        self.assertEqual(q[(nums[1], "Acme Marine")]["location"], "Malaysia")
        s, r = call("/api/invoices", {"rows": [row(nums[0], "Acme Marine"), row(nums[1], "Acme Marine")]}, role=both)
        self.assertEqual(s, 400)
        self.assertIn("one country", r["error"])
        s, inv = call("/api/invoices", {"rows": [row(nums[0], "Acme Marine")]}, role=both)
        self.assertEqual(s, 201, inv)
        self.assertEqual((inv["location_name"], inv["installation"]), ("China", "Tanjung Pelepas"))

    def test_labs_sg_needs_a_country_and_quickbooks_gets_it(self):
        from billing import qbo
        both = "Accounting+AccountingManager"
        num = call("/api/test/add-job", {})[1]["job_number"]
        call(f"/api/jobs/{num}/company", {"company": "labs-sg"})
        price_all(num, {"qty": 1, "rate": "250", "qb_item_id": "601", "reason": "Quoted"})
        s, inv = call("/api/invoices", {"rows": [row(num, "Acme Marine")]}, role=both)
        inv = pick_costs(inv, role=both)
        self.assertEqual(s, 201, inv)
        self.assertTrue(inv["country_location"])
        names = [l["name"] for l in inv["countries"]]
        self.assertIn("China", names)
        self.assertNotIn("Houston", names)
        # Discounts are for labs only (Ed, 2026-12-03).
        self.assertFalse(inv["discount_allowed"])
        self.assertEqual(call(f"/api/invoices/{inv['id']}/discount", {"kind": "pct", "value": "10"}, role=both)[0], 400)
        self.assertEqual(call(f"/api/invoices/{inv['id']}/discount", {"kind": "pct", "value": ""}, role=both)[0], 200)
        call(f"/api/invoices/{inv['id']}/submit", {}, role=both)
        s, r = call(f"/api/invoices/{inv['id']}/approve", {}, role=both)
        self.assertEqual((s, r.get("code")), (400, "needs_country"), r)
        call(f"/api/invoices/{inv['id']}/send-back", {"note": "Pick the country"}, role=both)
        china = next(l["id"] for l in inv["countries"] if l["name"] == "China")
        s, inv = call(f"/api/invoices/{inv['id']}/location", {"location_id": china}, role=both)
        self.assertEqual(inv["location_name"], "China")
        call(f"/api/invoices/{inv['id']}/submit", {}, role=both)
        s, r = call(f"/api/invoices/{inv['id']}/approve", {}, role=both)
        self.assertEqual(r["status"], "confirmed", r.get("check_detail"))
        stored = qbo.get_invoice("labs-sg", r["qb_invoice_id"])
        self.assertEqual(stored["location_id"], china)
        # Someone changes the location in QuickBooks: the check flags it.
        stored["location_id"] = next(l["id"] for l in inv["countries"] if l["name"] == "USA")
        qbo._fake_save("labs-sg", stored)
        s, r = call(f"/api/invoices/{r['id']}/recheck", {}, role=both)
        self.assertEqual(r["status"], "mismatch", r)
        self.assertTrue(any("Location" in d for d in r["check_detail"]), r["check_detail"])

    def test_accounting_picks_the_item_for_each_cost(self):
        from billing import billing as b
        self.assertEqual(b.location("labs", "W")["qb_location_name"], "LA")
        num = call("/api/test/add-job", {})[1]["job_number"]      # comes with a Shipping cost
        price_all(num, {"qty": 1, "rate": "250", "qb_item_id": "201", "reason": "Quoted"})
        s, inv = call("/api/invoices", {"rows": [row(num, "Acme Marine")]})
        self.assertEqual(s, 201, inv)
        cost = next(l for l in inv["lines"] if l["kind"] == "cost")
        self.assertIsNone(cost["qb_item_id"])
        s, r = call(f"/api/invoices/{inv['id']}/submit", {})
        self.assertEqual((s, r.get("code")), (400, "needs_item"), r)
        ship = next(i for i in inv["items"] if i["name"] == "Shipping")
        s, inv = call(f"/api/invoices/{inv['id']}/cost-item",
                      {"job_number": num, "cost_id": cost["cost_id"], "qb_item_id": ship["id"]})
        self.assertEqual(s, 200, inv)
        self.assertEqual(next(l for l in inv["lines"] if l["kind"] == "cost")["qb_item_name"], "Shipping")
        # The pick survives a refresh from the job log.
        s, inv = call(f"/api/invoices/{inv['id']}/refresh", {})
        self.assertEqual(next(l for l in inv["lines"] if l["kind"] == "cost")["qb_item_name"], "Shipping")
        s, r = call(f"/api/invoices/{inv['id']}/submit", {})
        self.assertEqual(s, 200, r)
        call(f"/api/invoices/{inv['id']}/send-back", {"note": "test"}, role="AccountingManager")
        call(f"/api/invoices/{inv['id']}/cancel", {"reason": "test"})

    def test_customer_ref_goes_to_the_quickbooks_po_field(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "250", "qb_item_id": "201", "reason": "Quoted"})
        s, inv = build_and_send([row(num, "Acme Marine")])
        self.assertEqual(s, 200, inv)
        self.assertIn("Customer ref # / PO: PO-4471", inv["memo"])
        sent = json.loads(db.row("SELECT data FROM fake_qbo WHERE company='labs' ORDER BY id DESC LIMIT 1")["data"])
        self.assertEqual(sent["custom_fields"]["1"], "PO-4471")      # P.O.#/ Order#
        self.assertEqual(sent["custom_fields"]["2"], "Houston")      # Location = the office
        s, q = call("/api/admin/quickbooks", role="Admin")
        labs = next(c for c in q["companies"] if c["key"] == "labs")
        self.assertEqual(labs["fields"]["po"]["name"], "P.O.#/ Order#")
        self.assertEqual(labs["field_names"]["installation"], "Installation/Port")

    def test_office_location_value_and_installation_fill_the_printed_fields(self):
        from billing import joblog
        a = call("/api/test/add-job", {})[1]["job_number"]
        b = call("/api/test/add-job", {})[1]["job_number"]
        for num, inst in ((a, "Shell Deer Park"), (b, "Kinder Morgan Galena Park")):
            data = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])
            data["installation"] = inst
            joblog._fake_save(data)
            price_all(num, {"qty": 1, "rate": "100", "qb_item_id": "201", "reason": "Quoted"})
        joblog.forget()
        s, r = call("/api/invoices", {"rows": [row(a, "Acme Marine"), row(b, "Acme Marine")]})
        self.assertEqual(s, 400)
        self.assertIn("one installation", r["error"])
        s, r = call("/api/admin/quickbooks", {"company": "labs", "tax_code": "none", "global_tax": False, "locations": {},
                                               "cost_items": {}, "location_values": {"H": "Houston "}}, role="Admin")
        self.assertEqual(s, 200, r)
        s, inv = build_and_send([row(a, "Acme Marine")])
        self.assertEqual(s, 200, inv)
        self.assertEqual(inv["status"], "confirmed", inv)
        sent = json.loads(db.row("SELECT data FROM fake_qbo WHERE company='labs' ORDER BY id DESC LIMIT 1")["data"])
        self.assertEqual(sent["custom_fields"]["2"], "Houston ")
        self.assertEqual(sent["custom_fields"]["3"], "Shell Deer Park")

    def test_a_dropdown_field_is_left_blank_instead_of_blocking_the_invoice(self):
        from billing import joblog
        num = call("/api/test/add-job", {})[1]["job_number"]
        data = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])
        data["installation_id"], data["installation"] = 31, "Chemoil Carson"
        joblog._fake_save(data)
        joblog.forget()
        price_all(num, {"qty": 1, "rate": "100", "qb_item_id": "201", "reason": "Quoted"})
        db.set_setting("fake_dropdown_ids", "3")   # Installation/Port is a dropdown in this QuickBooks file
        try:
            s, inv = build_and_send([row(num, "Acme Marine")])
        finally:
            db.set_setting("fake_dropdown_ids", "")
        self.assertEqual(s, 200, inv)
        self.assertEqual(inv["status"], "confirmed", inv)
        sent = json.loads(db.row("SELECT data FROM fake_qbo WHERE company='labs' ORDER BY id DESC LIMIT 1")["data"])
        self.assertNotIn("3", sent["custom_fields"])
        self.assertEqual(sent["custom_fields"]["1"], "PO-4471")
        self.assertIn("Printed field left blank", [e["action"] for e in inv["events"]])
        self.assertTrue(qbo.is_dropdown("labs", "3"))
        # A dropdown takes its option number: the labs printed Location (Ed 2026-12-02).
        db.set_setting("qb_dropdown:labs:2", "Location")
        self.assertFalse(qbo.sendable("labs", "2", "Houston"))
        self.assertTrue(qbo.sendable("labs", "2", " 4 "))
        self.assertTrue(qbo.sendable("labs", "1", "PO-1"))
        db.run("DELETE FROM settings WHERE key=?", ("qb_dropdown:labs:2",))
        db.run("DELETE FROM settings WHERE key=?", ("qb_dropdown:labs:3",))

    def test_installation_id_decides_which_jobs_share_an_invoice(self):
        from billing import joblog
        nums = [call("/api/test/add-job", {})[1]["job_number"] for _ in range(3)]
        for num, (iid, name) in zip(nums, ((7, "Main Dock"), (8, "Main Dock"), (7, "Main Dock"))):
            data = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])
            data["installation_id"], data["installation"] = iid, name
            joblog._fake_save(data)
            price_all(num, {"qty": 1, "rate": "100", "qb_item_id": "201", "reason": "Quoted"})
        joblog.forget()
        self.assertEqual(queue()[(nums[0], "Acme Marine")]["installation"], "Main Dock")
        s, r = call("/api/invoices", {"rows": [row(nums[0], "Acme Marine"), row(nums[1], "Acme Marine")]})
        self.assertEqual(s, 400)
        self.assertIn("one installation", r["error"])
        s, inv = call("/api/invoices", {"rows": [row(nums[0], "Acme Marine"), row(nums[2], "Acme Marine")]})
        self.assertEqual(s, 201, inv)
        self.assertEqual(inv["installation"], "Main Dock")
        call(f"/api/invoices/{inv['id']}/cancel", {"reason": "test"})

    def test_labs_keeps_the_office_location(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "250", "qb_item_id": "201", "reason": "Quoted"})
        s, inv = call("/api/invoices", {"rows": [row(num, "Acme Marine")]})
        self.assertFalse(inv["country_location"])
        self.assertEqual(inv["location_name"], "Houston")
        call(f"/api/invoices/{inv['id']}/cancel", {"reason": "test"})


class Currency(unittest.TestCase):
    def test_sgd_customer_is_priced_and_invoiced_in_sgd(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        self.assertEqual(call(f"/api/jobs/{num}/company", {"company": "labs-sg"})[0], 200)
        reg = queue()[(num, "Acme Marine")]["register_id"]
        # Priced while the customer was still USD, then the customer turns out to be billed in SGD.
        price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "601", "reason": "Quoted"})
        db.set_setting(f"fake_currency:{reg}:labs-sg", "SGD")
        try:
            s, r = call("/api/invoices", {"rows": [row(num, "Acme Marine")]})
            self.assertEqual((s, r.get("code")), (400, "currency"), r)
            price_all(num, {"qty": 1, "rate": "400", "qb_item_id": "601", "reason": "Quoted in SGD"})
            q = queue()[(num, "Acme Marine")]
            self.assertEqual(q["price"]["currency"], "SGD")
            s, r = build_and_send([row(num, "Acme Marine")])
        finally:
            db.run("DELETE FROM settings WHERE key=?", (f"fake_currency:{reg}:labs-sg",))
        self.assertEqual(r["status"], "confirmed", r.get("check_detail"))
        self.assertEqual(r["currency"], "SGD")
        self.assertEqual(r["lines"][0]["amount_cents"], 20000)
        self.assertIsNone(r["qb_tax_cents"] or None)          # labs-sg: no tax
        rep = call("/api/reports")[1]
        self.assertTrue(any(g["currency"] == "SGD" for g in rep["billed"]["rows"]))

    def test_office_default_prices_do_not_fill_in_for_sgd_customers(self):
        from billing import prices
        self.assertEqual(prices.lookup_all(None, "H", "labs", 1, "2026-11-01", "SGD"), [])
        self.assertTrue(prices.lookup_all(None, "H", "labs", 1, "2026-11-01", "USD"))


class PerCustomerPrices(unittest.TestCase):
    """Ed, 2026-12-02: each customer on a split job has its own price; a draft's lines can be changed; one discount."""

    def _rows(self, num):
        return {r["customer_name"]: r for r in call("/api/queue?refresh=1")[1] if r["job_number"] == num}

    def test_each_customer_has_its_own_price(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        rows = self._rows(num)
        self.assertEqual(len(rows), 2)
        s, r = call(f"/api/jobs/{num}/price", {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling",
                                               "row_id": rows["Acme Marine"]["row_id"]})
        self.assertEqual(s, 200, r)
        s, r = call(f"/api/jobs/{num}/price", {"qty": 1, "rate": "200", "qb_item_id": "200", "description": "Sampling",
                                               "row_id": rows["Gulf Shipping"]["row_id"]})
        self.assertEqual(s, 200, r)
        self.assertEqual(call(f"/api/jobs/{num}/price", {"qty": 1, "rate": "200", "qb_item_id": "200"})[0], 400)  # which one?
        rows = self._rows(num)
        a, g = rows["Acme Marine"], rows["Gulf Shipping"]
        self.assertEqual((a["price"]["total_cents"], g["price"]["total_cents"]), (30000, 20000))
        s, inv = call("/api/invoices", {"rows": [a["row_id"]]})
        self.assertEqual(s, 201, inv)
        service = [l for l in inv["lines"] if l["kind"] == "service"]
        self.assertEqual([(l["description"], l["amount_cents"]) for l in service], [(f"{num} Sampling - Sample and testing", 15000)])
        s, gi = call("/api/invoices", {"rows": [g["row_id"]]})
        self.assertEqual([l["amount_cents"] for l in gi["lines"] if l["kind"] == "service"], [10000])
        call(f"/api/invoices/{gi['id']}/cancel", {})

        # Change the line on the draft: kept for this customer only, and kept when the draft is refreshed.
        pos = service[0]["position"]
        s, inv = call(f"/api/invoices/{inv['id']}/edit-line", {"position": pos, "description": "Bunker sampling",
                                                                "qb_item_id": "204", "amount": "140"})
        self.assertEqual(s, 200, inv)
        line = next(l for l in inv["lines"] if l["position"] == pos)
        self.assertEqual((line["description"], line["qb_item_id"], line["amount_cents"]), (f"{num} Bunker sampling - Sample and testing", "204", 14000))
        # Saving the line as shown (with the job description) doesn't add the job description twice.
        s, inv = call(f"/api/invoices/{inv['id']}/edit-line", {"position": pos, "description": line["description"],
                                                                "qb_item_id": "204", "amount": "140"})
        self.assertEqual(next(l for l in inv["lines"] if l["position"] == pos)["description"],
                         f"{num} Bunker sampling - Sample and testing")
        s, inv = call(f"/api/invoices/{inv['id']}/refresh", {})
        self.assertEqual(next(l for l in inv["lines"] if l["kind"] == "service")["amount_cents"], 14000)
        self.assertEqual(self._rows(num)["Gulf Shipping"]["price"]["total_cents"], 20000)

        # A cost line can be changed too.
        inv = pick_costs(inv)
        cost = next((l for l in inv["lines"] if l["kind"] == "cost"), None)
        if cost:
            s, inv = call(f"/api/invoices/{inv['id']}/edit-line", {"position": cost["position"], "description": "Courier",
                                                                    "qb_item_id": cost["qb_item_id"], "amount": "12.50"})
            self.assertEqual(s, 200, inv)
            c = next(l for l in inv["lines"] if l["kind"] == "cost" and l["cost_id"] == cost["cost_id"])
            self.assertEqual((c["description"], c["amount_cents"]), (f"{num} Courier", 1250))

        # 10% discount: QuickBooks gets it and the read-back matches.
        s, inv = call(f"/api/invoices/{inv['id']}/discount", {"kind": "pct", "value": "10"})
        self.assertEqual(s, 200, inv)
        sub = sum(l["amount_cents"] for l in inv["lines"])
        self.assertEqual((inv["subtotal_cents"], inv["discount_cents"], inv["total_cents"]),
                         (sub, (sub + 5) // 10, sub - (sub + 5) // 10))
        self.assertEqual(call(f"/api/invoices/{inv['id']}/discount", {"kind": "amt", "value": f"{sub / 100:.2f}"})[0], 200)
        self.assertEqual(call(f"/api/invoices/{inv['id']}/discount", {"kind": "amt", "value": f"{(sub + 1) / 100:.2f}"})[0], 400)
        self.assertEqual(call(f"/api/invoices/{inv['id']}/discount", {"kind": "pct", "value": "101"})[0], 400)
        s, inv = call(f"/api/invoices/{inv['id']}/discount", {"kind": "amt", "value": "25"})
        self.assertEqual(inv["total_cents"], sub - 2500)
        s, inv = call(f"/api/invoices/{inv['id']}/submit", {})
        self.assertEqual(s, 200, inv)
        s, inv = call(f"/api/invoices/{inv['id']}/approve", {}, name="Bob", role="AccountingManager")
        self.assertEqual((inv["status"], inv["qb_total_cents"]), ("confirmed", sub - 2500), inv.get("check_detail"))

    def test_share_can_be_changed_per_line(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        a = self._rows(num)["Acme Marine"]   # 50% in the job log
        lines = [{"qb_item_id": "200", "qty": 1, "rate": "300", "description": "Sampling"},              # job log 50%
                 {"qb_item_id": "201", "qty": 1, "rate": "500", "description": "Analysis", "share": "100"}]
        s, r = call(f"/api/jobs/{num}/price", {"row_id": a["row_id"], "lines": lines})
        self.assertEqual(s, 200, r)
        q = self._rows(num)["Acme Marine"]
        self.assertEqual([l["share_pct"] for l in q["price"]["lines"]], [None, 100.0])
        s, inv = call("/api/invoices", {"rows": [a["row_id"]]})
        self.assertEqual(s, 201, inv)
        service = [(l["amount_cents"], l["share_pct"]) for l in inv["lines"] if l["kind"] == "service"]
        self.assertEqual(service, [(15000, 50.0), (50000, 100.0)])
        bad = [dict(lines[0], share="120")]
        self.assertEqual(call(f"/api/jobs/{num}/price", {"row_id": a["row_id"], "lines": bad})[0], 400)
        call(f"/api/invoices/{inv['id']}/cancel", {})


class CustomJobNumbers(unittest.TestCase):
    """Job log 2026-12-02: custom job numbers that don't follow OYYNNNN (letters, digits, dashes)."""

    def test_custom_job_number_prices_and_bills(self):
        import json
        from billing import joblog
        num = call("/api/test/add-job", {})[1]["job_number"]
        data = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])
        custom = "ACME-" + num[-3:] + "-X"
        data["job_number"] = custom
        db.run("DELETE FROM fake_jobs WHERE job_number=?", (num,))
        joblog._fake_save(data)
        joblog.forget()
        s, r = price_all(custom, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        self.assertEqual(s, 200, r)
        s, inv = build_and_send([row(custom, "Acme Marine")])
        self.assertEqual((s, inv["status"]), (200, "confirmed"), inv.get("check_detail"))
        self.assertIn(custom, inv["memo"])
        self.assertTrue(any(l["description"].startswith(custom + " ") for l in inv["lines"]))
        billing._custom_jobs["at"] = 0
        self.assertEqual(billing.jobs_mentioned(f"{custom} Sampling, W26A001 test"), {custom, "W26A001"})
        self.assertEqual(billing.jobs_mentioned(f"{custom}-2 other"), set())

    def test_job_reports(self):
        """Ed, 2026-12-04: reports uploaded on a job show in billing; the PDF opens from storage via a short-lived link."""
        import json
        from billing import joblog
        num = call("/api/test/add-job", {})[1]["job_number"]
        data = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])
        data["reports"] = [{"id": 7, "name": f"{num} COA 1.pdf", "type": "COA"}, {"id": 8, "name": f"{num} Other 1.pdf", "type": "Other"}]
        joblog._fake_save(data)
        joblog.forget()
        r = queue()[(num, "Acme Marine")]
        self.assertEqual([x["type"] for x in r["reports"]], ["COA", "Other"])
        self.assertNotIn("url", r["reports"][0])                       # no links in the list
        s, got = call(f"/api/jobs/{num}/reports")
        self.assertEqual(s, 200, got)
        self.assertEqual([x["name"] for x in got["reports"]], [f"{num} COA 1.pdf", f"{num} Other 1.pdf"])
        self.assertTrue(all(x["url"] for x in got["reports"]))
        self.assertEqual(call(f"/api/jobs/{num}/reports", offices="R")[0], 403)   # other office
        self.assertEqual(call("/api/jobs/NOPE999/reports")[0], 404)
        price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        s, draft = call("/api/invoices", {"rows": [row(num, "Acme Marine")]})
        self.assertEqual(draft["job_reports"], {num: 2})

    def test_supplemental_job_notes_parent_invoice(self):
        """Ed, 2026-12-03: a supplemental job (26-W-A001.1) is billed as a new invoice that notes the parent's invoice."""
        import json
        from billing import joblog
        parent = call("/api/test/add-job", {})[1]["job_number"]
        price_all(parent, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        s, first = build_and_send([row(parent, "Acme Marine")])
        self.assertEqual(first["status"], "confirmed")
        num = call("/api/test/add-job", {})[1]["job_number"]
        data = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])
        data.update(job_number=parent + ".1", parent_job_number=parent)
        db.run("DELETE FROM fake_jobs WHERE job_number=?", (num,))
        joblog._fake_save(data)
        joblog.forget()
        supp = parent + ".1"
        price_all(supp, {"qty": 1, "rate": "120", "qb_item_id": "200", "description": "Extra test"})
        s, draft = call("/api/invoices", {"rows": [row(supp, "Acme Marine")]})
        self.assertEqual(s, 201, draft)
        self.assertIn(f"Supplement to {parent}, invoice {first['qb_doc_number']}", draft["memo"])
        s, inv = build_and_send([row(supp, "Gulf Shipping")])
        self.assertEqual(inv["status"], "confirmed")
        self.assertNotEqual(inv["qb_doc_number"], first["qb_doc_number"])   # a new invoice
        self.assertIn(f"Supplement to {parent}, invoice", inv["memo"])
        s, again = call(f"/api/invoices/{first['id']}")
        self.assertEqual((again["status"], again["total_cents"]), ("confirmed", first["total_cents"]))   # original untouched

    def test_job_number_with_a_dot_prices_and_bills(self):
        """Ed, 2026-12-03: custom job numbers like 65656.1."""
        import json
        from billing import joblog
        num = call("/api/test/add-job", {})[1]["job_number"]
        data = json.loads(db.row("SELECT data FROM fake_jobs WHERE job_number=?", (num,))["data"])
        base = "65" + num[-3:]
        dotted = base + ".1"
        data["job_number"] = dotted
        db.run("DELETE FROM fake_jobs WHERE job_number=?", (num,))
        joblog._fake_save(data)
        joblog.forget()
        s, r = price_all(dotted, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        self.assertEqual(s, 200, r)
        s, inv = build_and_send([row(dotted, "Acme Marine")])
        self.assertEqual((s, inv["status"]), (200, "confirmed"), inv.get("check_detail"))
        self.assertIn(dotted, inv["memo"])
        self.assertTrue(any(l["description"].startswith(dotted + " ") for l in inv["lines"]))
        billing._custom_jobs["at"] = 0
        billing.custom_job_numbers()
        billing._custom_jobs["numbers"].add(base)       # a plain 65xxx job too
        self.assertEqual(billing.jobs_mentioned(f"{dotted} Sampling"), {dotted})
        self.assertEqual(billing.jobs_mentioned(f"Re job {base}."), {base})
        self.assertEqual(billing.jobs_mentioned(f"{dotted}.2 other"), set())
        billing._custom_jobs["at"] = 0

    def test_lines_carry_job_date_as_service_date(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        s, inv = build_and_send([row(num, "Acme Marine")])
        self.assertEqual(inv["status"], "confirmed", inv.get("check_detail"))
        day = inv["lines"][0]["service_date"]
        self.assertTrue(day)
        qb = qbo.get_invoice(inv["company"], inv["qb_invoice_id"])
        self.assertEqual([l["service_date"] for l in qb["lines"]], [day] * len(qb["lines"]))

    def test_job_list_runs_only_for_standard_numbers(self):
        self.assertEqual(billing.job_list(["W26A001", "W26A002", "W26A003"]), "W26A001-W26A003")
        self.assertEqual(billing.job_list(["AB-101", "AB-102", "AB-103"]), "AB-101, AB-102, AB-103")
        # Ed, 2026-12-02: new job number form YY-O-LNNN
        self.assertTrue(billing.JOB_NUMBER.fullmatch("26-W-A001"))
        self.assertEqual(billing.job_list(["26-W-A001", "26-W-A002", "26-W-A003"]), "26-W-A001-26-W-A003")
        self.assertEqual(billing.jobs_mentioned("26-W-A001 Sampling"), {"26-W-A001"})


class AllowedItems(unittest.TestCase):
    """Ed, 2026-12-02: an Admin limits which QuickBooks products/services billing offers, per company."""

    def tearDown(self):
        db.run("DELETE FROM settings WHERE key='allowed_items:labs'")

    def test_admin_pick_list_limits_items(self):
        url = "/api/admin/quickbooks"
        allv = call("/api/items?company=labs")[1]
        self.assertGreater(len(allv), 2)
        self.assertEqual(call(url, {"company": "labs", "allowed_items": ["200"]})[0], 403)          # Admin only
        s, r = call(url, {"company": "labs", "allowed_items": ["200", "209"]}, role="Admin")
        self.assertEqual(s, 200, r)
        self.assertEqual({i["id"] for i in call("/api/items?company=labs")[1]}, {"200", "209"})
        num = call("/api/test/add-job", {})[1]["job_number"]
        s, e = price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "201", "description": "x"})
        self.assertEqual(s, 400, e)
        self.assertEqual(price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "x"})[0], 200)
        self.assertEqual(call(url, {"company": "labs", "allowed_items": []}, role="Admin")[0], 400)
        s, r = call(url, {"company": "labs", "allowed_items": None}, role="Admin")
        self.assertEqual(len(call("/api/items?company=labs")[1]), len(allv))


class SentInvoiceChanges(unittest.TestCase):
    """Ed, 2026-12-02: change an invoice already in QuickBooks from billing (same invoice and number)."""

    def _sent(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        s, inv = build_and_send([row(num, "Acme Marine")])
        self.assertEqual(inv["status"], "confirmed", inv.get("check_detail"))
        return num, inv

    def test_quick_change_goes_straight_to_quickbooks(self):
        num, inv = self._sent()
        url = f"/api/invoices/{inv['id']}/change-sent"
        body = {"invoice_date": "2026-11-15", "customer_ref": "PO-777", "reason": "Customer asked"}
        self.assertEqual(call(url, body)[0], 403)                                  # Accounting can't
        mgr = {"name": "Bob", "role": "AccountingManager"}
        self.assertEqual(call(url, dict(body, reason=""), **mgr)[0], 400)           # a reason is needed
        s, r = call(url, body, **mgr)
        self.assertEqual(s, 200, r)
        self.assertEqual((r["status"], r["invoice_date"], r["customer_ref"]), ("confirmed", "2026-11-15", "PO-777"))
        self.assertEqual(r["qb_doc_number"], inv["qb_doc_number"])
        qb = qbo.get_invoice(r["company"], r["qb_invoice_id"])
        self.assertEqual(qb["txn_date"], "2026-11-15")
        self.assertIn("Customer ref # / PO: PO-777", r["memo"])
        self.assertTrue(any(e["action"] == "Changed in QuickBooks from billing" for e in r["events"]))
        self.assertEqual(call(url, body, **mgr)[0], 400)                            # nothing changed

    def test_hold_for_po(self):
        """Ed, 2026-12-03: Hold for PO after approval; printing off; lifts when the P.O. changes or by hand."""
        num, inv = self._sent()
        base = f"/api/invoices/{inv['id']}"
        self.assertEqual(call(base + "/po-hold", {"note": "waiting"}, role="Manager")[0], 403)
        s, r = call(base + "/po-hold", {"note": "Revised PO from Acme"})
        self.assertEqual(s, 200, r)
        self.assertEqual((r["status"], r["status_label"], r["po_hold_note"]), ("confirmed", "Hold for PO", "Revised PO from Acme"))
        self.assertFalse(r["can"]["print"])
        self.assertTrue(r["can"]["po_release"])
        self.assertEqual(call(base + "/po-hold", {})[0], 403)                      # already on hold
        self.assertEqual(self._get(base + "/pdf")[0], 400)                         # no printing on hold
        held = call("/api/invoices?status=po_hold")[1]
        self.assertIn(inv["id"], [x["id"] for x in held])
        # Changing the P.O. lifts the hold.
        mgr = {"name": "Bob", "role": "AccountingManager"}
        s, r = call(base + "/change-sent", {"customer_ref": "PO-REV2", "reason": "Revised PO"}, **mgr)
        self.assertEqual(s, 200, r)
        self.assertIsNone(r["po_hold_at"])
        self.assertTrue(r["can"]["print"])
        self.assertTrue(any(e["action"] == "Hold for PO released" for e in r["events"]))
        # Or released by hand.
        call(base + "/po-hold", {})
        s, r = call(base + "/po-release", {})
        self.assertEqual((s, r["po_hold_at"], r["status_label"]), (200, None, "Confirmed"))
        self.assertEqual(call(base + "/po-release", {})[0], 403)

    def _get(self, path):
        import urllib.request
        req = urllib.request.Request(BASE + path, headers={"X-Test-Role": "Accounting", "X-Test-Offices": "H,W,R", "X-Test-Name": "Ann"})
        try:
            with opener.open(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()

    def test_custom_number_on_draft(self):
        import time
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        s, inv = call("/api/invoices", {"rows": [row(num, "Acme Marine")]})
        iid = inv["id"]
        url = f"/api/invoices/{iid}/number"
        for bad in ("INV-H-AA123", "A" * 22, "has space"):
            self.assertEqual(call(url, {"number": bad})[0], 400, bad)
        custom = f"LB-{int(time.time() * 1000) % 10**9}"
        s, r = call(url, {"number": custom})
        self.assertEqual((s, r["inv_number"]), (200, custom), r)
        before = {x["run"]: x["next"] for x in billing.number_runs()}
        r = pick_costs(r)
        s, r = call(f"/api/invoices/{iid}/submit", {})
        s, r = call(f"/api/invoices/{iid}/approve", {}, name="Bob", role="AccountingManager")
        self.assertEqual((s, r["status"], r["qb_doc_number"]), (200, "confirmed", custom), r.get("check_detail"))
        self.assertEqual({x["run"]: x["next"] for x in billing.number_runs()}, before)   # run not used up
        from billing import joblog
        self.assertIn(custom, [c.get("qb_invoice") for c in joblog.job(num, force=True)["customers"]])
        # Another draft can't take the same number.
        num2 = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num2, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        s, d2 = call("/api/invoices", {"rows": [row(num2, "Acme Marine")]})
        s, e = call(f"/api/invoices/{d2['id']}/number", {"number": custom.lower()})
        self.assertEqual(s, 400, e)
        call(f"/api/invoices/{d2['id']}/cancel", {})

    def test_number_change_after_sending_updates_job_log(self):
        import time
        num, inv = self._sent()
        from billing import joblog
        mgr = {"name": "Bob", "role": "AccountingManager"}
        url = f"/api/invoices/{inv['id']}/change-sent"
        self.assertIn(inv["qb_doc_number"], [c.get("qb_invoice") for c in joblog.job(num, force=True)["customers"]])
        self.assertEqual(call(url, {"doc_number": "INV-W-ZZ998", "reason": "x"}, **mgr)[0], 400)
        new = f"CN-{int(time.time() * 1000) % 10**9}"
        s, r = call(url, {"doc_number": new, "reason": "Customer's format"}, **mgr)
        self.assertEqual((s, r["status"], r["qb_doc_number"], r["inv_number"]), (200, "confirmed", new, new),
                         r.get("check_detail"))
        self.assertEqual(qbo.get_invoice(r["company"], r["qb_invoice_id"])["doc_number"], new)
        self.assertEqual(r["joblog_done"], 1, r.get("joblog_error"))
        got = [c.get("qb_invoice") for c in joblog.job(num, force=True)["customers"]]
        self.assertIn(new, got)
        self.assertNotIn(inv["qb_doc_number"], got)
        self.assertTrue(any(e["action"] == "Invoice # changed in the job log" for e in r["events"]))
        self.assertIsNone(db.setting(f"renumber_from:{inv['id']}"))

    def test_split_invoice_between_two_billing_parties(self):
        from billing import joblog
        num, inv = self._sent()
        url = f"/api/invoices/{inv['id']}/split"
        self.assertTrue(call(f"/api/invoices/{inv['id']}")[1]["can"]["split"])
        self.assertFalse(call(f"/api/invoices/{inv['id']}", role="Manager")[1]["can"]["split"])
        self.assertEqual(call(url, {"parties": [{"register_id": 2, "pct": 100}]})[0], 400)   # nothing left for A
        self.assertEqual(call(url, {"parties": [{"register_id": 3, "pct": 50}]})[0], 400)    # not in labs
        total = inv["total_cents"]
        s, a = call(url, {"parties": [{"register_id": 2, "pct": 50}]})
        self.assertEqual(s, 200, a)
        self.assertEqual((a["status"], a["qb_doc_number"]), ("confirmed", inv["qb_doc_number"]), a.get("check_detail"))
        self.assertEqual(len(a["splits"]), 1)
        bid = a["splits"][0]["id"]
        b = call(f"/api/invoices/{bid}")[1]
        self.assertEqual((b["status"], b["qb_doc_number"], b["customer_name"]),
                         ("confirmed", inv["qb_doc_number"] + ".1", "Gulf Shipping"), b.get("check_detail"))
        self.assertEqual(a["total_cents"] + b["total_cents"], total)
        self.assertEqual(b["total_cents"], total // 2)
        self.assertEqual(qbo.get_invoice("labs", a["qb_invoice_id"])["total_cents"], a["total_cents"])
        self.assertEqual(qbo.get_invoice("labs", b["qb_invoice_id"])["total_cents"], b["total_cents"])
        self.assertTrue(b["split_part"] and not b["supplemental"])
        self.assertIn("Split 50/50 with " + b["qb_doc_number"], a["memo"])
        # The job log keeps A's number and gets B's as an extra invoice on the same rows.
        c = joblog.job(num, force=True)["customers"][0]
        self.assertEqual(c.get("qb_invoice"), inv["qb_doc_number"])
        self.assertIn(b["qb_doc_number"], [x["invoice_number"] for x in c.get("supplemental_invoices") or []])
        # A split part can't be split again; the original can be split again (.2).
        self.assertFalse(b["can"]["split"])
        s, a2 = call(url, {"parties": [{"register_id": 4, "pct": 50}]})
        self.assertEqual(s, 200, a2)
        self.assertEqual(call(f"/api/invoices/{a2['splits'][1]['id']}")[1]["qb_doc_number"], inv["qb_doc_number"] + ".2")

    def test_batch_po_is_typed_on_the_draft(self):
        n1 = call("/api/test/add-job", {})[1]["job_number"]
        n2 = call("/api/test/add-job", {})[1]["job_number"]
        for n in (n1, n2):
            price_all(n, {"qty": 1, "rate": "100", "qb_item_id": "200", "description": "Sampling"})
        s, one = call("/api/invoices", {"rows": [row(n1, "Acme Marine")]})
        self.assertEqual(one["customer_ref"], "PO-4471")          # one job keeps its own P.O.
        s, one = call(f"/api/invoices/{one['id']}/add-jobs", {"rows": [row(n2, "Acme Marine")]})
        self.assertEqual(s, 200, one)
        self.assertIsNone(one["customer_ref"])                     # a batch starts empty (Ed, 2026-12-05)
        self.assertNotIn("Customer ref # / PO", one["memo"])
        s, one = call(f"/api/invoices/{one['id']}/po", {"po": "MASTER-77"})
        self.assertEqual((s, one["customer_ref"]), (200, "MASTER-77"))
        self.assertIn("Customer ref # / PO: MASTER-77", one["memo"])
        s, one = call(f"/api/invoices/{one['id']}/refresh", {})
        self.assertEqual(one["customer_ref"], "MASTER-77")         # survives a refresh from the job log
        call(f"/api/invoices/{one['id']}/cancel", {})

    def test_split_odd_cent_stays_with_first_party(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "100.01", "qb_item_id": "200", "description": "Sampling"})
        s, inv = build_and_send([row(num, "Acme Marine")])
        s, a = call(f"/api/invoices/{inv['id']}/split", {"parties": [{"register_id": 2, "pct": 50}]})
        self.assertEqual(s, 200, a)
        b = call(f"/api/invoices/{a['splits'][0]['id']}")[1]
        self.assertEqual(a["total_cents"] + b["total_cents"], inv["total_cents"])
        self.assertGreaterEqual(a["total_cents"], b["total_cents"])

    def test_correction_needs_approval_and_locks_paid_total(self):
        num, inv = self._sent()
        iid = inv["id"]
        mgr = {"name": "Bob", "role": "AccountingManager"}
        s, r = call(f"/api/invoices/{iid}/correct", {})
        self.assertEqual(s, 200, r)
        line = next(l for l in r["correction"]["lines"] if l["kind"] == "service")
        s, r = call(f"/api/invoices/{iid}/corr-line", {"position": line["position"], "description": "Bunker sampling",
                                                       "qb_item_id": line["qb_item_id"], "amount": "100"})
        self.assertEqual(s, 200, r)
        self.assertEqual(r["total_cents"], inv["total_cents"])                      # not changed until approved
        self.assertEqual(call(f"/api/invoices/{iid}/corr-submit", {})[0], 400)      # reason needed
        self.assertEqual(call(f"/api/invoices/{iid}/void", {"reason": "x"}, **mgr)[0], 409)
        s, r = call(f"/api/invoices/{iid}/corr-submit", {"reason": "Quoted 200"})
        self.assertEqual((s, r["correction"]["state"]), (200, "submitted"), r)
        self.assertEqual(call(f"/api/invoices/{iid}/corr-approve", {})[0], 403)     # Accounting can't approve
        s, r = call(f"/api/invoices/{iid}/corr-approve", {}, **mgr)
        self.assertEqual(s, 200, r)
        new_total = inv["total_cents"] - line["amount_cents"] + 10000
        self.assertEqual((r["status"], r["total_cents"], r["qb_total_cents"]), ("confirmed", new_total, new_total),
                         r.get("check_detail"))
        self.assertIsNone(r.get("correction"))
        self.assertEqual(r["qb_doc_number"], inv["qb_doc_number"])
        self.assertIn(f"{num} Bunker sampling", [l["description"] for l in r["lines"]])

        # Paid in part: the total is locked, a description can still change.
        db.set_setting(f"fake_part_paid:{r['company']}:{r['qb_invoice_id']}", "5000")
        try:
            s, r = call(f"/api/invoices/{iid}/correct", {})
            self.assertEqual(r["correction"]["paid_cents"], 5000)
            call(f"/api/invoices/{iid}/corr-line", {"position": line["position"], "description": "Sampling",
                                                    "qb_item_id": line["qb_item_id"], "amount": "90"})
            s, e = call(f"/api/invoices/{iid}/corr-submit", {"reason": "x"})
            self.assertEqual((s, e.get("code")), (400, "paid"), e)
            call(f"/api/invoices/{iid}/corr-line", {"position": line["position"], "description": "Sampling",
                                                    "qb_item_id": line["qb_item_id"], "amount": "100"})
            self.assertEqual(call(f"/api/invoices/{iid}/corr-submit", {"reason": "Typo"})[0], 200)
            s, r = call(f"/api/invoices/{iid}/corr-cancel", {}, **mgr)
            self.assertEqual((s, r.get("correction")), (200, None))
        finally:
            db.run("DELETE FROM settings WHERE key LIKE ?", ("fake_part_paid:%",))

    def test_customer_ref_can_be_changed_in_the_price_panel(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        q = queue()[(num, "Acme Marine")]
        body = {"qty": 1, "rate": "300", "qb_item_id": "200", "row_id": q["row_id"], "customer_ref": "PO-NEW"}
        self.assertEqual(call(f"/api/jobs/{num}/price", body)[0], 200)
        q = queue()[(num, "Acme Marine")]
        self.assertEqual(q["customer_ref"], "PO-NEW")
        s, inv = call("/api/invoices", {"rows": [q["row_id"]]})
        self.assertEqual((s, inv["customer_ref"]), (201, "PO-NEW"), inv)
        self.assertIn("PO-NEW", inv["memo"])
        self.assertEqual(call(f"/api/jobs/{num}/price", dict(body, customer_ref=q["job_ref"] or ""))[0], 200)
        self.assertEqual(call(f"/api/invoices/{inv['id']}")[1]["customer_ref"], q["job_ref"] or None)
        call(f"/api/invoices/{inv['id']}/cancel", {})


class Reports(unittest.TestCase):
    def test_unbilled_billed_and_unpaid(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        s, r = call("/api/reports")
        self.assertEqual(s, 200, r)
        houston = next(o for o in r["unbilled"] if o["office"] == "H")
        self.assertGreaterEqual(houston["unpriced"], 1)
        before = {(g["office"], g["company"]): g["invoices"] for g in r["billed"]["rows"]}
        price_all(num, {"qty": 1, "rate": "500", "qb_item_id": "201", "reason": "No template"})
        s, inv = build_and_send([row(num, "Acme Marine")])
        self.assertEqual(inv["status"], "confirmed")
        r = call("/api/reports")[1]
        self.assertEqual({(g["office"], g["company"]): g["invoices"] for g in r["billed"]["rows"]}[("H", "labs")],
                         before.get(("H", "labs"), 0) + 1)
        owed = next(x for x in r["unpaid"]["invoices"] if x["id"] == inv["id"])
        self.assertEqual(owed["balance_cents"], inv["qb_total_cents"])
        self.assertEqual(owed["age"], "Not due yet")
        call("/api/test/qb-pay", {"invoice_id": inv["id"]})
        r = call("/api/reports")[1]
        self.assertFalse(any(x["id"] == inv["id"] for x in r["unpaid"]["invoices"]))
        # Managers see their own office's unbilled and billed work, but not unpaid balances.
        s, r = call("/api/reports", role="Manager", offices="R")
        self.assertEqual(s, 200)
        self.assertNotIn("unpaid", r)
        self.assertTrue(all(o["office"] == "R" for o in r["unbilled"]))


if __name__ == "__main__":
    unittest.main()


class ZGoLive(unittest.TestCase):
    """Runs last: erase all billing test data before connecting live QuickBooks (Ed, 2026-11-29)."""

    def test_erase_and_remap(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        build_and_send([row(num, "Acme Marine")])
        self.assertEqual(call("/api/admin/erase-test-data", {"confirm": "ERASE"})[0], 403)
        self.assertEqual(call("/api/admin/erase-test-data", {"confirm": "yes"}, role="Admin")[0], 400)
        templates = db.row("SELECT COUNT(*) AS n FROM price_lines")["n"]
        s, r = call("/api/admin/erase-test-data", {"confirm": "ERASE"}, role="Admin")
        self.assertEqual(s, 200, r)
        for t in ("invoices", "invoice_lines", "invoice_sequences", "row_prices"):
            self.assertEqual(db.row(f"SELECT COUNT(*) AS n FROM {t}")["n"], 0, t)
        self.assertEqual(db.row("SELECT COUNT(*) AS n FROM erase_backups")["n"], 1)
        self.assertGreater(len(json.loads(db.row("SELECT data FROM erase_backups")["data"])["invoices"]), 0)
        self.assertEqual(db.row("SELECT COUNT(*) AS n FROM price_lines")["n"], templates)
        self.assertEqual(billing.number_runs()[0]["next"][-5:], "AA001")
        db.run("UPDATE price_lines SET qb_item_id='999' WHERE company='labs' AND qb_item_name='Sampling services'")
        s, r = call("/api/admin/remap-items", {"company": "labs"}, role="Admin")
        self.assertEqual(s, 200, r)
        self.assertGreaterEqual(r["moved"], 1)
        self.assertEqual(db.row("SELECT COUNT(*) AS n FROM price_lines WHERE qb_item_id='999'")["n"], 0)



class ConnectorDown(unittest.TestCase):
    """A connector that doesn't answer is called once per minute, not once per job (2026-12-03 outage)."""

    def test_one_failed_call_then_fast(self):
        from billing import config, connector, services
        calls = []

        def down(*a, **k):
            calls.append(a)
            raise services.Unavailable("customer connector", "timed out")
        old_mode, old_call, old_cache = config.CONNECTOR_MODE, services.call, dict(connector._cache)
        try:
            config.CONNECTOR_MODE = "live"
            services.call = down
            connector._cache.update(at=0, list=None, failed_at=0, error=None)
            for _ in range(5):
                self.assertEqual(connector.currency(1, "labs"), config.INVOICE_CURRENCY)
            self.assertEqual(len(calls), 1)
            # With an earlier list, a failure keeps using it.
            connector._cache.update(at=0, list=connector.FAKE, failed_at=0, error=None)
            self.assertEqual(connector.qb_customer(1, "labs")["qb_id"], "101")
            self.assertEqual(len(calls), 2)
        finally:
            config.CONNECTOR_MODE, services.call = old_mode, old_call
            connector._cache.clear(); connector._cache.update(old_cache)


class Terms(unittest.TestCase):
    """Ed, 2026-12-03: invoices carry the customer's terms; customers without terms get Net 30 Upon Receipt."""

    def test_customer_terms_then_default(self):
        from billing import config
        calls = []
        old = (qbo.fake, qbo._api, qbo._query)

        def api(company, method, path, **k):
            calls.append(path)
            return {"Customer": {"SalesTermRef": {"value": "7"}} if path.endswith("/11") else {}}
        try:
            qbo.fake = lambda: False
            qbo._api = lambda company, method, path, body=None, params=None: api(company, method, path)
            qbo._query = lambda company, sql: [{"Id": "3", "Name": "Net 15"}, {"Id": "9", "Name": " Net 30  Upon Receipt"}]
            qbo._terms.clear()
            self.assertEqual(qbo.invoice_term("labs", "11"), "7")
            self.assertEqual(qbo.invoice_term("labs", "12"), "9")
            self.assertEqual(qbo.invoice_term("labs", "11"), "7")
            self.assertEqual(len(calls), 2)          # cached
            qbo._terms.clear()
            old_name, config.DEFAULT_TERMS = config.DEFAULT_TERMS, "Due on receipt"
            self.assertIsNone(qbo.invoice_term("labs", "12"))
            config.DEFAULT_TERMS = old_name
        finally:
            qbo.fake, qbo._api, qbo._query = old
            qbo._terms.clear()

    def test_set_all_customer_terms(self):
        posted = []
        old = (qbo._api, qbo._query)
        custs = [{"Id": "1", "SyncToken": "0", "DisplayName": "A", "SalesTermRef": {"value": "9"}},
                 {"Id": "2", "SyncToken": "3", "DisplayName": "B"},
                 {"Id": "3", "SyncToken": "1", "DisplayName": "C", "SalesTermRef": {"value": "4"}}]

        def query(company, sql):
            return [{"Id": "9", "Name": "Net 30 Upon Receipt"}] if "FROM Term" in sql else custs
        try:
            qbo._query = query
            qbo._api = lambda company, method, path, body=None, params=None: posted.append(body) or {}
            r = qbo.set_customer_terms("labs")
            self.assertEqual((r["to_change"], r["changed"], posted), (2, 0, []))
            r = qbo.set_customer_terms("labs", apply=True, limit=1)
            self.assertEqual((r["to_change"], r["changed"]), (1, 1))
            self.assertEqual(posted, [{"Id": "2", "SyncToken": "3", "sparse": True, "SalesTermRef": {"value": "9"}}])
            qbo._query = lambda company, sql: []
            with self.assertRaises(Exception):
                qbo.set_customer_terms("labs-sg")
        finally:
            qbo._api, qbo._query = old


class PrintInvoice(unittest.TestCase):
    """Ed, 2026-12-03: billing draws its own invoice PDF (QuickBooks always prints Ship to on app invoices)."""

    def _get(self, path, **who):
        req = urllib.request.Request(BASE + path, headers={"X-Test-Role": who.get("role", "Accounting"),
                                                           "X-Test-Offices": "H,W,R", "X-Test-Name": "Ann"})
        try:
            with opener.open(req) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as err:
            return err.code, err.headers, err.read()

    def test_pdf_of_sent_invoice(self):
        num = call("/api/test/add-job", {})[1]["job_number"]
        price_all(num, {"qty": 1, "rate": "300", "qb_item_id": "200", "description": "Sampling"})
        s, draft = call("/api/invoices", {"rows": [row(num, "Acme Marine")]})
        self.assertEqual(self._get(f"/api/invoices/{draft['id']}/pdf")[0], 400)      # not in QuickBooks yet
        call(f"/api/invoices/{draft['id']}/cancel", {"reason": "test"})
        s, inv = build_and_send([row(num, "Acme Marine")])
        self.assertEqual(inv["status"], "confirmed")
        accts = [{"id": "a1", "bank_name": "First Bank", "account_number": "111"},
                 {"id": "a2", "payment_by": "Wire", "bank_name": "Second Bank", "aba": "026009593", "swift": "BOFAUS3N",
                  "account_number": "222"}]
        s, err = call("/api/admin/quickbooks", {"company": inv["company"], "bank_accounts": accts, "bank_default": ""}, role="Admin")
        self.assertEqual(s, 400)                       # two accounts need a default
        s, err = call("/api/admin/quickbooks", {"company": inv["company"], "bank_accounts": accts}, role="Accounting")
        self.assertEqual(s, 403)                       # Admin only
        s, qb = call("/api/admin/quickbooks", {"company": inv["company"], "bank_accounts": accts, "bank_default": "a2"}, role="Admin")
        self.assertEqual(s, 200)
        c = next(x for x in qb["companies"] if x["key"] == inv["company"])
        self.assertEqual((len(c["bank_accounts"]), c["bank_default"]), (2, "a2"))
        s, headers, body = self._get(f"/api/invoices/{inv['id']}/pdf?download=1")
        self.assertEqual(s, 200)
        self.assertEqual(headers["Content-Type"], "application/pdf")
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertIn(f'filename="Invoice {inv["qb_doc_number"]}.pdf"', headers["Content-Disposition"])
        self.assertTrue(body.startswith(b"%PDF"))
        import io
        import pypdf
        text = "".join(p.extract_text() for p in pypdf.PdfReader(io.BytesIO(body)).pages)
        self.assertIn(inv["qb_doc_number"], text)
        self.assertIn(f"${inv['total_cents'] / 100:,.2f}", text)
        self.assertNotIn("Ship to", text)
        self.assertIn("PAYMENT DETAILS", text)
        for want in ("Second Bank", "026009593", "BOFAUS3N", "222", "Wire"):
            self.assertIn(want, text)
        self.assertNotIn("First Bank", text)           # only the default prints

    def test_live_print_data(self):
        old = (qbo.fake, qbo._api, qbo._link)
        inv = {"Id": "5", "DocNumber": "INV-W-AA009", "TxnDate": "2026-12-03", "DueDate": "2027-01-02",
               "SalesTermRef": {"value": "9", "name": "Net 30 Upon Receipt"}, "CustomerRef": {"value": "11", "name": "Acme Marine"},
               "BillAddr": {"Line1": "1 Harbor Way", "City": "Long Beach", "CountrySubDivisionCode": "CA", "PostalCode": "90802"},
               "ShipAddr": {"Line1": "SHIP ADDRESS"},
               "CustomField": [{"Name": "LABS Office", "StringValue": "1"}, {"Name": "P.O.#/ Order#", "StringValue": "PO-1"},
                               {"Name": "Installation/Port", "StringValue": "Vopak"}],
               "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 300, "Description": "26-W-A001 Sampling",
                         "SalesItemLineDetail": {"ItemRef": {"value": "200", "name": "Sampling"}, "Qty": 1, "UnitPrice": 300,
                                                 "ServiceDate": "2026-12-01"}},
                        {"DetailType": "DiscountLineDetail", "Amount": 30}, {"DetailType": "SubTotalLineDetail", "Amount": 300}],
               "TotalAmt": 270, "Balance": 270}

        def api(company, method, path, body=None, params=None):
            if path.startswith("/invoice/"):
                return {"Invoice": inv}
            if path.startswith("/customer/"):
                return {"Customer": {"DisplayName": "Acme Marine", "CompanyName": "Acme Marine Inc"}}
            return {"CompanyInfo": {"CompanyName": "Test Surveyors", "CompanyAddr": {"Line1": "9 Dock St"},
                                    "Email": {"Address": "ar@example.com"}}}
        try:
            qbo.fake = lambda: False
            qbo._api = api
            qbo._link = lambda company: {"realm_id": "1"}
            qbo.forget_lists("labs")
            d = qbo.print_data("labs", "5")
        finally:
            qbo.fake, qbo._api, qbo._link = old
            qbo.forget_lists("labs")
        self.assertEqual(d["customer"]["bill_to"], ["1 Harbor Way", "Long Beach, CA 90802"])
        self.assertEqual([f["name"] for f in d["fields"]], ["P.O.#/ Order#", "Installation/Port"])
        self.assertEqual((d["discount_cents"], d["total_cents"], d["terms"]), (3000, 27000, "Net 30 Upon Receipt"))
        from billing import pdf
        import io
        import pypdf
        text = "".join(p.extract_text() for p in pypdf.PdfReader(io.BytesIO(pdf.render(d))).pages)
        for want in ("INV-W-AA009", "Acme Marine Inc", "1 Harbor Way", "PO-1", "Vopak", "Net 30 Upon Receipt", "02 Jan 2027",
                     "01 Dec 2026", "03 Dec 2026", "-30.00", "$270.00", "BALANCE DUE", "Test Surveyors"):
            self.assertIn(want, text)
        self.assertNotIn("SHIP ADDRESS", text)
        self.assertNotIn("LABS Office", text)


class AnalysisWorksheet(unittest.TestCase):
    """Analysis worksheet (Ed, 2026-12-05): tests per job, priced per customer and office, on the invoice."""

    def _test(self, master, name):
        return next(t for t in master["tests"] if t["name"] == name)

    def test_master_list_is_loaded_and_only_admin_edits_it(self):
        s, m = call("/api/analysis/master", role="Manager")
        self.assertEqual(s, 200, m)
        self.assertGreaterEqual(len(m["tests"]), 32)
        dens = self._test(m, "Density @ 15°C")
        self.assertEqual([x["label"] for x in dens["methods"]][:2], ["ASTM D4052-22", "ISO 12185:2024"])
        rvp = self._test(m, "Reid Vapor Pressure")["methods"][0]
        self.assertEqual(([r["revision"] for r in rvp["revisions"]], rvp["current_revision"]), (["82", "26"], "26"))
        self.assertFalse(self._test(m, "API Gravity @ 60°F")["charge"])       # part of the Density charge (Ed)
        self.assertEqual(call("/api/analysis/tests", {"name": "Copper strip"})[0], 403)
        s, r = call("/api/analysis/tests", {"name": "Copper strip", "unit": "rating", "fuel_types": ["Diesel"]}, role="Admin")
        self.assertEqual(s, 200, r)
        s, r = call("/api/analysis/methods", {"test_id": r["id"], "standard": "ASTM", "method": "D130",
                                              "revisions": "19, 25", "current": "25"}, role="Admin")
        self.assertEqual(s, 200, r)
        cu = next(t for t in r["tests"] if t["name"] == "Copper strip")
        self.assertEqual(cu["methods"][0]["label"], "ASTM D130-25")
        self.assertEqual(call("/api/analysis/tests", {"name": "copper STRIP"}, role="Admin")[0], 400)   # no duplicates

    def test_worksheet_prices_each_customer_and_bills_one_line_or_per_test(self):
        m = call("/api/analysis/master")[1]
        dens, api, sul, vis, ash = (self._test(m, n)["id"] for n in
                                    ("Density @ 15°C", "API Gravity @ 60°F", "Sulfur", "Viscosity @ 50°C", "Ash"))
        today = __import__("datetime").date.today().isoformat()
        # Office default list for Houston, and Acme Marine's own Density price there.
        s, r = call("/api/analysis/prices", {"office": "H", "eff_from": "2026-01-01",
                                             "prices": {str(dens): "50", str(sul): "40", str(vis): "60"}})
        self.assertEqual(s, 200, r)
        self.assertEqual(call("/api/analysis/prices", {"office": "H", "eff_from": "2026-01-01", "prices": {str(dens): "1"}},
                              role="Manager")[0], 403)
        s, r = call("/api/analysis/prices", {"office": "H", "register_id": 1, "eff_from": "2026-01-01",
                                             "prices": {str(dens): "45"}})
        self.assertEqual(s, 200, r)
        num = call("/api/test/add-job", {})[1]["job_number"]
        rows = [{"test_id": dens, "qty": 1}, {"test_id": api, "qty": 1}, {"test_id": sul, "qty": 2},
                {"test_id": vis, "qty": 1, "rate": "70"}, {"custom_name": "Cold filter plugging point", "qty": 1, "rate": "30"}]
        self.assertEqual(call(f"/api/jobs/{num}/analysis", {"rows": rows}, role="Manager")[0], 403)
        s, ws = call(f"/api/jobs/{num}/analysis", {"rows": rows})
        self.assertEqual(s, 200, ws)
        acme = next(c for c in ws["customers"] if c["customer_name"] == "Acme Marine")
        gulf = next(c for c in ws["customers"] if c["customer_name"] == "Gulf Shipping")
        # 50% each: Acme 45 + 0 + 80 + 70 + 30 = 225 -> 112.50; Gulf 50 + 0 + 80 + 70 + 30 = 230 -> 115.00
        self.assertEqual((acme["total_cents"], gulf["total_cents"]), (11250, 11500))
        v = next(t for t in acme["tests"] if t["name"] == "Viscosity @ 50°C")
        self.assertEqual((v["changed"], v["list_cents"], v["rate_cents"]), (True, 6000, 7000))   # "changed from 60.00"
        self.assertEqual(ws["item"]["name"], "Analysis- Houston")
        q = queue()
        self.assertEqual(q[(num, "Acme Marine")]["analysis"]["tests"], 5)
        self.assertIsNotNone(q[(num, "Acme Marine")]["amount_cents"])
        s, inv = call("/api/invoices", {"rows": [row(num, "Acme Marine")]})
        self.assertEqual(s, 201, inv)
        al = [l for l in inv["lines"] if l["kind"] == "analysis"]
        self.assertEqual(len(al), 1)                                       # one Analysis line by default
        self.assertEqual((al[0]["amount_cents"], al[0]["qb_item_name"]), (11250, "Analysis- Houston"))
        self.assertTrue(al[0]["description"].startswith(num + " Analysis"))
        self.assertEqual(len(al[0]["tests"]), 5)                           # View tests, as built
        total = inv["total_cents"]
        s, inv = call(f"/api/invoices/{inv['id']}/analysis-detail", {"per_test": True})
        self.assertEqual(s, 200, inv)
        al = [l for l in inv["lines"] if l["kind"] == "analysis"]
        self.assertEqual(len(al), 4)                                       # API Gravity (no charge) is not printed
        self.assertEqual(sum(l["amount_cents"] for l in al), 11250)
        self.assertEqual(inv["total_cents"], total)
        self.assertFalse(inv["stale"])
        # A test with no price holds the draft until it is priced.
        s, ws = call(f"/api/jobs/{num}/analysis", {"rows": rows + [{"test_id": ash, "qty": 1}]})
        self.assertEqual(s, 200, ws)
        self.assertIn("Ash", acme_missing := next(c for c in ws["customers"] if c["customer_name"] == "Acme Marine")["missing"])
        self.assertIn("no USD price for Ash", call(f"/api/invoices/{inv['id']}")[1]["stale"])
        self.assertEqual(call(f"/api/invoices/{inv['id']}/submit", {})[0], 400)
        call("/api/analysis/prices", {"office": "H", "eff_from": today, "prices": {str(ash): "25"}})
        s, inv = call(f"/api/invoices/{inv['id']}/refresh", {})
        self.assertEqual(sum(l["amount_cents"] for l in inv["lines"] if l["kind"] == "analysis"), 11250 + 1250)
        inv = pick_costs(inv)
        s, inv = call(f"/api/invoices/{inv['id']}/submit", {})
        self.assertEqual(s, 200, inv)
        s, inv = call(f"/api/invoices/{inv['id']}/approve", {}, name="Bob", role="AccountingManager")
        self.assertEqual((s, inv["status"]), (200, "confirmed"), inv)
        # Sent: the worksheet is locked.
        s, ws = call(f"/api/jobs/{num}/analysis")
        self.assertEqual(s, 200, ws)
        self.assertFalse(ws["can_edit"])
        self.assertEqual(call(f"/api/jobs/{num}/analysis", {"rows": rows})[0], 400)

    def test_packages_hold_tests_not_prices(self):
        m = call("/api/analysis/master")[1]
        dens, sul = self._test(m, "Density @ 15°C")["id"], self._test(m, "Sulfur")["id"]
        body = {"name": "Basic fuel oil", "items": [{"test_id": dens, "qty": 1}, {"test_id": sul, "qty": 1}]}
        self.assertEqual(call("/api/analysis/packages", body, role="Manager")[0], 403)
        s, r = call("/api/analysis/packages", body)
        self.assertEqual(s, 200, r)
        s, found = call("/api/analysis/packages", role="Manager")
        p = next(x for x in found if x["id"] == r["id"])
        self.assertEqual([i["test_id"] for i in p["items"]], [dens, sul])
        num = call("/api/test/add-job", {})[1]["job_number"]
        self.assertIn(r["id"], [x["id"] for x in call(f"/api/jobs/{num}/analysis")[1]["packages"]])
        self.assertEqual(call(f"/api/analysis/packages/{r['id']}/delete", {})[0], 200)


class AnalysisPriceSeed(unittest.TestCase):
    def test_chevron_list_loads_once_for_every_chevron_customer_and_office(self):
        from billing import analysis, connector
        chev = [c for c in connector.customers("chevron")]
        self.assertTrue(chev)
        self.assertTrue(analysis.load_price_seeds())
        self.assertTrue(analysis.load_price_seeds())      # again: nothing more
        m = call("/api/analysis/master")[1]
        dens = next(t["id"] for t in m["tests"] if t["name"] == "Density @ 15°C")
        for office in ("W", "R", "H"):
            got = analysis.price_map(chev[0]["id"], office, "USD", "2026-12-05")
            self.assertEqual(got[dens], 5000)
            self.assertEqual(len(got), 26)
        n = db.row("SELECT COUNT(*) AS n FROM analysis_prices WHERE created_by='price list clic25'")["n"]
        self.assertEqual(n, 26 * 3 * len(chev))


class AnalysisOrder(unittest.TestCase):
    def test_admin_reorders_the_test_list(self):
        ids = [t["id"] for t in call("/api/analysis/master")[1]["tests"]]
        new = [ids[2], ids[0], ids[1]] + ids[3:]
        self.assertEqual(call("/api/analysis/tests/order", {"ids": new})[0], 403)          # Admin only
        self.assertEqual(call("/api/analysis/tests/order", {"ids": new[:-1]}, role="Admin")[0], 400)   # all tests
        s, r = call("/api/analysis/tests/order", {"ids": new}, role="Admin")
        self.assertEqual(s, 200, r)
        self.assertEqual([t["id"] for t in call("/api/analysis/master")[1]["tests"]], new)
        call("/api/analysis/tests/order", {"ids": ids}, role="Admin")
