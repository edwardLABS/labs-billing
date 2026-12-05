"""QuickBooks Online: billing's own sign-in, products/services, locations, and invoices.

"sandbox" / "production": the real QuickBooks Online API (Intuit's sandbox or live companies).
"fake": a pretend QuickBooks kept in the local database, for desktop testing. It has test
tools to edit or delete an invoice "in QuickBooks", add tax on the next invoice, and make an
invoice by hand, so every safeguard can be tried out.

Every invoice is returned in one shape:
{id, doc_number, customer_id, location_id, txn_date, total_cents, voided, private_note,
 lines: [{amount_cents, description, item_id}]}
"""
import base64
import datetime
import hashlib
import hmac
import itertools
import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config, db, keepalive, timing
from .auth import BLError

AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
REVOKE_URL = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"
MINOR_VERSION = "75"
REF_PREFIX = "LABS billing ref "     # put in each invoice's private note, so billing can find its own invoices

_access = {}
_lock = threading.Lock()            # guards the small in-memory dicts only; never held while using the database
_refresh_lock = threading.Lock()    # one token refresh at a time; never held while using the database


class QBError(BLError):
    def __init__(self, message, code="quickbooks", status=503):
        super().__init__(message, code=code, status=status)


class NotFound(QBError):
    def __init__(self):
        super().__init__("The invoice no longer exists in QuickBooks.", code="qb_not_found", status=404)


def fake():
    return config.QBO_MODE == "fake"


def _cents(amount):
    return int(round(float(amount or 0) * 100))


def _dollars(cents):
    return round(cents / 100, 2)


# ---------------------------------------------------------------- sign-in (live)

def _fernet():
    from cryptography.fernet import Fernet
    return Fernet(config.TOKEN_KEY.encode())


def connected(company):
    if fake():
        return True
    return bool(db.row("SELECT company FROM qbo_links WHERE company=?", (company,)))


def connection(company):
    if fake():
        return {"company": company, "connected": True, "realm_id": "fake", "connected_by": "desktop test"}
    found = db.row("SELECT company, realm_id, connected_by, connected_at FROM qbo_links WHERE company=?", (company,))
    return dict(found, connected=True) if found else {"company": company, "connected": False}


def connect_url(company, user_name):
    if fake():
        raise BLError("Desktop test mode uses a pretend QuickBooks; there is nothing to connect.")
    state = secrets.token_urlsafe(24)
    db.set_setting("qbo_state:" + state, json.dumps({"company": company, "by": user_name, "at": int(time.time())}))
    return AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": config.QBO_CLIENT_ID, "response_type": "code", "redirect_uri": config.QBO_REDIRECT_URI,
        "scope": "com.intuit.quickbooks.accounting", "state": state})


def disconnect(company, user_name):
    """Admin: revoke billing's QuickBooks sign-in for this company and forget it (Intuit disconnect flow)."""
    if fake():
        raise BLError("Desktop test mode uses a pretend QuickBooks; there is nothing to disconnect.")
    link = db.row("SELECT * FROM qbo_links WHERE company=?", (company,))
    if not link:
        raise BLError("This QuickBooks company is not connected.")
    revoked = True
    try:
        token = _fernet().decrypt(link["refresh_token"].encode()).decode()
        basic = base64.b64encode(f"{config.QBO_CLIENT_ID}:{config.QBO_CLIENT_SECRET}".encode()).decode()
        req = urllib.request.Request(REVOKE_URL, data=json.dumps({"token": token}).encode(), headers={
            "Authorization": "Basic " + basic, "Accept": "application/json", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30):
            pass
    except Exception:
        revoked = False      # forgotten anyway; a reconnect issues new tokens
    db.run("DELETE FROM qbo_links WHERE company=?", (company,))
    with _lock:
        _access.pop(company, None)
    forget_lists(company)
    logging.getLogger(__name__).warning("QuickBooks %s disconnected by %s (revoked=%s)", company, user_name, revoked)
    return {"disconnected": company, "revoked": revoked}


def _token_request(fields):
    basic = base64.b64encode(f"{config.QBO_CLIENT_ID}:{config.QBO_CLIENT_SECRET}".encode()).decode()
    req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(fields).encode(), headers={
        "Authorization": "Basic " + basic, "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as err:
        raise QBError(f"QuickBooks sign-in was refused (HTTP {err.code}). An admin may need to reconnect it.")
    except (urllib.error.URLError, TimeoutError, ValueError) as err:
        raise QBError(f"QuickBooks could not be reached ({err}).")


def realm_problem(company, realm_id, force=False):
    """None when billing's QuickBooks company is the one the customer connector uses for the same key,
    otherwise a message saying what is wrong."""
    from . import connector
    label = config.COMPANIES.get(company, company)
    try:
        theirs = connector.realms(force).get(company)
    except BLError as err:
        return (f"Billing can't confirm that {label} is the same QuickBooks company the customer connector uses, "
                f"because the connector can't be reached ({err.message}). Try again shortly.")
    if not theirs:
        return (f"The customer connector is not connected to {label}. Connect it there first, so billing and the "
                "connector use the same QuickBooks company.")
    if str(theirs) != str(realm_id):
        if not force:
            return realm_problem(company, realm_id, force=True)   # the connector may have just reconnected
        return (f"Billing is connected to a different QuickBooks company for {label} than the customer connector "
                f"(billing: {realm_id}, connector: {theirs}). Customer IDs would point at the wrong customers. "
                "Reconnect billing on the Admin page and pick the same company the connector uses, also on the same "
                "sandbox or production setting.")
    return None


def check_realm(company):
    """Raise if billing and the connector are on different QuickBooks companies. Used before every send."""
    link = connection(company)
    problem = realm_problem(company, link.get("realm_id")) if link.get("connected") else None
    if problem:
        raise QBError(problem, code="realm_mismatch", status=409)


def finish_connect(state, code, realm_id):
    """The redirect back from Intuit after an admin approved billing's access."""
    saved = db.setting("qbo_state:" + (state or ""))
    if not saved or not code or not realm_id:
        raise BLError("This QuickBooks sign-in link is not valid any more. Start again from the Admin page.")
    db.run("DELETE FROM settings WHERE key=?", ("qbo_state:" + state,))
    info = json.loads(saved)
    if time.time() - info["at"] > 900:
        raise BLError("The QuickBooks sign-in took too long. Start again from the Admin page.")
    problem = realm_problem(info["company"], realm_id, force=True)
    if problem:
        raise QBError("Not connected. " + problem, code="realm_mismatch", status=409)
    tokens = _token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": config.QBO_REDIRECT_URI})
    with db.transaction():
        db.run("DELETE FROM qbo_links WHERE company=?", (info["company"],))
        db.run("INSERT INTO qbo_links (company, realm_id, refresh_token, connected_by, connected_at) VALUES (?,?,?,?,?)",
               (info["company"], realm_id, _fernet().encrypt(tokens["refresh_token"].encode()).decode(),
                info["by"], int(time.time())))
    with _lock:
        _access[info["company"]] = {"value": tokens["access_token"], "expires": time.time() + int(tokens.get("expires_in", 3600))}
    forget_lists(info["company"])
    return info["company"]


def _link(company):
    found = db.row("SELECT * FROM qbo_links WHERE company=?", (company,))
    if not found:
        label = config.COMPANIES.get(company, company)
        raise QBError(f"Billing is not connected to QuickBooks company {label}. An admin connects it on the Admin page.",
                      code="qb_not_connected", status=409)
    return found


def _cached_access(company):
    with _lock:
        cached = _access.get(company)
        return cached["value"] if cached and cached["expires"] > time.time() + 120 else None


def _access_token(company):
    # Lock order: the database lock may be held when this is called (inside a transaction), so the QuickBooks
    # locks are never held while touching the database. Holding both the other way round froze billing.
    found = _cached_access(company)
    if found:
        return found
    link = _link(company)
    with _refresh_lock:
        found = _cached_access(company)     # another request may have just refreshed it
        if found:
            return found
        refresh = _fernet().decrypt(link["refresh_token"].encode()).decode()
        tokens = _token_request({"grant_type": "refresh_token", "refresh_token": refresh})
        with _lock:
            _access[company] = {"value": tokens["access_token"], "expires": time.time() + int(tokens.get("expires_in", 3600))}
    # Intuit hands out a new refresh token from time to time; always keep the latest.
    if tokens.get("refresh_token") and tokens["refresh_token"] != refresh:
        db.run("UPDATE qbo_links SET refresh_token=? WHERE company=?",
               (_fernet().encrypt(tokens["refresh_token"].encode()).decode(), company))
    return tokens["access_token"]


def _api(company, method, path, body=None, params=None):
    link = _link(company)
    host = "https://sandbox-quickbooks.api.intuit.com" if config.QBO_MODE == "sandbox" else "https://quickbooks.api.intuit.com"
    query = {"minorversion": MINOR_VERSION, **(params or {})}
    url = f"{host}/v3/company/{link['realm_id']}{path}?{urllib.parse.urlencode(query)}"
    data = json.dumps(body).encode() if body is not None else None
    for attempt in (1, 2):
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + _access_token(company), "Accept": "application/json",
            "Content-Type": "application/json"})
        try:
            with timing.measure("quickbooks"), keepalive.urlopen(req, timeout=40) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as err:
            text = err.read().decode("utf-8", "replace")
            tid = err.headers.get("intuit_tid") if err.headers else None
            # Every QuickBooks error goes to the app log with Intuit's reference, for Intuit support.
            logging.getLogger(__name__).warning("qb_error %s %s %s HTTP %s intuit_tid=%s %s", company, method, path,
                                                err.code, tid, text[:500])
            if err.code == 401 and attempt == 1:
                with _lock:
                    _access.pop(company, None)
                continue
            if '"code":"610"' in text.replace(" ", "") or "Object Not Found" in text:
                raise NotFound()
            try:
                fault = json.loads(text)["Fault"]["Error"][0]
                detail = fault.get("Detail") or fault.get("Message")
            except (ValueError, KeyError, IndexError, TypeError):
                detail = f"HTTP {err.code}"
            ref = f" (QuickBooks reference {tid})" if tid else ""
            if "discount" in text.lower():
                detail = (f"{detail}. This is about the invoice discount: QuickBooks only accepts it when Discount is turned "
                          "on in that company (Settings > Account and settings > Sales > Discount). Ask an admin, or remove the discount")
            raise QBError(f"QuickBooks refused the request: {detail}{ref}", status=400 if err.code == 400 else 503)
        except (urllib.error.URLError, TimeoutError, ValueError) as err:
            raise QBError(f"QuickBooks could not be reached ({err}).")
    raise QBError("QuickBooks sign-in failed. An admin may need to reconnect it.")


def _query(company, sql):
    found, start = [], 1
    while True:
        data = _api(company, "GET", "/query", params={"query": f"{sql} STARTPOSITION {start} MAXRESULTS 500"})
        batch = next(iter(data.get("QueryResponse", {}).values()), []) if data.get("QueryResponse") else []
        batch = batch if isinstance(batch, list) else []
        found += batch
        if len(batch) < 500:
            return found
        start += 500


def _norm(inv):
    lines = [{"amount_cents": _cents(l.get("Amount")), "description": l.get("Description") or "",
              "item_id": ((l.get("SalesItemLineDetail") or {}).get("ItemRef") or {}).get("value"),
              "service_date": (l.get("SalesItemLineDetail") or {}).get("ServiceDate")}
             for l in inv.get("Line", []) if l.get("DetailType") == "SalesItemLineDetail"]
    note = inv.get("PrivateNote") or ""
    total = _cents(inv.get("TotalAmt"))
    discount = sum(_cents(l.get("Amount")) for l in inv.get("Line", []) if l.get("DetailType") == "DiscountLineDetail")
    # Only the printed number counts. Never fall back to the internal Id.
    return {"id": str(inv["Id"]), "doc_number": (inv.get("DocNumber") or "").strip() or None,
            "customer_id": (inv.get("CustomerRef") or {}).get("value"),
            "location_id": (inv.get("DepartmentRef") or {}).get("value"),
            "txn_date": inv.get("TxnDate"), "total_cents": total, "private_note": note,
            "tax_cents": _cents((inv.get("TxnTaxDetail") or {}).get("TotalTax") or 0),
            # No CurrencyRef when Multicurrency is off: then it is the company's home currency.
            "currency": (inv.get("CurrencyRef") or {}).get("value"),
            "voided": total == 0 and note.startswith("Voided"), "lines": lines, "discount_cents": discount,
            "custom_fields": {str(f.get("DefinitionId")): f.get("StringValue") for f in inv.get("CustomField") or []
                              if f.get("DefinitionId")},
            "sync_token": inv.get("SyncToken"),
            # What is still owed; less than the total once a payment is applied.
            "balance_cents": _cents(inv.get("Balance")) if inv.get("Balance") is not None else total}


# ---------------------------------------------------------------- lists

# Like the real files: no Packaging or Mileage items (Ed, 2026-11-29); those costs go on "Other charges".
# Ids are fixed so removing an item never renumbers the others.
FAKE_ITEMS = [(0, "Sampling services"), (1, "Sample and testing"), (2, "Loading survey"), (3, "Discharge survey"),
              (4, "Lab testing"), (5, "Gauging services"), (6, "Shipping"), (7, "Analysis- Wilmington"),
              (8, "Analysis- Houston"), (9, "Other charges")]
FAKE_LOCATIONS = ["Houston", "LA", "Richmond"]      # labs calls the Wilmington office's Location "LA"
FAKE_COUNTRIES = ["China", "Malaysia", "Singapore", "USA"]      # labs-sg's Locations are countries


_lists = {}
_loaders = {}      # (kind, company) -> the function that loads it (for the background refresh)
LIST_SECONDS = 600


def _cached(kind, company, load):
    """QuickBooks lists (products/services, Locations, tax codes) change rarely: keep them 10 minutes."""
    key = (kind, company)
    with _lock:
        hit = _lists.get(key)
        if hit and time.time() - hit[0] < LIST_SECONDS:
            return hit[1]
    value = load()
    with _lock:
        _lists[key] = (time.time(), value)
        _loaders[key] = load
    return value


def oldest_list_age():
    """Seconds since the oldest cached QuickBooks list was read, or None when none is cached."""
    with _lock:
        return max((time.time() - at for at, _ in _lists.values()), default=None)


def refresh_lists(older_than=LIST_SECONDS - 30):
    """Read again every cached QuickBooks list that is about to expire (background refresh)."""
    with _lock:
        stale = [(k, at) for k, (at, _) in _lists.items() if time.time() - at > older_than and k in _loaders]
    for key, at in stale:
        value = _loaders[key]()
        with _lock:
            hit = _lists.get(key)
            if hit and hit[0] == at:   # not dropped by forget_lists() or re-read by a page meanwhile
                _lists[key] = (time.time(), value)


def forget_lists(company=None):
    with _lock:
        for key in [k for k in _lists if company is None or k[1] == company]:
            _lists.pop(key, None)


def all_items(company):
    """Every active Service / Non-inventory item in this QuickBooks company."""
    return _cached("items", company, lambda: _items(company))


def allowed_items(company):
    """The item ids an Admin allows in billing (Ed, 2026-12-02), or None = all of them."""
    raw = db.setting(f"allowed_items:{company}")
    return json.loads(raw) if raw else None


def set_allowed_items(company, ids):
    if ids is None:
        db.run("DELETE FROM settings WHERE key=?", (f"allowed_items:{company}",))
        return
    known = {i["id"] for i in all_items(company)}
    ids = sorted({str(i) for i in ids if str(i) in known})
    if not ids:
        raise BLError("Tick at least one product/service, or use Allow all.")
    db.set_setting(f"allowed_items:{company}", json.dumps(ids))


def items(company):
    """The products/services billing offers to pick: the Admin's list, or all when no list is set."""
    allowed = allowed_items(company)
    found = all_items(company)
    return found if allowed is None else [i for i in found if i["id"] in set(allowed)]


# Printed invoice fields billing fills (Ed, 2026-11-30). Names are what each QuickBooks file calls the field;
# an admin can change them on Admin > QuickBooks because the sandboxes and the live files differ.
FIELD_ROLES = {"po": "Customer ref # / PO", "location": "Office (Location)", "installation": "Installation"}
DEFAULT_FIELD_NAMES = {
    "labs": {"po": "P.O.#/ Order#", "location": "Location", "installation": "Installation/Port"},
    "labs-sg": {"po": "Order No", "location": "", "installation": "Port"},
}
FALLBACK_NAMES = {"po": ["P.O. Number"]}     # the test companies' field


def location_value(company, office, office_name):
    """The text billing puts in the Location field for an office. Admin-set per office (exact QuickBooks dropdown value);
    defaults to the office's name."""
    saved = db.setting(f"qb_location_value:{company}:{office}")
    return saved if saved is not None else office_name


def set_location_values(company, values):
    for office, text in (values or {}).items():
        db.set_setting(f"qb_location_value:{company}:{office}", str(text or "")[:60])


def field_names(company):
    saved = db.setting(f"qb_field_names:{company}")
    names = dict(DEFAULT_FIELD_NAMES.get(company, {}))
    if saved:
        names.update(json.loads(saved))
    return {role: names.get(role, "") for role in FIELD_ROLES}


def set_field_names(company, names):
    clean = {role: str(names.get(role) or "").strip()[:60] for role in FIELD_ROLES if role in names}
    current = field_names(company)
    current.update(clean)
    db.set_setting(f"qb_field_names:{company}", json.dumps(current))
    forget_fields(company)


def _key(name):
    return re.sub(r"[^a-z0-9#]", "", (name or "").lower())


def invoice_fields(company):
    """{role: {id, name, type} or None}: the QuickBooks custom field each value goes in."""
    return _cached("fields", company, lambda: _invoice_fields(company))


def forget_fields(company):
    with _lock:
        _lists.pop(("fields", company), None)


def _invoice_fields(company):
    names = field_names(company)
    known = sales_custom_fields(company) + invoice_custom_fields(company)
    out = {}
    for role in FIELD_ROLES:
        fallback = FALLBACK_NAMES.get(role, []) if config.QBO_MODE != "production" else []
        wanted = [n for n in [names.get(role)] + fallback if n]
        found = next((f for n in wanted for f in known if _key(f["name"]) == _key(n)), None)
        key = f"qb_field:{company}:{role}"
        if found:   # remember it: a new-style field is only seen on invoices that have a value in it
            db.set_setting(key, json.dumps(found))
        else:
            saved = db.setting(key)
            saved = json.loads(saved) if saved else None
            found = saved if saved and any(_key(saved["name"]) == _key(n) for n in wanted) else None
        out[role] = found
    return out


FAKE_FIELDS = {"labs": ["P.O.#/ Order#", "Location", "Installation/Port"], "labs-sg": ["Order No", "Port", "Survey ID", "Agent"]}


def sales_custom_fields(company):
    if fake():
        return [{"id": str(i + 1), "name": n, "type": "StringType"} for i, n in enumerate(FAKE_FIELDS.get(company, []))]
    prefs = _api(company, "GET", "/preferences").get("Preferences", {})
    flat = {}

    def walk(x):
        if isinstance(x, dict):
            if "Name" in x and any(k in x for k in ("BooleanValue", "StringValue")):
                flat[x["Name"]] = x.get("BooleanValue", x.get("StringValue"))
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk((prefs.get("SalesFormsPrefs") or {}).get("CustomField") or [])
    return [{"id": str(n), "name": flat.get(f"SalesFormsPrefs.SalesCustomName{n}") or f"Custom field {n}"}
            for n in (1, 2, 3) if flat.get(f"SalesFormsPrefs.UseSalesCustom{n}") in (True, "true")]


def invoice_custom_fields(company):
    """Custom fields seen on recent invoices. Fields made on QuickBooks' newer Lists > Custom fields page are not in
    Preferences, but invoices carry them (DefinitionId + Name), so this finds them too."""
    if fake():
        return []
    data = _api(company, "GET", "/query", params={
        "query": "SELECT * FROM Invoice ORDERBY MetaData.LastUpdatedTime DESC STARTPOSITION 1 MAXRESULTS 30",
        "include": "enhancedAllCustomFields"})
    seen = {}
    for inv in (data.get("QueryResponse") or {}).get("Invoice", []) or []:
        for f in inv.get("CustomField") or []:
            if f.get("DefinitionId") and f.get("Name"):
                seen.setdefault(str(f["DefinitionId"]), {"id": str(f["DefinitionId"]), "name": f["Name"],
                                                          "type": f.get("Type") or "StringType"})
    return list(seen.values())


def locations(company):
    return _cached("locations", company, lambda: _locations(company))


def tax_codes(company):
    return _cached("tax", company, lambda: _tax_codes(company))


def _items(company):
    if fake():
        base = 200 if company == "labs" else 600
        return [{"id": str(base + i), "name": n} for i, n in FAKE_ITEMS]
    found = _query(company, "SELECT Id, Name FROM Item WHERE Active = true AND Type IN ('Service', 'NonInventory')")
    return sorted(({"id": str(i["Id"]), "name": i.get("Name", "")} for i in found), key=lambda x: x["name"].lower())


def _locations(company):
    if fake():
        base = 1 if company == "labs" else 11
        names = FAKE_COUNTRIES if company in config.COUNTRY_LOCATION_COMPANIES else FAKE_LOCATIONS
        return [{"id": str(base + i), "name": n} for i, n in enumerate(names)]
    found = _query(company, "SELECT Id, Name FROM Department WHERE Active = true")
    return sorted(({"id": str(d["Id"]), "name": d.get("Name", "")} for d in found), key=lambda x: x["name"].lower())


def _tax_codes(company):
    if fake():
        return [{"id": "NON", "name": "Not taxable"}, {"id": "TAX", "name": "Taxable"}]
    found = _query(company, "SELECT Id, Name FROM TaxCode WHERE Active = true")
    return [{"id": str(t["Id"]), "name": t.get("Name", "")} for t in found]


# ---------------------------------------------------------------- invoices

_terms = {}   # (company, customer id) -> (time, term id or None); (company, "*default") -> default term id


def invoice_term(company, customer_id):
    """The QuickBooks term for a new invoice: the customer's own terms, else the term named config.DEFAULT_TERMS
    (Ed, 2026-12-03: Net 30 Upon Receipt), else None (QuickBooks' company default)."""
    if fake():
        return None
    now = time.time()
    with _lock:
        hit = _terms.get((company, customer_id))
    if not hit or now - hit[0] > 600:
        cust = _api(company, "GET", f"/customer/{customer_id}").get("Customer") or {}
        hit = (now, str((cust.get("SalesTermRef") or {}).get("value") or "") or None)
        with _lock:
            _terms[(company, customer_id)] = hit
    if hit[1]:
        return hit[1]
    with _lock:
        dflt = _terms.get((company, "*default"))
    if not dflt or now - dflt[0] > 600:
        found = None
        if config.DEFAULT_TERMS:
            want = " ".join(config.DEFAULT_TERMS.split()).lower()
            found = next((str(t["Id"]) for t in _query(company, "SELECT Id, Name FROM Term WHERE Active = true")
                          if " ".join(str(t.get("Name") or "").split()).lower() == want), None)
            if not found:
                logging.getLogger(__name__).warning("Term %r not found in QuickBooks company %s", config.DEFAULT_TERMS, company)
        dflt = (now, found)
        with _lock:
            _terms[(company, "*default")] = dflt
    return dflt[1]


def default_term(company):
    """{id, name} of the term named config.DEFAULT_TERMS in this company, or None."""
    want = " ".join(config.DEFAULT_TERMS.split()).lower()
    return next(({"id": str(t["Id"]), "name": t.get("Name")} for t in _query(company, "SELECT Id, Name FROM Term WHERE Active = true")
                 if " ".join(str(t.get("Name") or "").split()).lower() == want), None)


def set_customer_terms(company, apply=False, limit=40):
    """Ed, 2026-12-03: every active customer gets the default term. Dry run counts; apply updates up to `limit`
    customers per call (sparse update of SalesTermRef only) so one request stays short. Call again until done."""
    term = default_term(company)
    if not term:
        raise BLError(f"QuickBooks company {config.COMPANIES.get(company, company)} has no active term named "
                      f"{config.DEFAULT_TERMS!r}. Add it in QuickBooks first (Settings > All lists > Terms).")
    todo = [c for c in _query(company, "SELECT Id, SyncToken, DisplayName, SalesTermRef FROM Customer WHERE Active = true")
            if str((c.get("SalesTermRef") or {}).get("value") or "") != term["id"]]
    done, failed = [], []
    if apply:
        for c in todo[:max(1, int(limit))]:
            try:
                _api(company, "POST", "/customer", {"Id": c["Id"], "SyncToken": c["SyncToken"], "sparse": True,
                                                    "SalesTermRef": {"value": term["id"]}})
                done.append(c.get("DisplayName"))
            except BLError as err:
                failed.append({"customer": c.get("DisplayName"), "error": err.message})
        with _lock:
            for k in [k for k in _terms if k[0] == company]:
                _terms.pop(k, None)
        logging.getLogger(__name__).warning("Customer terms set to %s in %s: %d done, %d failed",
                                            term["name"], company, len(done), len(failed))
    return {"company": company, "term": term["name"], "to_change": len(todo) - len(done), "changed": len(done),
            "failed": failed, "sample": [c.get("DisplayName") for c in todo[:10]] if not apply else done[:10]}


def create_invoice(company, inv, request_id):
    """inv: {customer_id, location_id, txn_date, tax_code, memo, ref, lines: [{item_id, description, amount_cents}]}.
    request_id makes a repeat of the same send return the same invoice instead of a second one."""
    body = {} if fake() else {
        "CustomerRef": {"value": inv["customer_id"]},
        "DepartmentRef": {"value": inv["location_id"]},
        "TxnDate": inv["txn_date"],
        "PrivateNote": REF_PREFIX + inv["ref"],
        "Line": _lines_body(inv),
    }
    if not fake():
        term = invoice_term(company, inv["customer_id"])
        if term:
            body["SalesTermRef"] = {"value": term}     # QuickBooks works out the due date from the term
    if config.SEND_CUSTOMER_MEMO and body:
        body["CustomerMemo"] = {"value": inv["memo"][:1000]}
    if inv.get("doc_number"):
        body["DocNumber"] = inv["doc_number"]          # billing's own number, e.g. INV-W-AA001
    else:
        # Ask QuickBooks to give the invoice its next printed number, even when
        # "Custom transaction numbers" is turned on in the company.
        body["AutoDocNumber"] = True
    if inv.get("global_tax"):
        body["GlobalTaxCalculation"] = "TaxExcluded"
    fields = [f for f in inv.get("fields") or [] if sendable(company, f["id"], f["value"])]

    def _post_invoice(company, body, fields, request_id):
        if not fake():
            return _post_real(company, body, fields, request_id)
        refused = set((db.setting("fake_dropdown_ids") or "").split(","))   # tests: these fake fields act as dropdowns
        if any(f["id"] in refused for f in fields):
            raise QBError("QuickBooks refused the request: Business Validation Error: Missing allowed value", status=400)
        return {"Invoice": _fake_create(company, {**inv, "fields": fields}, request_id)}
    try:
        data = _post_invoice(company, body, fields, request_id)
    except QBError as err:
        # A dropdown custom field only takes the number of one of its options, and QuickBooks does not let billing
        # read the options. When it refuses a value ("Missing allowed value"), find the field(s) by sending without
        # them, remember them as dropdowns, and leave them blank from then on rather than block the invoice.
        if DROPDOWN_REFUSED not in str(err) or not fields:
            raise
        data, dropped = None, None
        subsets = [c for n in range(1, len(fields) + 1) for c in itertools.combinations(fields, n)]
        for i, drop in enumerate(subsets, 1):
            keep = [f for f in fields if f not in drop]
            try:
                data = _post_invoice(company, body, keep, f"{request_id}-f{i}")
            except QBError as again:
                if DROPDOWN_REFUSED in str(again):
                    continue
                raise
            dropped = drop
            break
        if data is None:
            raise
        for f in dropped:
            db.set_setting(f"qb_dropdown:{company}:{f['id']}", f["name"])
        fields = [f for f in fields if f not in dropped]
    inv["fields_left_blank"] = [f["name"] for f in inv.get("fields") or [] if f not in fields]
    inv["fields"] = fields
    return data["Invoice"] if fake() else _norm(data["Invoice"])


DROPDOWN_REFUSED = "Missing allowed value"


def _lines_body(inv):
    out = [{"DetailType": "SalesItemLineDetail", "Amount": _dollars(l["amount_cents"]),
            "Description": l["description"][:4000],
            "SalesItemLineDetail": {"ItemRef": {"value": l["item_id"]}, "Qty": 1,
                                    "UnitPrice": _dollars(l["amount_cents"]),
                                    **({"ServiceDate": l["service_date"]} if l.get("service_date") else {}),
                                    **({"TaxCodeRef": {"value": inv["tax_code"]}} if inv.get("tax_code") else {})}}
           for l in inv["lines"]]
    disc = inv.get("discount")
    if disc:
        # QuickBooks' invoice Discount (needs "Discount" on in the company's sales settings). It is taken off the
        # lines' subtotal; QuickBooks posts it to its discount account.
        out.append({"DetailType": "DiscountLineDetail", "Amount": _dollars(disc["amount_cents"]),
                    "DiscountLineDetail": ({"PercentBased": True, "DiscountPercent": disc["value"]}
                                           if disc["percent"] else {"PercentBased": False})})
    return out


def find_by_doc_number(company, number):
    """Ids of the invoices in this QuickBooks company that have this invoice number (voided ones too)."""
    number = str(number or "").strip()
    if not number:
        return []
    if fake():
        return [json.loads(r["data"])["id"] for r in db.rows("SELECT data FROM fake_qbo WHERE company=?", (company,))
                if (json.loads(r["data"]).get("doc_number") or "").upper() == number.upper()]
    safe = number.replace("\\", "").replace("'", "\\'")
    return [str(i["Id"]) for i in _query(company, f"SELECT Id FROM Invoice WHERE DocNumber = '{safe}'")]


def update_invoice(company, qb_id, inv, memo=False):
    """Change an invoice already in QuickBooks (Ed, 2026-12-02): the same invoice and number, a sparse update of
    the date, Location, lines, discount and billing's printed fields. Other fields (terms, email, other custom
    fields) are left as they are. The due date moves with the invoice date. memo: also replace the message."""
    fields = [f for f in inv.get("fields") or [] if sendable(company, f["id"], f["value"])]
    if fake():
        data = get_invoice(company, qb_id)
        if data.get("voided"):
            raise QBError("QuickBooks refused the request: the invoice is voided.", status=400)
        lines = [{"amount_cents": l["amount_cents"], "description": l["description"], "item_id": l["item_id"],
                  "service_date": l.get("service_date")} for l in inv["lines"]]
        discount = (inv.get("discount") or {}).get("amount_cents") or 0
        sub = sum(l["amount_cents"] for l in lines) - discount
        tax = int(round(sub * 0.0825)) if (data.get("tax_cents") or inv.get("tax_code") == "TAX") else 0
        paid = data["total_cents"] - data.get("balance_cents", data["total_cents"])
        if inv.get("doc_number"):
            data["doc_number"] = inv["doc_number"]
        data.update(txn_date=inv["txn_date"], location_id=inv["location_id"], lines=lines, discount_cents=discount,
                    tax_cents=tax, total_cents=sub + tax, balance_cents=sub + tax - paid,
                    custom_fields={**(data.get("custom_fields") or {}), **{f["id"]: f["value"][:31] for f in fields}})
        _fake_save(company, data)
        return data
    current = _api(company, "GET", f"/invoice/{qb_id}", params={"include": "enhancedAllCustomFields"})["Invoice"]
    body = {"Id": current["Id"], "SyncToken": current["SyncToken"], "sparse": True,
            "CustomerRef": current["CustomerRef"], "DepartmentRef": {"value": inv["location_id"]},
            "TxnDate": inv["txn_date"], "Line": _lines_body(inv)}
    if current.get("DueDate") and current.get("TxnDate") and current["TxnDate"] != inv["txn_date"]:
        days = (datetime.date.fromisoformat(current["DueDate"]) - datetime.date.fromisoformat(current["TxnDate"])).days
        body["DueDate"] = (datetime.date.fromisoformat(inv["txn_date"]) + datetime.timedelta(days=days)).isoformat()
    if inv.get("doc_number") and inv["doc_number"] != current.get("DocNumber"):
        body["DocNumber"] = inv["doc_number"]
    if memo and config.SEND_CUSTOMER_MEMO:
        body["CustomerMemo"] = {"value": (inv.get("memo") or "")[:1000]}
    if fields or current.get("CustomField"):
        keep = {str(f.get("DefinitionId")): {k: f[k] for k in ("DefinitionId", "Name", "Type", "StringValue") if k in f}
                for f in current.get("CustomField") or [] if f.get("DefinitionId")}
        for f in fields:
            keep[str(f["id"])] = {"DefinitionId": f["id"], "Name": f["name"], "Type": f.get("type") or "StringType",
                                  "StringValue": (f["value"].strip() if f["value"].strip().isdigit() else f["value"])[:31]}
        body["CustomField"] = list(keep.values())
    data = _api(company, "POST", "/invoice", body, params={"include": "enhancedAllCustomFields"})
    return _norm(data["Invoice"])


def is_dropdown(company, field_id):
    return bool(db.setting(f"qb_dropdown:{company}:{field_id}"))


def sendable(company, field_id, value):
    """A dropdown field takes only one of its option numbers (Ed 2026-12-02: labs printed Location stays a dropdown,
    each office's option number is set on Admin > QuickBooks). Text for a dropdown is left blank."""
    return not is_dropdown(company, field_id) or str(value).strip().isdigit()


def _post_real(company, body, fields, request_id):
    body = dict(body)
    if fields:
        # Printed invoice fields (PO, Location, Installation); a value holds up to 31 characters.
        body["CustomField"] = [{"DefinitionId": f["id"], "Name": f["name"], "Type": f.get("type") or "StringType",
                                "StringValue": (f["value"].strip() if f["value"].strip().isdigit() else f["value"])[:31]}
                               for f in fields]
    # include=enhancedAllCustomFields lets QuickBooks read and write fields made on the newer Custom fields page.
    return _api(company, "POST", "/invoice", body, params={"requestid": request_id, "include": "enhancedAllCustomFields"})


def get_invoice(company, qb_id):
    """Raises NotFound if the invoice was deleted."""
    if fake():
        found = db.row("SELECT data FROM fake_qbo WHERE company=? AND id=?", (company, str(qb_id)))
        if not found:
            raise NotFound()
        data = json.loads(found["data"])
        if db.setting(f"fake_paid:{company}:{data['id']}") == "1":
            data["balance_cents"] = 0
        elif db.setting(f"fake_part_paid:{company}:{data['id']}"):
            data["balance_cents"] = data["total_cents"] - int(db.setting(f"fake_part_paid:{company}:{data['id']}"))
        return data
    return _norm(_api(company, "GET", f"/invoice/{qb_id}", params={"include": "enhancedAllCustomFields"})["Invoice"])


def raw_custom_fields(company, doc_number):
    """Admin check: the custom fields QuickBooks holds on one invoice, as QuickBooks sends them."""
    safe = re.sub(r"[^A-Za-z0-9-]", "", str(doc_number or ""))
    data = _api(company, "GET", "/query", params={
        "query": f"SELECT * FROM Invoice WHERE DocNumber = '{safe}'", "include": "enhancedAllCustomFields"})
    return [{"id": i.get("Id"), "doc_number": i.get("DocNumber"), "custom_fields": i.get("CustomField")}
            for i in (data.get("QueryResponse") or {}).get("Invoice", []) or []]


def probe_custom_field(company, field_id, values):
    """Admin check, sandbox only: for each value, make a $1 invoice that writes it to one custom field, read back what
    QuickBooks kept, then delete the test invoice. Answers 'can the API fill a dropdown field, and with what?'"""
    if config.QBO_MODE != "sandbox":
        raise QBError("This check only runs against the QuickBooks sandbox.", status=400)
    known = {f["id"]: f for f in sales_custom_fields(company) + invoice_custom_fields(company)}
    field = known.get(str(field_id))
    if not field:
        raise QBError("That field id is not on any recent invoice. Fill it on one invoice in QuickBooks first.", status=400)
    q = (_api(company, "GET", "/query", params={"query": "SELECT * FROM Customer MAXRESULTS 1"}).get("QueryResponse") or {})
    item = (_api(company, "GET", "/query", params={"query": "SELECT * FROM Item WHERE Type = 'Service' MAXRESULTS 1"})
            .get("QueryResponse") or {}).get("Item", [{}])[0]
    out = []
    for value in values[:6]:
        body = {"CustomerRef": {"value": q["Customer"][0]["Id"]}, "PrivateNote": "LABS billing field check (deleted)",
                "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 1,
                          "SalesItemLineDetail": {"ItemRef": {"value": item["Id"]}, "Qty": 1, "UnitPrice": 1}}],
                "CustomField": [{"DefinitionId": field["id"], "Name": field["name"], "Type": field.get("type") or "StringType",
                                 "StringValue": str(value)[:31]}]}
        try:
            made = _api(company, "POST", "/invoice", body, params={"include": "enhancedAllCustomFields"})["Invoice"]
        except QBError as err:
            out.append({"value": value, "accepted": False, "error": str(err)})
            continue
        back = _api(company, "GET", f"/invoice/{made['Id']}", params={"include": "enhancedAllCustomFields"})["Invoice"]
        kept = next((f.get("StringValue") for f in back.get("CustomField") or [] if str(f.get("DefinitionId")) == field["id"]), None)
        _api(company, "POST", "/invoice", {"Id": back["Id"], "SyncToken": back["SyncToken"]}, params={"operation": "delete"})
        out.append({"value": value, "accepted": True, "kept": kept, "field_as_returned":
                    next((f for f in back.get("CustomField") or [] if str(f.get("DefinitionId")) == field["id"]), None)})
    return {"field": field, "results": out}


def void_invoice(company, qb_id):
    if fake():
        data = get_invoice(company, qb_id)
        data.update(voided=True, total_cents=0, private_note="Voided - " + data["private_note"],
                    lines=[dict(l, amount_cents=0) for l in data["lines"]])
        _fake_save(company, data)
        return data
    current = _api(company, "GET", f"/invoice/{qb_id}")["Invoice"]
    data = _api(company, "POST", "/invoice", {"Id": current["Id"], "SyncToken": current["SyncToken"]},
                params={"operation": "void"})
    return _norm(data["Invoice"])


def recent_invoices(company, since_date):
    """Every invoice dated on or after since_date (YYYY-MM-DD)."""
    if fake():
        found = [json.loads(r["data"]) for r in db.rows("SELECT data FROM fake_qbo WHERE company=?", (company,))]
        return [i for i in found if (i["txn_date"] or "") >= since_date]
    return [_norm(i) for i in _query(company, f"SELECT * FROM Invoice WHERE TxnDate >= '{since_date}'")]


def open_balances(company):
    """Invoices with money still owed: [{id, balance_cents, due_date}]."""
    if fake():
        out = []
        for r in db.rows("SELECT id, data FROM fake_qbo WHERE company=?", (company,)):
            d = json.loads(r["data"])
            if d.get("voided") or db.setting(f"fake_paid:{company}:{d['id']}") == "1":
                continue
            due = d.get("due_date") or (datetime.date.fromisoformat(d["txn_date"]) + datetime.timedelta(days=30)).isoformat()
            out.append({"id": str(d["id"]), "balance_cents": d["total_cents"], "due_date": due})
        return out
    found = _query(company, "SELECT Id, Balance, DueDate FROM Invoice WHERE Balance > '0'")
    return [{"id": str(i["Id"]), "balance_cents": _cents(i.get("Balance")), "due_date": i.get("DueDate")} for i in found]


def find_by_ref(company, ref, since_date):
    """Billing's own invoice with this billing reference, if QuickBooks has one (after a failed send)."""
    for inv in recent_invoices(company, since_date):
        if inv["private_note"].endswith(REF_PREFIX + ref):
            return inv
    return None


def ref_of(inv):
    note = inv.get("private_note") or ""
    return note.split(REF_PREFIX, 1)[1].strip() if REF_PREFIX in note else None


# ---------------------------------------------------------------- change notifications (webhooks)

def webhook_changes(body, signature):
    """Checks Intuit's signature and returns [(company, invoice id, operation)] for invoices."""
    if fake():
        return []
    expected = base64.b64encode(hmac.new(config.QBO_WEBHOOK_TOKEN.encode(), body, hashlib.sha256).digest()).decode()
    if not signature or not hmac.compare_digest(expected, signature):
        raise BLError("Bad signature.", code="forbidden", status=403)
    realms = {r["realm_id"]: r["company"] for r in db.rows("SELECT company, realm_id FROM qbo_links")}
    found = []
    for note in json.loads(body or b"{}").get("eventNotifications", []):
        company = realms.get(str(note.get("realmId")))
        for entity in (note.get("dataChangeEvent") or {}).get("entities", []):
            if company and entity.get("name") == "Invoice":
                found.append((company, str(entity.get("id")), entity.get("operation")))
    return found


# ---------------------------------------------------------------- pretend QuickBooks (desktop)

def _fake_save(company, data):
    db.run("DELETE FROM fake_qbo WHERE company=? AND id=?", (company, data["id"]))
    db.run("INSERT INTO fake_qbo (company, id, request_id, data) VALUES (?,?,?,?)",
           (company, data["id"], data.get("request_id"), json.dumps(data)))


def _fake_create(company, inv, request_id):
    again = db.row("SELECT data FROM fake_qbo WHERE company=? AND request_id=?", (company, request_id))
    if again:
        return json.loads(again["data"])
    if db.setting("fake_fail_next") == "1":
        db.set_setting("fake_fail_next", "0")
        # The invoice IS created, but the answer never arrives (like a timeout).
        _fake_store_new(company, inv, request_id)
        raise QBError("QuickBooks did not answer in time (test: simulated timeout).")
    return _fake_store_new(company, inv, request_id)


def _fake_store_new(company, inv, request_id):
    n = len(db.rows("SELECT id FROM fake_qbo WHERE company=?", (company,)))
    lines = [{"amount_cents": l["amount_cents"], "description": l["description"], "item_id": l["item_id"],
              "service_date": l.get("service_date")} for l in inv["lines"]]
    # Pretend Texas sales tax: 8.25% on lines with the taxable code, or on everything when the test tool asks.
    subtotal = sum(l["amount_cents"] for l in lines)
    discount = (inv.get("discount") or {}).get("amount_cents") or 0
    subtotal -= discount
    forced = _flag("fake_tax_next")
    tax = int(round(subtotal * 0.0825)) if (inv.get("tax_code") == "TAX" or forced) else 0
    data = {"id": str(9000 + n + (0 if company == "labs" else 500)),
            "doc_number": None if _flag("fake_no_number_next") else (
                inv.get("doc_number") or str((1045 if company == "labs" else 2210) + n)),
            "customer_id": inv["customer_id"], "location_id": inv["location_id"], "txn_date": inv["txn_date"],
            "currency": ("SGD" if inv.get("currency") == "USD" else "USD") if _flag("fake_currency_next")
                        else (inv.get("currency") or "USD"),
            "total_cents": subtotal + tax, "tax_cents": tax, "private_note": REF_PREFIX + inv["ref"],
            "voided": False, "lines": lines, "request_id": request_id, "discount_cents": discount,
            "balance_cents": subtotal + tax,
            "custom_fields": {f["id"]: f["value"][:31] for f in inv.get("fields") or []}}
    _fake_save(company, data)
    return data


def _flag(key):
    if db.setting(key) == "1":
        db.set_setting(key, "0")
        return True
    return False


def fake_set_number(company, qb_id, number):
    """Test tool: someone types the invoice number in QuickBooks."""
    data = get_invoice(company, qb_id)
    data["doc_number"] = number
    _fake_save(company, data)


def fake_edit(company, qb_id, add_cents):
    """Test tool: someone changes an invoice directly in QuickBooks."""
    data = get_invoice(company, qb_id)
    data["lines"][0]["amount_cents"] += add_cents
    data["total_cents"] += add_cents
    _fake_save(company, data)


def fake_delete(company, qb_id):
    db.run("DELETE FROM fake_qbo WHERE company=? AND id=?", (company, str(qb_id)))


def fake_manual(company, job_number):
    """Test tool: someone makes an invoice for a job by hand in QuickBooks, outside billing."""
    n = len(db.rows("SELECT id FROM fake_qbo WHERE company=?", (company,)))
    data = {"id": str(9000 + n + (0 if company == "labs" else 500)),
            "doc_number": str((1045 if company == "labs" else 2210) + n), "customer_id": "105", "location_id": "1",
            "txn_date": time.strftime("%Y-%m-%d"), "total_cents": 50000, "private_note": "",
            "voided": False, "lines": [{"amount_cents": 50000, "description": f"{job_number} survey", "item_id": "200"}],
            "request_id": None}
    _fake_save(company, data)
    return data


# ---------------------------------------------------------------- printable invoice

def _addr_lines(addr):
    """A QuickBooks address as printable lines (free-form Line1-5 or street/city/state/zip)."""
    if not addr:
        return []
    out = [addr.get(k) for k in ("Line1", "Line2", "Line3", "Line4", "Line5") if addr.get(k)]
    city = " ".join(x for x in [", ".join(x for x in [addr.get("City"), addr.get("CountrySubDivisionCode")] if x),
                                addr.get("PostalCode")] if x)
    if city:
        out.append(city)
    if addr.get("Country"):
        out.append(addr["Country"])
    return [str(x).strip() for x in out if str(x).strip()]


def print_data(company, qb_id):
    """What billing's own invoice PDF shows (Ed 2026-12-03: QuickBooks always prints the customer's Ship to on app
    invoices, so billing draws the invoice itself, without Ship to). Read live from QuickBooks."""
    if fake():
        data = get_invoice(company, qb_id)
        items = {str(i["id"]): i["name"] for i in all_items(company)}
        return {"doc_number": data.get("doc_number"), "txn_date": data["txn_date"], "due_date": None,
                "terms": config.DEFAULT_TERMS, "memo": "", "currency": data.get("currency") or "USD",
                "customer": {"name": f"Customer {data['customer_id']}", "bill_to": ["1 Harbor Way", "Long Beach, CA 90802"]},
                "company": {"name": config.COMPANIES.get(company, company), "address": ["123 Test St", "Wilmington, CA 90744"],
                            "email": "accounting@example.com", "phone": ""},
                "fields": [{"name": f"Field {k}", "value": v} for k, v in (data.get("custom_fields") or {}).items() if v],
                "lines": [{"service_date": l.get("service_date"), "item": items.get(str(l.get("item_id")), ""),
                           "description": l["description"], "qty": 1, "rate_cents": l["amount_cents"],
                           "amount_cents": l["amount_cents"]} for l in data["lines"]],
                "discount_cents": data.get("discount_cents") or 0, "tax_cents": data.get("tax_cents") or 0,
                "total_cents": data["total_cents"], "balance_cents": data.get("balance_cents", data["total_cents"])}
    inv = _api(company, "GET", f"/invoice/{qb_id}", params={"include": "enhancedAllCustomFields"})["Invoice"]
    cust = _api(company, "GET", f"/customer/{inv['CustomerRef']['value']}").get("Customer") or {}
    info = _company_info(company)
    hide = {x.strip().lower() for x in config.PDF_HIDE_FIELDS.split(",") if x.strip()}
    lines = []
    for l in inv.get("Line", []):
        if l.get("DetailType") != "SalesItemLineDetail":
            continue
        d = l.get("SalesItemLineDetail") or {}
        lines.append({"service_date": d.get("ServiceDate"), "item": (d.get("ItemRef") or {}).get("name") or "",
                      "description": l.get("Description") or "", "qty": d.get("Qty"),
                      "rate_cents": _cents(d.get("UnitPrice")) if d.get("UnitPrice") is not None else None,
                      "amount_cents": _cents(l.get("Amount"))})
    return {
        "doc_number": inv.get("DocNumber"), "txn_date": inv.get("TxnDate"), "due_date": inv.get("DueDate"),
        "terms": (inv.get("SalesTermRef") or {}).get("name") or "",
        "memo": (inv.get("CustomerMemo") or {}).get("value") or "",
        "currency": (inv.get("CurrencyRef") or {}).get("value") or "USD",
        "customer": {"name": (inv.get("CustomerRef") or {}).get("name") or cust.get("DisplayName") or "",
                     "company_name": cust.get("CompanyName") or "",
                     "bill_to": _addr_lines(inv.get("BillAddr") or cust.get("BillAddr"))},
        "company": info,
        "fields": [{"name": f.get("Name") or "", "value": f.get("StringValue")} for f in inv.get("CustomField") or []
                   if f.get("StringValue") and (f.get("Name") or "").strip().lower() not in hide],
        "lines": lines,
        "discount_cents": sum(_cents(l.get("Amount")) for l in inv.get("Line", []) if l.get("DetailType") == "DiscountLineDetail"),
        "tax_cents": _cents((inv.get("TxnTaxDetail") or {}).get("TotalTax") or 0),
        "total_cents": _cents(inv.get("TotalAmt")),
        "balance_cents": _cents(inv.get("Balance")) if inv.get("Balance") is not None else _cents(inv.get("TotalAmt")),
    }


def _company_info(company):
    def load():
        realm = _link(company)["realm_id"]
        c = _api(company, "GET", f"/companyinfo/{realm}").get("CompanyInfo") or {}
        return {"name": c.get("CompanyName") or c.get("LegalName") or "",
                "address": _addr_lines(c.get("CompanyAddr")),
                "email": (c.get("Email") or {}).get("Address") or "",
                "phone": (c.get("PrimaryPhone") or {}).get("FreeFormNumber") or ""}
    return _cached("companyinfo", company, load)
