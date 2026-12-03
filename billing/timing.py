"""Where a request's time goes: calls to the job log, the connector, QuickBooks and the database.
Sent back as a Server-Timing header and logged for slow requests, so slowness can be traced on the live site."""
import contextlib
import threading
import time

_t = threading.local()


def start():
    _t.d = {}
    _t.at = time.perf_counter()


def add(kind, seconds):
    d = getattr(_t, "d", None)
    if d is not None:
        c = d.setdefault(kind, [0, 0.0])
        c[0] += 1
        c[1] += seconds


@contextlib.contextmanager
def measure(kind):
    t0 = time.perf_counter()
    try:
        yield
    finally:
        add(kind, time.perf_counter() - t0)


def summary():
    """(total seconds, Server-Timing header value, one log line)."""
    d = getattr(_t, "d", None) or {}
    total = time.perf_counter() - getattr(_t, "at", time.perf_counter())
    parts = [f'{k};dur={v[1] * 1000:.0f};desc="{v[0]} calls"' for k, v in sorted(d.items())]
    parts.append(f"total;dur={total * 1000:.0f}")
    line = ", ".join(f"{k} {v[0]}x {v[1]:.2f}s" for k, v in sorted(d.items()))
    return total, ", ".join(parts), line
