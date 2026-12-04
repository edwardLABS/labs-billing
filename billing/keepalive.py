"""urlopen() that keeps HTTPS connections open between calls to the same server.

urllib.request opens a new connection (and a new TLS handshake, ~0.1-0.2 s) for every call. Pages that make
several calls to QuickBooks, the job log or the connector pay that every time. This keeps a few connections
per server open for a short while and reuses them. It behaves like urllib.request.urlopen for the callers here:
the response has .status, .headers and .read(); HTTP errors raise urllib.error.HTTPError; network trouble
raises urllib.error.URLError. Redirects are not followed (none of these services redirect an API call).
"""
import http.client
import io
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

IDLE_SECONDS = 15      # reuse a connection only if it was used this recently (servers close idle ones)
MAX_IDLE = 4           # open connections kept per server

_idle = {}             # (scheme, host, port) -> [(last used, connection)]
_lock = threading.Lock()


class _Response:
    def __init__(self, status, reason, headers, body, url):
        self.status, self.reason, self.headers, self._body, self.url = status, reason, headers, body, url

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _uses_proxy(url, host):
    proxies = urllib.request.getproxies()
    return bool(proxies.get(urllib.parse.urlsplit(url).scheme)) and not urllib.request.proxy_bypass(host)


def _take(key, timeout):
    now = time.time()
    with _lock:
        found = _idle.get(key) or []
        while found:
            used, conn = found.pop()
            if now - used < IDLE_SECONDS:
                return conn, True
            conn.close()
    scheme, host, port = key
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    return cls(host, port, timeout=timeout), False


def _give(key, conn):
    with _lock:
        found = _idle.setdefault(key, [])
        if len(found) < MAX_IDLE:
            found.append((time.time(), conn))
            return
    conn.close()


def urlopen(req, timeout=30):
    url = req.full_url
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or _uses_proxy(url, parts.hostname or ""):
        return urllib.request.urlopen(req, timeout=timeout)       # not worth special handling: do it the old way
    key = (parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    method = req.get_method()
    headers = dict(req.header_items())
    for attempt in (1, 2):
        conn, reused = _take(key, timeout)
        sent = False
        try:
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            conn.request(method, target, body=req.data, headers=headers)
            sent = True
            resp = conn.getresponse()
            body = resp.read()
        except (OSError, http.client.HTTPException) as err:
            conn.close()
            # A kept-open connection the server had already closed: try once more on a new one. Only when
            # nothing could have reached the server, or the call only reads (so repeating it is harmless).
            if reused and attempt == 1 and (not sent or method in ("GET", "HEAD")) and not isinstance(err, TimeoutError):
                continue
            raise urllib.error.URLError(err)
        if resp.will_close:
            conn.close()
        else:
            _give(key, conn)
        if resp.status >= 400:
            raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers, io.BytesIO(body))
        return _Response(resp.status, resp.reason, resp.headers, body, url)
