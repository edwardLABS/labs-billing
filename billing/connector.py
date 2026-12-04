"""The customer connector: the shared customer list and each customer's QuickBooks ID per company.

"live": HTTPS calls to the hosted connector with billing's app identity ("Billing" role).
"fake": built-in sample customers, for desktop testing.
"""
import threading
import time

from . import config, services
from .auth import BLError

_cache = {"at": 0, "list": None, "failed_at": 0, "error": None}
FAIL_SECONDS = 60   # after the connector fails, don't call it again for this long (one wait, not one per job)
_lock = threading.Lock()

# Register ID -> name and QuickBooks IDs per company. Matches the job log's sample jobs.
FAKE = [
    {"id": 1, "name": "Acme Marine", "active": True,
     "files": {"labs": {"qb_id": "101", "display_name": "Acme Marine", "active": True},
               "labs-sg": {"qb_id": "501", "display_name": "Acme Marine Pte", "active": True}}},
    {"id": 2, "name": "Gulf Shipping", "active": True,
     "files": {"labs": {"qb_id": "102", "display_name": "Gulf Shipping LLC", "active": True}}},
    {"id": 3, "name": "Delta Oil", "active": True,
     "files": {"labs-sg": {"qb_id": "503", "display_name": "Delta Oil (SG)", "active": True}}},
    {"id": 4, "name": "Chevron Marine Products", "active": True,
     "files": {"labs": {"qb_id": "104", "display_name": "Chevron Marine Products", "active": True}}},
    {"id": 5, "name": "Shell Marine", "active": True,
     "files": {"labs": {"qb_id": "105", "display_name": "Shell Marine", "active": True}}},
]


def _all(force=False):
    with _lock:
        if not force and _cache["list"] is not None and time.time() - _cache["at"] < 300:
            return _cache["list"]
        if config.CONNECTOR_MODE == "live":
            if not force and _cache["error"] is not None and time.time() - _cache["failed_at"] < FAIL_SECONDS:
                if _cache["list"] is not None:
                    return _cache["list"]          # connector down: keep using the last list we had
                raise _cache["error"]
            try:
                status, data = services.call("customer connector", config.CONNECTOR_URL, config.CONNECTOR_SCOPE,
                                             "GET", "/api/register/customers?files=1&inactive=1")
                if status != 200 or not isinstance(data, list):
                    raise services.Unavailable("customer connector", f"HTTP {status}")
            except BLError as err:
                _cache.update(failed_at=time.time(), error=err)
                if _cache["list"] is not None:
                    return _cache["list"]
                raise
            _cache["error"] = None
            found = data
        else:
            found = FAKE
        _cache.update(at=time.time(), list=found)
        return found


def list_age():
    """Seconds since the customer list was fetched; None if not cached, or the connector failed in the last minute."""
    with _lock:
        if _cache["list"] is None:
            return None
        if _cache["error"] is not None and time.time() - _cache["failed_at"] < FAIL_SECONDS:
            return None
        return time.time() - _cache["at"]


def realms_age():
    with _lock:
        return None if _realms["map"] is None else time.time() - _realms["at"]


def customers(q=""):
    q = q.strip().lower()
    return [{"id": c["id"], "name": c["name"], "active": c.get("active", True), "companies": sorted((c.get("files") or {}).keys())}
            for c in _all() if not q or q in c["name"].lower()]


def name(register_id):
    found = next((c for c in _all() if c["id"] == register_id), None)
    return found["name"] if found else None


def qb_customer(register_id, company, force=False):
    """The customer's {qb_id, display_name, active} in that QuickBooks company. Raises if missing."""
    found = next((c for c in _all(force) if c["id"] == register_id), None)
    file = ((found or {}).get("files") or {}).get(company)
    if not file:
        label = config.COMPANIES.get(company, company)
        raise BLError(f"{(found or {}).get('name') or 'This customer'} is not set up in QuickBooks company {label}. "
                      "Ask accounting to add it through the customer connector.", code="no_qb_customer")
    return file


def currency(register_id, company):
    """The currency QuickBooks invoices this customer in (files[company].currency from the connector).
    Most are USD; a few labs-sg customers are billed in SGD. Unknown = the usual currency."""
    if config.CONNECTOR_MODE != "live":
        from . import db
        fake = db.setting(f"fake_currency:{register_id}:{company}")
        if fake:
            return fake.upper()
    try:
        file = qb_customer(register_id, company)
    except BLError:
        return config.INVOICE_CURRENCY
    return str(file.get("currency") or config.INVOICE_CURRENCY).upper()


_realms = {"at": 0, "map": None}


def realms(force=False):
    """Which QuickBooks company (realm ID) the connector is connected to, per company key.
    Billing must be on the same one, or the connector's customer IDs would point at the wrong customers."""
    with _lock:
        if not force and _realms["map"] is not None and time.time() - _realms["at"] < 300:
            return _realms["map"]
        if config.CONNECTOR_MODE == "live":
            status, data = services.call("customer connector", config.CONNECTOR_URL, config.CONNECTOR_SCOPE,
                                         "GET", "/api/register/companies")
            if status != 200 or not isinstance(data, list):
                raise services.Unavailable("customer connector", f"HTTP {status}")
            found = {c.get("company"): (c.get("realm_id") or None) for c in data}
        else:
            from . import db
            found = {k: db.setting("fake_connector_realm:" + k) or "fake" for k in config.COMPANIES}
        _realms.update(at=time.time(), map=found)
        return found


def forget_realms():
    with _lock:
        _realms["map"] = None


def sync(company=None):
    """Ask the connector to re-read customers from QuickBooks (when a stored ID turns out stale)."""
    if config.CONNECTOR_MODE == "live":
        body = {"company": company} if company else {}
        services.call("customer connector", config.CONNECTOR_URL, config.CONNECTOR_SCOPE, "POST", "/api/sync", body)
    with _lock:
        _cache["list"] = None
