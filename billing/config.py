"""Settings. On a desktop they come from settings.txt; when hosted they come from
environment variables named BL_<NAME> (which Azure fills from Key Vault)."""
import os
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _read_settings():
    values = {}
    path = pathlib.Path(os.environ.get("BL_SETTINGS_FILE", ROOT / "settings.txt"))
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip().upper()] = value.strip()
    return values


_settings = _read_settings()


def get(name, default=""):
    return os.environ.get("BL_" + name) or _settings.get(name) or default


PORT = int(get("PORT", "3200"))

# Storage. DATABASE_URL (PostgreSQL) when hosted; a local file otherwise.
DATABASE_URL = get("DATABASE_URL")
DB_PATH = pathlib.Path(get("DB_PATH", str(ROOT / "data" / "billing.db")))

# Sign-in. "local": desktop testing; pick any name, role and offices on the page.
# "entra": hosted behind Azure App Service sign-in, roles from Microsoft Entra app roles.
AUTH_MODE = get("AUTH_MODE", "local").lower()

# The three systems billing talks to. "fake" = a built-in stand-in for desktop testing.
JOBLOG_MODE = get("JOBLOG_MODE", "fake").lower()        # fake | live
CONNECTOR_MODE = get("CONNECTOR_MODE", "fake").lower()  # fake | live
QBO_MODE = get("QBO_MODE", "fake").lower()              # fake | sandbox | production

# Billing's own Entra app identity, used to call the job log ("Billing" role) and the connector ("Billing" role).
TENANT_ID = get("TENANT_ID")
CLIENT_ID = get("CLIENT_ID")
CLIENT_SECRET = get("CLIENT_SECRET")
JOBLOG_URL = get("JOBLOG_URL").rstrip("/")
JOBLOG_SCOPE = get("JOBLOG_SCOPE")          # api://<job log app id>/.default
CONNECTOR_URL = get("CONNECTOR_URL").rstrip("/")
CONNECTOR_SCOPE = get("CONNECTOR_SCOPE")    # api://<connector app id>/.default

# QuickBooks Online: billing's own authorization (its own refresh token per company).
QBO_CLIENT_ID = get("QBO_CLIENT_ID")
QBO_CLIENT_SECRET = get("QBO_CLIENT_SECRET")
QBO_REDIRECT_URI = get("QBO_REDIRECT_URI")          # https://<billing host>/qbo/callback
QBO_WEBHOOK_TOKEN = get("QBO_WEBHOOK_TOKEN")        # Intuit webhook verifier token
# Key that encrypts the stored QuickBooks refresh tokens (Fernet key, from Key Vault when hosted).
TOKEN_KEY = get("TOKEN_KEY")

# QuickBooks companies, as key=Name pairs separated by ";". Same keys as the job log and connector.
COMPANIES = {}
for _pair in get("COMPANIES", "labs=LA Bunker Surveyors;labs-sg=LA Singapore Bunker Surveyors").split(";"):
    if "=" in _pair:
        _k, _v = (x.strip() for x in _pair.split("=", 1))
        if _k and _v:
            COMPANIES[_k] = _v

# Invoice numbers. "billing": billing gives each invoice its number when it is approved: the company's
# start (below) then AA001, AA002 ... AA999, AB001, never reset. QuickBooks needs "Custom transaction
# numbers" on. "quickbooks": QuickBooks numbers invoices itself.
INVOICE_NUMBERS = get("INVOICE_NUMBERS", "billing").lower()
# Start of the number per company, as key=start pairs separated by ";". {office} = the office letter,
# which gives each office its own run (labs: INV-W-AA001 Wilmington, INV-H-AA001 Houston); without it the
# whole company shares one run (labs-sg: INV-SG-AA001). Ed, 2026-12-02: dashed format.
INVOICE_FORMATS = {}
for _pair in get("INVOICE_FORMATS", "labs=INV-{office}-;labs-sg=INV-SG-").split(";"):
    if "=" in _pair:
        _k, _v = (x.strip() for x in _pair.split("=", 1))
        if _k and _v:
            INVOICE_FORMATS[_k] = _v.upper().replace("{OFFICE}", "{office}")

# Every customer is billed in this currency, in both QuickBooks companies (labs-sg's home currency is SGD,
# but its customers are set to USD). The read-back flags an invoice in any other currency.
INVOICE_CURRENCY = get("INVOICE_CURRENCY", "USD").upper()
# QuickBooks companies whose invoices may carry a discount (Ed, 2026-12-03: labs only; labs-sg keeps Discount off).
DISCOUNT_COMPANIES = {c.strip() for c in get("DISCOUNT_COMPANIES", "labs").split(",") if c.strip()}

# Companies whose invoices carry no tax code at all (tax-exempt, e.g. the Singapore company, which is GST
# exempt): no TaxCodeRef on lines and no GlobalTaxCalculation, and the read-back expects zero tax.
# An admin can change this per company on the Admin page.
NO_TAX_COMPANIES = [c.strip() for c in get("NO_TAX_COMPANIES", "labs-sg").split(",") if c.strip()]

# Offices whose invoices are taxable, as company:office (e.g. labs:H). None today: Ed corrected on 2026-11-28
# that Texas (Houston) operations are not subject to sales tax. If one ever is, every line on its invoices,
# costs included, gets the company's taxable code and QuickBooks works out the tax. An admin can turn it
# on per office on the Admin page.
TAXABLE_OFFICES = [c.strip() for c in get("TAXABLE_OFFICES", "").split(",") if c.strip()]

# Companies whose QuickBooks Locations are countries where the job is done (China, Singapore, USA...), not
# offices. Accounting picks the country on each draft; it must be picked before approving (Ed, 2026-11-29).
# Other companies use the office's Location set on the Admin page.
COUNTRY_LOCATION_COMPANIES = [c.strip() for c in get("COUNTRY_LOCATION_COMPANIES", "labs-sg").split(",") if c.strip()]

# Time zone for "today" (invoice dates). Pacific unless set.
TIME_ZONE = get("TIME_ZONE", "America/Los_Angeles")

# Offices created on first start: code, name.
DEFAULT_OFFICES = [("H", "Houston"), ("W", "Wilmington"), ("R", "Richmond")]

# Invoice terms (Ed, 2026-12-03): the customer's own QuickBooks terms; customers without terms get this one.
DEFAULT_TERMS = get("DEFAULT_TERMS", "Net 30 Upon Receipt").strip()
# QuickBooks "Note to customer" (Jobs: … / Customer ref # / PO): off (Ed, 2026-12-03); billing keeps it for itself.
SEND_CUSTOMER_MEMO = get("SEND_CUSTOMER_MEMO", "no").strip().lower() in ("1", "yes", "true", "on")
# Invoice custom fields left off billing's own PDF (not printed in QuickBooks either), comma-separated names.
PDF_HIDE_FIELDS = get("PDF_HIDE_FIELDS", "LABS Office,Agent")
# Nightly QuickBooks check: hour of the day (UTC) and how many days back it looks.
CHECK_HOUR_UTC = int(get("CHECK_HOUR_UTC", "10"))   # 10:00 UTC = 2 AM Pacific
CHECK_DAYS = int(get("CHECK_DAYS", "90"))
# How long (seconds) the ready-to-bill list from the job log is reused before asking again.
REFRESH_SECONDS = int(get("REFRESH_SECONDS", "30"))


def problems():
    """Settings that would make a hosted deployment unsafe. Checked at startup."""
    found = []
    if AUTH_MODE not in ("local", "entra"):
        found.append("AUTH_MODE must be 'local' or 'entra'.")
    for name, value, ok in (("JOBLOG_MODE", JOBLOG_MODE, ("fake", "live")),
                            ("CONNECTOR_MODE", CONNECTOR_MODE, ("fake", "live")),
                            ("QBO_MODE", QBO_MODE, ("fake", "sandbox", "production"))):
        if value not in ok:
            found.append(f"{name} must be one of: {', '.join(ok)}.")
    if AUTH_MODE == "entra":
        if not DATABASE_URL:
            found.append("DATABASE_URL is required when hosted.")
        if "fake" in (JOBLOG_MODE, CONNECTOR_MODE, QBO_MODE):
            found.append("Hosted (AUTH_MODE=entra) can't use any fake mode.")
    if JOBLOG_MODE == "live" or CONNECTOR_MODE == "live":
        for name in ("TENANT_ID", "CLIENT_ID", "CLIENT_SECRET"):
            if not get(name):
                found.append(f"{name} is required to call the job log or connector.")
    if JOBLOG_MODE == "live":
        for name in ("JOBLOG_URL", "JOBLOG_SCOPE"):
            if not get(name):
                found.append(f"{name} is required when JOBLOG_MODE=live.")
    if CONNECTOR_MODE == "live":
        for name in ("CONNECTOR_URL", "CONNECTOR_SCOPE"):
            if not get(name):
                found.append(f"{name} is required when CONNECTOR_MODE=live.")
    if QBO_MODE != "fake":
        for name in ("QBO_CLIENT_ID", "QBO_CLIENT_SECRET", "QBO_REDIRECT_URI", "QBO_WEBHOOK_TOKEN", "TOKEN_KEY"):
            if not get(name):
                found.append(f"{name} is required when QBO_MODE={QBO_MODE}.")
    if INVOICE_NUMBERS not in ("billing", "quickbooks"):
        found.append("INVOICE_NUMBERS must be 'billing' or 'quickbooks'.")
    import re as _re
    for _k, _v in INVOICE_FORMATS.items():
        if _k not in COMPANIES or not _re.fullmatch(r"[A-Z0-9-]{0,8}(\{office\})?[A-Z0-9-]{0,8}", _v):
            found.append(f"INVOICE_FORMATS: '{_k}={_v}' needs a known company and letters, digits, - or {{office}}.")
    for url in (JOBLOG_URL, CONNECTOR_URL, QBO_REDIRECT_URI):
        if url and not url.startswith("https://"):
            found.append(f"{url} must be an https address.")
    return found
