"""Storage: price templates, job prices, invoices and their history, QuickBooks links, users and settings.

Uses PostgreSQL when DATABASE_URL is set (hosted), otherwise a local SQLite file (desktop testing).
Queries are written once with ? placeholders and work on both.
"""
import contextlib
import json
import sqlite3
import threading
import time

from . import config, timing

POSTGRES = bool(config.DATABASE_URL)

SCHEMA = """
CREATE TABLE IF NOT EXISTS offices (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
-- People who have signed in. Admins set which offices each person works for.
CREATE TABLE IF NOT EXISTS users (
    email TEXT PRIMARY KEY,
    name TEXT,
    offices TEXT NOT NULL DEFAULT '',
    last_seen BIGINT
);
-- Price template lines. register_id = the customer (connector Register ID), empty = the office
-- default list for that office. A line is used for jobs dated from eff_from to eff_to (inclusive).
CREATE TABLE IF NOT EXISTS price_lines (
    id {serial},
    register_id BIGINT,
    customer_name TEXT,
    office TEXT,
    company TEXT NOT NULL,
    scope_id BIGINT NOT NULL,
    scope_name TEXT NOT NULL,
    qb_item_id TEXT NOT NULL,
    qb_item_name TEXT NOT NULL,
    unit TEXT NOT NULL,
    rate_cents BIGINT NOT NULL,
    eff_from TEXT NOT NULL,
    eff_to TEXT,
    created_by TEXT,
    created_at BIGINT NOT NULL,
    ended_by TEXT,
    ended_at BIGINT
);
CREATE INDEX IF NOT EXISTS price_lines_lookup ON price_lines(company, scope_id, register_id);
-- The price of a whole job (before splits). Set from a template or typed by hand.
CREATE TABLE IF NOT EXISTS job_prices (
    job_number TEXT PRIMARY KEY,
    qty REAL NOT NULL,
    rate_cents BIGINT NOT NULL,
    qb_item_id TEXT NOT NULL,
    qb_item_name TEXT NOT NULL,
    source TEXT NOT NULL,
    price_line_id BIGINT,
    reason TEXT,
    set_by TEXT,
    set_at BIGINT NOT NULL
);
-- A job's billing lines: one or more QuickBooks products/services, each with its own qty and rate.
-- job_prices holds who priced it, how (template or by hand) and why.
CREATE TABLE IF NOT EXISTS job_price_lines (
    id {serial},
    job_number TEXT NOT NULL,
    position INTEGER NOT NULL,
    qb_item_id TEXT NOT NULL,
    qb_item_name TEXT NOT NULL,
    description TEXT,
    qty REAL NOT NULL,
    rate_cents BIGINT NOT NULL,
    unit TEXT,
    price_line_id BIGINT
);
CREATE INDEX IF NOT EXISTS job_price_lines_job ON job_price_lines(job_number);
-- Each customer on a job has its own price (Ed, 2026-12-02: Chevron 300 and Glencore 200 on a 50/50 job pay 150 and 100).
-- row_id is the customer's row on the job in the job log. A job priced before this (job_prices) still counts for any
-- customer of that job who has no price of their own yet.
CREATE TABLE IF NOT EXISTS row_prices (
    row_id BIGINT PRIMARY KEY,
    job_number TEXT NOT NULL,
    source TEXT NOT NULL,
    reason TEXT,
    set_by TEXT,
    set_at BIGINT NOT NULL,
    currency TEXT
);
CREATE INDEX IF NOT EXISTS row_prices_job ON row_prices(job_number);
-- amount_cents: the customer's amount typed on a draft invoice, instead of rate x qty x share.
CREATE TABLE IF NOT EXISTS row_price_lines (
    id {serial},
    row_id BIGINT NOT NULL,
    job_number TEXT NOT NULL,
    position INTEGER NOT NULL,
    qb_item_id TEXT NOT NULL,
    qb_item_name TEXT NOT NULL,
    description TEXT,
    qty REAL NOT NULL,
    rate_cents BIGINT NOT NULL,
    unit TEXT,
    price_line_id BIGINT,
    amount_cents BIGINT,
    share_pct REAL
);
CREATE INDEX IF NOT EXISTS row_price_lines_row ON row_price_lines(row_id);
-- One invoice = one customer, one QuickBooks company, one office.
-- status: draft, submitted, approved, sending, send_failed, confirmed, mismatch, voided
CREATE TABLE IF NOT EXISTS invoices (
    id {serial},
    ref TEXT UNIQUE,
    company TEXT NOT NULL,
    office TEXT NOT NULL,
    register_id BIGINT NOT NULL,
    customer_name TEXT NOT NULL,
    qb_customer_id TEXT,
    status TEXT NOT NULL,
    total_cents BIGINT NOT NULL DEFAULT 0,
    customer_ref TEXT,
    memo TEXT,
    built_by TEXT,
    built_at BIGINT NOT NULL,
    submitted_by TEXT,
    submitted_at BIGINT,
    approved_by TEXT,
    approved_at BIGINT,
    sent_at BIGINT,
    qb_invoice_id TEXT,
    qb_doc_number TEXT,
    qb_total_cents BIGINT,
    check_detail TEXT,
    joblog_done INTEGER NOT NULL DEFAULT 0,
    joblog_error TEXT,
    void_reason TEXT,
    note TEXT,
    updated_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS invoices_status ON invoices(status);
-- Analysis worksheet (Ed, 2026-12-05). Master list: tests, their methods, each method's revisions (Admin edits).
CREATE TABLE IF NOT EXISTS analysis_tests (
    id {serial},
    name TEXT NOT NULL,
    unit TEXT,
    fuel_types TEXT,
    billed_as TEXT,
    charge INTEGER NOT NULL DEFAULT 1,
    note TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    position INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS analysis_methods (
    id {serial},
    test_id BIGINT NOT NULL,
    standard TEXT,
    method TEXT NOT NULL,
    procedure TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    position INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS analysis_revisions (
    id {serial},
    method_id BIGINT NOT NULL,
    revision TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 0
);
-- Analysis prices per test: a customer's for an office, or the office default (register_id empty), with dates.
CREATE TABLE IF NOT EXISTS analysis_prices (
    id {serial},
    test_id BIGINT NOT NULL,
    register_id BIGINT,
    customer_name TEXT,
    office TEXT NOT NULL,
    currency TEXT NOT NULL,
    rate_cents BIGINT NOT NULL,
    eff_from TEXT NOT NULL,
    eff_to TEXT,
    created_by TEXT,
    created_at BIGINT NOT NULL,
    ended_by TEXT,
    ended_at BIGINT
);
CREATE INDEX IF NOT EXISTS analysis_prices_lookup ON analysis_prices(office, currency, register_id);
-- Packages: saved sets of tests and quantities (no prices). register_id empty = for every customer.
CREATE TABLE IF NOT EXISTS analysis_packages (
    id {serial},
    name TEXT NOT NULL,
    register_id BIGINT,
    customer_name TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT,
    updated_at BIGINT
);
CREATE TABLE IF NOT EXISTS analysis_package_items (
    id {serial},
    package_id BIGINT NOT NULL,
    position INTEGER NOT NULL,
    test_id BIGINT NOT NULL,
    method_id BIGINT,
    qty REAL NOT NULL
);
-- A job's worksheet: one row per test done (or a custom test for this job only). rate_cents = price typed on the
-- worksheet (a custom test's price, or a changed price). Empty = the customer's price list.
CREATE TABLE IF NOT EXISTS job_analysis_rows (
    id {serial},
    job_number TEXT NOT NULL,
    position INTEGER NOT NULL,
    test_id BIGINT,
    custom_name TEXT,
    method_id BIGINT,
    method_text TEXT,
    revision TEXT,
    qty REAL NOT NULL,
    rate_cents BIGINT,
    updated_by TEXT,
    updated_at BIGINT
);
CREATE INDEX IF NOT EXISTS job_analysis_rows_job ON job_analysis_rows(job_number);
CREATE TABLE IF NOT EXISTS invoice_lines (
    id {serial},
    invoice_id BIGINT NOT NULL REFERENCES invoices(id),
    position INTEGER NOT NULL,
    job_number TEXT NOT NULL,
    row_id BIGINT NOT NULL,
    kind TEXT NOT NULL,
    cost_id BIGINT,
    description TEXT NOT NULL,
    qb_item_id TEXT,
    qb_item_name TEXT,
    full_cents BIGINT NOT NULL,
    share_pct REAL NOT NULL,
    amount_cents BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS invoice_lines_invoice ON invoice_lines(invoice_id);
CREATE INDEX IF NOT EXISTS invoice_lines_row ON invoice_lines(row_id);
CREATE TABLE IF NOT EXISTS invoice_events (
    id {serial},
    invoice_id BIGINT NOT NULL,
    at BIGINT NOT NULL,
    actor TEXT,
    action TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS invoice_events_invoice ON invoice_events(invoice_id);
-- Billing's own QuickBooks sign-in, one per company. The refresh token is stored encrypted.
CREATE TABLE IF NOT EXISTS qbo_links (
    company TEXT PRIMARY KEY,
    realm_id TEXT NOT NULL,
    refresh_token TEXT NOT NULL,
    connected_by TEXT,
    connected_at BIGINT NOT NULL
);
-- Which QuickBooks Location each office uses, per company, and the tax code put on every line.
CREATE TABLE IF NOT EXISTS locations (
    company TEXT NOT NULL,
    office TEXT NOT NULL,
    qb_location_id TEXT NOT NULL,
    qb_location_name TEXT NOT NULL,
    PRIMARY KEY (company, office)
);
-- Differences found between billing and QuickBooks, for Accounting to resolve.
CREATE TABLE IF NOT EXISTS qb_changes (
    id {serial},
    invoice_id BIGINT,
    company TEXT NOT NULL,
    qb_invoice_id TEXT,
    qb_doc_number TEXT,
    kind TEXT NOT NULL,
    detail TEXT,
    found_at BIGINT NOT NULL,
    resolved_by TEXT,
    resolved_at BIGINT,
    resolution TEXT
);
-- Next invoice number per run (office, and company/year when those settings are on). Never reused.
CREATE TABLE IF NOT EXISTS invoice_sequences (
    run TEXT PRIMARY KEY,
    next_n INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
-- Desktop testing only: stand-ins for the job log and QuickBooks.
CREATE TABLE IF NOT EXISTS fake_jobs (
    job_number TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fake_qbo (
    company TEXT NOT NULL,
    id TEXT NOT NULL,
    request_id TEXT,
    data TEXT NOT NULL,
    PRIMARY KEY (company, id)
)
"""

_lock = threading.RLock()      # desktop (SQLite): one shared connection, one statement at a time
_conn = None
_in_tx = threading.local()     # .on / .conn: this thread is inside transaction() and uses .conn
_tx_lock = threading.RLock()   # hosted: one transaction at a time, as before; plain statements don't wait for it
POOL_SIZE = 4                  # hosted: up to this many statements run at once (several users no longer queue)
_idle = []                     # hosted: open connections not in use right now
_idle_lock = threading.Lock()
_slots = threading.BoundedSemaphore(POOL_SIZE)


def _connect():
    if POSTGRES:
        import psycopg
        from psycopg.rows import dict_row
        return psycopg.connect(config.DATABASE_URL, autocommit=True, row_factory=dict_row)
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=15, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _take():
    """A pooled connection (hosted). Waits while all POOL_SIZE connections are busy."""
    _slots.acquire()
    with _idle_lock:
        conn = _idle.pop() if _idle else None
    if conn is not None and not conn.closed:
        return conn
    try:
        return _connect()
    except BaseException:
        _slots.release()
        raise


def _give(conn, broken=False):
    """Put a connection back for the next statement, or close it if it dropped or was left mid-transaction."""
    try:
        if broken or conn.closed or conn.info.transaction_status.name != "IDLE":
            drop = [conn]
            if broken:   # the database restarted or the network dropped: the idle ones are likely dead too
                with _idle_lock:
                    drop += _idle[:]
                    _idle.clear()
            for c in drop:
                try:
                    c.close()
                except Exception:
                    pass
        else:
            with _idle_lock:
                _idle.append(conn)
    finally:
        _slots.release()


def _execute(conn, sql, args, want):
    with timing.measure("db"):
        cur = conn.execute(sql, args)
        if want == "all":
            return [dict(r) for r in cur.fetchall()]
        if want == "id":
            return cur.fetchone()["id"] if POSTGRES else cur.lastrowid
    return None


def _fetch(sql, args=(), want="none"):
    """Run one statement, reconnecting once if the connection dropped.

    Hosted: on a pooled connection, so requests from several users run at the same time; inside
    transaction() on that transaction's own connection. Desktop: on one shared SQLite connection."""
    global _conn
    if not POSTGRES:
        with _lock:
            if _conn is None:
                _conn = _connect()
            return _execute(_conn, sql, args, want)
    sql = sql.replace("?", "%s")
    held = getattr(_in_tx, "conn", None)
    if held is not None:
        return _execute(held, sql, args, want)
    for attempt in (1, 2):
        conn = _take()
        try:
            result = _execute(conn, sql, args, want)
        except BaseException as err:
            dropped = conn.closed or type(err).__name__ in ("OperationalError", "InterfaceError")
            _give(conn, broken=dropped or not isinstance(err, Exception))
            if dropped and attempt == 1:
                continue
            raise
        _give(conn)
        return result


@contextlib.contextmanager
def transaction():
    """Everything inside happens completely or not at all. Other transactions wait meanwhile
    (hosted, plain reads and single statements from other users carry on)."""
    global _conn
    if getattr(_in_tx, "on", False):   # already inside one
        yield
        return
    if not POSTGRES:
        with _lock:
            if _conn is None:
                _conn = _connect()
            _in_tx.on = True
            try:
                _conn.execute("BEGIN IMMEDIATE")
                try:
                    yield
                except BaseException:
                    _conn.execute("ROLLBACK")
                    raise
                _conn.execute("COMMIT")
            finally:
                _in_tx.on = False
        return
    with _tx_lock:
        conn = _take()
        _in_tx.on, _in_tx.conn = True, conn
        try:
            with conn.transaction():
                yield
        finally:
            _in_tx.on, _in_tx.conn = False, None
            _give(conn)


def init():
    serial = "BIGSERIAL PRIMARY KEY" if POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
    for statement in SCHEMA.format(serial=serial).split(";"):
        if statement.strip():
            _fetch(statement)
    if not rows("SELECT code FROM offices"):
        for code, name in config.DEFAULT_OFFICES:
            run("INSERT INTO offices (code, name) VALUES (?,?)", (code, name))
    _seed_users()
    # Databases made before billing gave invoices their own numbers.
    cols = ([r["column_name"] for r in rows("SELECT column_name FROM information_schema.columns WHERE table_name='invoices'")]
            if POSTGRES else [r["name"] for r in rows("PRAGMA table_info(invoices)")])
    if "inv_number" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN inv_number TEXT")
    if "invoice_date" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN invoice_date TEXT")
    # Supplemental invoices: extra charges on a job that was already invoiced.
    if "parent_id" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN parent_id BIGINT")
    # Sales tax QuickBooks added (taxable offices), as read back.
    if "qb_tax_cents" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN qb_tax_cents BIGINT")
    # The customer's currency (a few labs-sg customers are billed in SGD).
    if "currency" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN currency TEXT")
    # labs-sg: the country Location Accounting picked on the draft.
    if "location_id" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN location_id TEXT")
        _fetch("ALTER TABLE invoices ADD COLUMN location_name TEXT")
    # The job log's Installation (one per invoice), printed on the invoice.
    if "installation" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN installation TEXT")
    # One discount per invoice, % or $ (Ed, 2026-12-02). discount_value: the % or the cents.
    if "discount_kind" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN discount_kind TEXT")
        _fetch("ALTER TABLE invoices ADD COLUMN discount_value REAL")
    # Changing an invoice already in QuickBooks (Ed, 2026-12-02): a correction waiting to be approved.
    lcols = ([r["column_name"] for r in rows("SELECT column_name FROM information_schema.columns WHERE table_name='invoice_lines'")]
             if POSTGRES else [r["name"] for r in rows("PRAGMA table_info(invoice_lines)")])
    if "service_date" not in lcols:
        _fetch("ALTER TABLE invoice_lines ADD COLUMN service_date TEXT")
    # Analysis worksheet (Ed, 2026-12-05): the tests behind an analysis line, as built (JSON), for "View tests".
    if "detail" not in lcols:
        _fetch("ALTER TABLE invoice_lines ADD COLUMN detail TEXT")
    # Hold for PO (Ed, 2026-12-03): a sent invoice waiting for the customer's revised P.O.
    if "po_hold_at" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN po_hold_at BIGINT")
        _fetch("ALTER TABLE invoices ADD COLUMN po_hold_by TEXT")
        _fetch("ALTER TABLE invoices ADD COLUMN po_hold_note TEXT")
    # Split invoice (Ed, 2026-12-05): this invoice is another billing party's share of invoice parent_id.
    # Batch P.O. (Ed, 2026-12-05): the P.O. Accounting types on a draft; on a batch it replaces the jobs' P.O.s.
    if "invoice_po" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN invoice_po TEXT")
    if "split_pct" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN split_pct REAL")
    # Analysis on the invoice: 0 = one Analysis line per job (default), 1 = one line per test (Ed, 2026-12-05).
    if "analysis_detail" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN analysis_detail INTEGER NOT NULL DEFAULT 0")
    if "corr_state" not in cols:
        _fetch("ALTER TABLE invoices ADD COLUMN corr_state TEXT")
        _fetch("ALTER TABLE invoices ADD COLUMN corr_data TEXT")
    pcols = ([r["column_name"] for r in rows("SELECT column_name FROM information_schema.columns WHERE table_name='job_prices'")]
             if POSTGRES else [r["name"] for r in rows("PRAGMA table_info(job_prices)")])
    if "currency" not in pcols:
        _fetch("ALTER TABLE job_prices ADD COLUMN currency TEXT")
    # A share % per billing line, typed in billing (Ed, 2026-12-02). Empty = the customer's share in the job log.
    rcols = ([r["column_name"] for r in rows("SELECT column_name FROM information_schema.columns WHERE table_name='row_price_lines'")]
             if POSTGRES else [r["name"] for r in rows("PRAGMA table_info(row_price_lines)")])
    if "share_pct" not in rcols:
        _fetch("ALTER TABLE row_price_lines ADD COLUMN share_pct REAL")


def _seed_users():
    """Add the people in users.txt who aren't in billing yet, with their offices."""
    path = config.ROOT / "users.txt"
    if not path.exists():
        return
    codes = [r["code"] for r in rows("SELECT code FROM offices ORDER BY code")]
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if line.strip().startswith("#") or len(parts) < 2 or "@" not in parts[0]:
            continue
        email = parts[0].lower()
        wanted = codes if parts[1].lower() == "all" else [o.strip().upper() for o in parts[1].split("/") if o.strip()]
        if not row("SELECT email FROM users WHERE email=?", (email,)):
            run("INSERT INTO users (email, offices) VALUES (?,?)", (email, ",".join(o for o in wanted if o in codes)))


def rows(sql, args=()):
    return _fetch(sql, args, "all")


def row(sql, args=()):
    found = rows(sql, args)
    return found[0] if found else None


def run(sql, args=()):
    _fetch(sql, args)


def insert_many(table, columns, values, chunk=100):
    """Insert many rows with a few multi-row INSERTs (one round trip per chunk instead of per row)."""
    values = list(values)
    one = "(" + ",".join("?" * len(columns)) + ")"
    for i in range(0, len(values), chunk):
        part = values[i:i + chunk]
        _fetch(f"INSERT INTO {table} ({', '.join(columns)}) VALUES " + ",".join([one] * len(part)),
               [v for row in part for v in row])


def insert(sql, args=()):
    """Run an INSERT on a table with an id column and return the new id."""
    return _fetch(sql + (" RETURNING id" if POSTGRES else ""), args, "id")


def setting(key, default=None):
    found = row("SELECT value FROM settings WHERE key=?", (key,))
    return found["value"] if found else default


def set_setting(key, value):
    run("DELETE FROM settings WHERE key=?", (key,))
    run("INSERT INTO settings (key, value) VALUES (?,?)", (key, value))


def log(invoice_id, action, actor=None, detail=None):
    run("INSERT INTO invoice_events (invoice_id, at, actor, action, detail) VALUES (?,?,?,?,?)",
        (invoice_id, int(time.time()), actor, action, json.dumps(detail) if detail is not None else None))
