"""Who is making the request, what role they have and which offices they work for.

Hosted ("entra"): Azure App Service signs the user in with their Microsoft work account
before the request reaches this app and passes who they are in headers it sets itself.
Roles are the app roles assigned to the user in Microsoft Entra. Offices are set by an
Admin on the billing Admin page.

Desktop ("local"): no sign-in. The page sends the name, role and office picked at the top,
so every role can be tried out on one computer.
"""
import base64
import json
import time

from . import config, db


class BLError(Exception):
    def __init__(self, message, code="invalid", status=400, extra=None):
        super().__init__(message)
        self.message, self.code, self.status, self.extra = message, code, status, extra or {}


OPERATOR, MANAGER, ACCOUNTING, ADMIN = "Operator", "Manager", "Accounting", "Admin"
# Accounting prepares invoices (prices jobs, builds, submits); Accounting Manager approves, sends back
# and voids them. A person can hold both, and then may approve an invoice they built (Ed, 2026-11-27).
ACCOUNTING_MANAGER = "AccountingManager"
ALL_ROLES = (OPERATOR, MANAGER, ACCOUNTING, ACCOUNTING_MANAGER, ADMIN)
ACCOUNTS = (ACCOUNTING, ACCOUNTING_MANAGER, ADMIN)   # everyone in accounting, for seeing and checking
_ROLE_CLAIMS = ("roles", "http://schemas.microsoft.com/ws/2008/06/identity/claims/role")


class User:
    def __init__(self, name, roles, offices):
        self.name = name
        self.roles = set(roles)
        self.offices = set(offices)

    @property
    def admin(self):
        return ADMIN in self.roles

    def has(self, *roles):
        return bool(self.roles & set(roles))

    def require(self, *roles):
        if not self.has(*roles):
            raise BLError(f"This needs the {' or '.join(roles)} role.", code="forbidden", status=403)

    def sees(self, office):
        return self.admin or office in self.offices

    def require_office(self, office):
        if not self.sees(office):
            raise BLError("That belongs to an office you are not assigned to.", code="forbidden", status=403)

    def visible_offices(self):
        if self.admin:
            return [o["code"] for o in db.rows("SELECT code FROM offices ORDER BY code")]
        return sorted(self.offices)


def _offices_for(email, name):
    """Record the visit and return the offices an Admin assigned to this person."""
    key = email.lower()
    found = db.row("SELECT offices FROM users WHERE email=?", (key,))
    if found:
        db.run("UPDATE users SET name=?, last_seen=? WHERE email=?", (name, int(time.time()), key))
        return [o for o in found["offices"].split(",") if o]
    db.run("INSERT INTO users (email, name, offices, last_seen) VALUES (?,?,?,?)",
           (key, name, "", int(time.time())))
    return []


def current_user(environ):
    if config.AUTH_MODE != "entra":
        name = environ.get("HTTP_X_TEST_NAME", "").strip() or "Tester"
        # Several roles can be sent, separated by "+", e.g. "Accounting+AccountingManager".
        roles = [r for r in environ.get("HTTP_X_TEST_ROLE", ADMIN).split("+") if r in ALL_ROLES] or [ADMIN]
        offices = [o for o in environ.get("HTTP_X_TEST_OFFICES", "").split(",") if o]
        return User(name, roles, offices)
    name = environ.get("HTTP_X_MS_CLIENT_PRINCIPAL_NAME", "").strip()
    encoded = environ.get("HTTP_X_MS_CLIENT_PRINCIPAL", "")
    if not name or not encoded:
        raise BLError("Sign in with your work account.", code="signin", status=401)
    try:
        claims = json.loads(base64.b64decode(encoded)).get("claims", [])
    except (ValueError, AttributeError):
        raise BLError("Sign-in details could not be read.", code="signin", status=401)
    roles = {c.get("val") for c in claims if c.get("typ") in _ROLE_CLAIMS} & set(ALL_ROLES)
    display = next((c.get("val") for c in claims if c.get("typ") == "name" and c.get("val")), name)
    return User(display, roles, _offices_for(name, display))
