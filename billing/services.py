"""Calling the job log and the customer connector as billing's own Entra app identity
(client credentials). Each of them gives that identity a "Billing" app role."""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config, keepalive, timing
from .auth import BLError

_tokens = {}
_lock = threading.Lock()


class Unavailable(BLError):
    def __init__(self, what, detail=""):
        super().__init__(f"The {what} could not be reached. Try again in a minute."
                         + (f" ({detail})" if detail else ""), code="unavailable", status=503)


def _token(scope, what):
    with _lock:
        found = _tokens.get(scope)
        if found and found["expires"] > time.time() + 60:
            return found["value"]
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials", "client_id": config.CLIENT_ID,
            "client_secret": config.CLIENT_SECRET, "scope": scope}).encode()
        url = f"https://login.microsoftonline.com/{config.TENANT_ID}/oauth2/v2.0/token"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=20) as r:
                data = json.loads(r.read())
        except (urllib.error.URLError, ValueError) as err:
            raise Unavailable(what, f"sign-in failed: {err}")
        _tokens[scope] = {"value": data["access_token"], "expires": time.time() + int(data.get("expires_in", 3600))}
        return data["access_token"]


def call(what, base, scope, method, path, body=None):
    """Returns (status, parsed JSON) for 2xx and 400/404/409. Raises Unavailable otherwise."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method, headers={
        "Authorization": "Bearer " + _token(scope, what), "Content-Type": "application/json",
        "Accept": "application/json"})
    try:
        with timing.measure("joblog" if what == "job log" else "connector"), keepalive.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as err:
        try:
            payload = json.loads(err.read() or b"null")
        except ValueError:
            payload = None
        if err.code in (400, 404, 409):
            return err.code, payload
        raise Unavailable(what, f"HTTP {err.code}")
    except (urllib.error.URLError, TimeoutError, ValueError) as err:
        raise Unavailable(what, str(err))
