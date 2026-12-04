"""Keep the lists this app gets from other services (and QuickBooks) fresh in the background while
people are using it, so a page doesn't have to wait while a list is fetched again.

Each list is still cached exactly as before; this only refreshes it shortly before it would expire.
Nothing is fetched while nobody has used the app for ACTIVE_SECONDS, so an idle app costs nothing.
"""
import sys
import threading
import time

ACTIVE_SECONDS = 600   # keep lists warm for 10 minutes after the last request from a person
TICK = 10              # seconds between checks
MARGIN = 15            # refresh a list when it would expire within this many seconds

_last_use = [0.0]
_tasks = []            # (name, max_age_seconds, age_function, refresh_function)
_failed = {}           # name -> when its last refresh failed (wait FAIL_WAIT before trying again)
FAIL_WAIT = 60
_started = [False]
_start_lock = threading.Lock()


def touch():
    """A person just used the app."""
    _last_use[0] = time.time()


def add(name, max_age, age, refresh):
    """age() -> seconds since the list was fetched, or None when it isn't cached (then it is left alone)."""
    _tasks.append((name, max_age, age, refresh))


def due(max_age, age):
    if age is None or max_age < 2 * MARGIN:
        return False       # not cached yet, or cached so briefly that refreshing ahead would be constant traffic
    return age > max_age - MARGIN - TICK


def run_once():
    if time.time() - _last_use[0] > ACTIVE_SECONDS:
        return
    for name, max_age, age, refresh in list(_tasks):
        if time.time() - _failed.get(name, 0) < FAIL_WAIT:
            continue
        try:
            if due(max_age() if callable(max_age) else max_age, age()):
                refresh()
        except Exception as err:   # retried in a minute; meanwhile a page fetches the list itself, as before
            _failed[name] = time.time()
            sys.stderr.write(f"Background refresh of {name} failed: {err!r}\n")


def _loop():
    while True:
        time.sleep(TICK)
        run_once()


def start():
    with _start_lock:
        if not _started[0]:
            _started[0] = True
            threading.Thread(target=_loop, name="keep-lists-warm", daemon=True).start()
