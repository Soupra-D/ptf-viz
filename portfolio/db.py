"""SQLite persistence for the portfolio dashboard.

The app is intentionally dependency-free: only the Python standard library is
used, so it can be started with ``python3 app.py`` on any recent Python.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "portfolio.db"

_path_override: ContextVar[Path | None] = ContextVar("folio_db_path", default=None)

_write_lock = threading.RLock()
_active_transaction: ContextVar[sqlite3.Connection | None] = ContextVar('active_transaction', default=None)


def current_path() -> Path:
    """Path of the portfolio database bound to the current request/user."""
    return _path_override.get() or DB_PATH


@contextmanager
def using_path(path: Path | str) -> Iterator[Path]:
    """Temporarily bind this thread/context to another portfolio database."""
    resolved = Path(path)
    token = _path_override.set(resolved)
    try:
        yield resolved
    finally:
        _path_override.reset(token)

SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    row_hash TEXT,
    datetime TEXT,
    date TEXT NOT NULL,
    account_type TEXT,
    category TEXT,
    type TEXT,
    asset_class TEXT,
    name TEXT,
    symbol TEXT,
    shares REAL DEFAULT 0,
    price REAL DEFAULT 0,
    amount REAL DEFAULT 0,
    fee REAL DEFAULT 0,
    tax REAL DEFAULT 0,
    currency TEXT DEFAULT 'EUR',
    original_amount REAL DEFAULT 0,
    original_currency TEXT,
    fx_rate REAL,
    description TEXT,
    transaction_id TEXT,
    counterparty_name TEXT,
    counterparty_iban TEXT,
    payment_reference TEXT,
    mcc_code REAL,
    cash_flow REAL DEFAULT 0,
    external_flow REAL DEFAULT 0,
    import_batch INTEGER,
    imported_at TEXT,
    connection_id INTEGER,
    source TEXT DEFAULT 'csv'
);
CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date);
CREATE INDEX IF NOT EXISTS idx_tx_symbol ON transactions(symbol);
CREATE INDEX IF NOT EXISTS idx_tx_type ON transactions(type);
CREATE INDEX IF NOT EXISTS idx_tx_account ON transactions(account_type);
CREATE INDEX IF NOT EXISTS idx_tx_hash ON transactions(row_hash);

CREATE TABLE IF NOT EXISTS instruments (
    symbol TEXT PRIMARY KEY,
    name TEXT,
    asset_class TEXT,
    currency TEXT,
    yahoo_symbol TEXT,
    resolved_name TEXT,
    status TEXT DEFAULT 'pending',
    confidence REAL,
    alternatives TEXT,
    error TEXT,
    last_fetched TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS prices (
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    close REAL,
    adj_close REAL,
    raw_close REAL,
    currency TEXT,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS splits (
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    ratio REAL NOT NULL,
    source TEXT,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS fx_rates (
    date TEXT NOT NULL,
    currency TEXT NOT NULL,
    rate REAL NOT NULL,
    PRIMARY KEY (date, currency)
);

CREATE TABLE IF NOT EXISTS import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT,
    imported_at TEXT,
    rows_total INTEGER DEFAULT 0,
    rows_imported INTEGER DEFAULT 0,
    rows_duplicate INTEGER DEFAULT 0,
    rows_error INTEGER DEFAULT 0,
    report_json TEXT
);

CREATE TABLE IF NOT EXISTS holding_overrides (
    bucket TEXT NOT NULL,
    symbol TEXT NOT NULL,
    shares REAL NOT NULL,
    average_cost REAL NOT NULL,
    price REAL NOT NULL,
    price_currency TEXT NOT NULL DEFAULT 'EUR',
    updated_at TEXT,
    PRIMARY KEY (bucket, symbol)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS fundamental_cache (
    provider TEXT NOT NULL,
    ticker TEXT NOT NULL,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, ticker)
);

CREATE TABLE IF NOT EXISTS bank_connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    process_id TEXT,
    flow TEXT,
    auth_json TEXT NOT NULL DEFAULT '{}',
    last_error TEXT,
    last_sync_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bank_accounts (
    connection_id INTEGER NOT NULL,
    external_id TEXT NOT NULL,
    name TEXT,
    kind TEXT,
    bucket TEXT NOT NULL DEFAULT 'CASH',
    currency TEXT NOT NULL DEFAULT 'EUR',
    balance REAL NOT NULL DEFAULT 0,
    balance_eur REAL NOT NULL DEFAULT 0,
    parent_external_id TEXT,
    updated_at TEXT,
    PRIMARY KEY (connection_id, external_id),
    FOREIGN KEY (connection_id) REFERENCES bank_connections(id) ON DELETE CASCADE
);
"""

DEFAULT_META = {
    "schema_version": "1",
    "data_version": "1",
    "include_cash": "auto",
    "default_benchmark": "CW8.PA",
    "risk_free": "0",
    "last_refresh": "",
    "last_import": "",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def private_database(path: Path) -> Path:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            Path(str(path) + suffix).chmod(0o600)
        except FileNotFoundError:
            pass
    return path


def vault_path(path: Path) -> Path:
    default = BASE_DIR / "bank-secrets" if DB_PATH.parent == BASE_DIR / "data" else DB_PATH.parent / "bank-secrets"
    root = Path(os.environ.get("FOLIO_BANK_SECRET_DIR") or default)
    return root / ("primary.sqlite3" if path == DB_PATH else path.name + ".sqlite3")


def attach_vault(conn: sqlite3.Connection) -> None:
    if any(row[1] == "vault" for row in conn.execute("PRAGMA database_list")):
        return
    path = private_database(vault_path(current_path()))
    conn.execute("ATTACH DATABASE ? AS vault", (str(path),))
    conn.execute("PRAGMA vault.secure_delete=ON")
    conn.execute("CREATE TABLE IF NOT EXISTS vault.sessions(ref TEXT PRIMARY KEY, state TEXT NOT NULL)")


def connect() -> sqlite3.Connection:
    path = private_database(current_path())
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA secure_delete=ON")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    active = _active_transaction.get()
    if active is not None:
        yield active
        return
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def write_transaction() -> Iterator[None]:
    """Let ledger helpers share one commit or rollback in this request."""
    with _write_lock, db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        token = _active_transaction.set(conn)
        try:
            yield
        finally:
            _active_transaction.reset(token)


def init() -> None:
    with _write_lock, db() as conn:
        conn.executescript(SCHEMA)
        for row in conn.execute("SELECT id, auth_json FROM bank_connections WHERE auth_json LIKE '%sessionState%'").fetchall():
            auth = json.loads(row["auth_json"])
            if "sessionState" in auth:
                encoded = _store_auth(conn, auth, {})
                conn.execute("UPDATE bank_connections SET auth_json=? WHERE id=?", (encoded, row["id"]))
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(transactions)").fetchall()
        }
        if "connection_id" not in columns:
            conn.execute("ALTER TABLE transactions ADD COLUMN connection_id INTEGER")
        if "source" not in columns:
            conn.execute("ALTER TABLE transactions ADD COLUMN source TEXT DEFAULT 'csv'")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tx_connection ON transactions(connection_id)"
        )
        for key, value in DEFAULT_META.items():
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (key, value))


# ---------------------------------------------------------------------------
# Meta / version
# ---------------------------------------------------------------------------


def get_meta(key: str, default: Any = None) -> Any:
    with db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(key: str, value: Any) -> None:
    with _write_lock, db() as conn:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def get_data_version() -> int:
    try:
        return int(get_meta("data_version", "1"))
    except (TypeError, ValueError):
        return 1


def bump_version() -> int:
    with _write_lock, db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = 'data_version'").fetchone()
        try:
            current = int(row["value"]) if row else 1
        except (TypeError, ValueError):
            current = 1
        new = current + 1
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('data_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(new),),
        )
    return new


# ---------------------------------------------------------------------------
# Fundamental data cache
# ---------------------------------------------------------------------------


def get_fundamental_cache(provider: str, ticker: str) -> dict | None:
    """Return the stored analysis payload and its timestamp, if present."""
    with db() as conn:
        row = conn.execute(
            "SELECT payload, updated_at FROM fundamental_cache WHERE provider = ? AND ticker = ?",
            (provider, ticker),
        ).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    return {"payload": payload, "updated_at": row["updated_at"]}


def put_fundamental_cache(
    provider: str, ticker: str, payload: dict, updated_at: str | None = None
) -> str:
    """Insert or replace a cached analysis payload; return its timestamp."""
    timestamp = updated_at or utcnow()
    with _write_lock, db() as conn:
        conn.execute(
            "INSERT INTO fundamental_cache(provider, ticker, payload, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(provider, ticker) DO UPDATE SET "
            "payload = excluded.payload, updated_at = excluded.updated_at",
            (provider, ticker, json.dumps(payload, ensure_ascii=False), timestamp),
        )
    return timestamp


def delete_fundamental_cache(provider: str | None = None, ticker: str | None = None) -> None:
    clauses = []
    values: list[str] = []
    if provider is not None:
        clauses.append("provider = ?")
        values.append(provider)
    if ticker is not None:
        clauses.append("ticker = ?")
        values.append(ticker)
    sql = "DELETE FROM fundamental_cache"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    with _write_lock, db() as conn:
        conn.execute(sql, values)


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------


TX_FIELDS = [
    "dedup_key", "row_hash", "datetime", "date", "account_type", "category",
    "type", "asset_class", "name", "symbol", "shares", "price", "amount",
    "fee", "tax", "currency", "original_amount", "original_currency",
    "fx_rate", "description", "transaction_id", "counterparty_name",
    "counterparty_iban", "payment_reference", "mcc_code", "cash_flow",
    "external_flow", "import_batch", "imported_at", "connection_id", "source",
]

TX_EDIT_FIELDS = [
    f for f in TX_FIELDS
    if f not in {"import_batch", "imported_at", "connection_id", "source"}
]


def insert_transactions(rows: Iterable[dict], batch_id: int | None = None) -> int:
    imported = 0
    now = utcnow()
    with _write_lock, db() as conn:
        for row in rows:
            values = [row.get(field) for field in TX_FIELDS]
            if batch_id is not None:
                values[TX_FIELDS.index("import_batch")] = batch_id
            values[TX_FIELDS.index("imported_at")] = now
            placeholders = ", ".join("?" for _ in TX_FIELDS)
            cur = conn.execute(
                f"INSERT OR IGNORE INTO transactions ({', '.join(TX_FIELDS)}) "
                f"VALUES ({placeholders})",
                values,
            )
            imported += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return imported


def existing_dedup_keys() -> set[str]:
    with db() as conn:
        return {r["dedup_key"] for r in conn.execute("SELECT dedup_key FROM transactions")}


def existing_row_hashes() -> set[str]:
    with db() as conn:
        return {r["row_hash"] for r in conn.execute("SELECT row_hash FROM transactions WHERE row_hash IS NOT NULL")}


def all_transactions() -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM transactions ORDER BY date ASC, datetime ASC, id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def query_transactions(
    limit: int = 100,
    offset: int = 0,
    account: str = "",
    type_: str = "",
    search: str = "",
) -> tuple[list[dict], int]:
    where = []
    params: list[Any] = []
    if account:
        where.append("account_type = ?")
        params.append(account)
    if type_:
        where.append("type = ?")
        params.append(type_)
    if search:
        where.append("(LOWER(name) LIKE ? OR LOWER(symbol) LIKE ? OR LOWER(description) LIKE ?)")
        needle = f"%{search.lower()}%"
        params.extend([needle, needle, needle])
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with db() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS n FROM transactions{clause}", params).fetchone()["n"]
        rows = conn.execute(
            f"SELECT * FROM transactions{clause} ORDER BY date DESC, datetime DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    return [dict(r) for r in rows], int(total)


def count_transactions() -> int:
    with db() as conn:
        return int(conn.execute("SELECT COUNT(*) AS n FROM transactions").fetchone()["n"])


def get_transaction(tx_id: int) -> dict | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    return dict(row) if row else None


def get_transaction_by_dedup_key(dedup_key: str) -> dict | None:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM transactions WHERE dedup_key = ?", (dedup_key,)
        ).fetchone()
    return dict(row) if row else None


def update_transaction(tx_id: int, row: dict) -> dict | None:
    values = [row.get(field) for field in TX_EDIT_FIELDS]
    sets = ", ".join(f"{field} = ?" for field in TX_EDIT_FIELDS)
    with _write_lock, db() as conn:
        cur = conn.execute(
            f"UPDATE transactions SET {sets} WHERE id = ?", [*values, tx_id]
        )
        if not cur.rowcount:
            return None
        updated = conn.execute(
            "SELECT * FROM transactions WHERE id = ?", (tx_id,)
        ).fetchone()
    return dict(updated) if updated else None


def delete_transaction(tx_id: int) -> bool:
    with _write_lock, db() as conn:
        cur = conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
    return bool(cur.rowcount)


# ---------------------------------------------------------------------------
# Instruments
# ---------------------------------------------------------------------------


def get_instruments() -> dict[str, dict]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM instruments").fetchall()
    return {r["symbol"]: dict(r) for r in rows}


def get_instrument(symbol: str) -> dict | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM instruments WHERE symbol = ?", (symbol,)).fetchone()
    return dict(row) if row else None


def get_holding_overrides() -> dict[tuple[str, str], dict]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM holding_overrides").fetchall()
    return {(r["bucket"], r["symbol"]): dict(r) for r in rows}


def upsert_holding_override(
    bucket: str,
    symbol: str,
    shares: float,
    average_cost: float,
    price: float,
    price_currency: str,
) -> dict:
    now = utcnow()
    with _write_lock, db() as conn:
        conn.execute(
            "INSERT INTO holding_overrides(bucket, symbol, shares, average_cost, price, "
            "price_currency, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(bucket, symbol) DO UPDATE SET shares = excluded.shares, "
            "average_cost = excluded.average_cost, price = excluded.price, "
            "price_currency = excluded.price_currency, updated_at = excluded.updated_at",
            (bucket, symbol, shares, average_cost, price, price_currency, now),
        )
        row = conn.execute(
            "SELECT * FROM holding_overrides WHERE bucket = ? AND symbol = ?",
            (bucket, symbol),
        ).fetchone()
        override = dict(row)
        report = {"rows_total": 1, "imported": 1, "web_entry": override}
        batch_id = conn.execute(
            "INSERT INTO import_batches(filename, imported_at, rows_total, rows_imported, report_json) "
            "VALUES ('Web entry', ?, 1, 1, ?)", (now, json.dumps(report)),
        ).lastrowid
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('last_import', ?)", (now,))
        conn.execute("INSERT INTO meta(key,value) VALUES ('data_version', '2') "
                     "ON CONFLICT(key) DO UPDATE SET value = value + 1")
    return {"ok": True, "imported": 1, "filename": "Web entry", "batch_id": batch_id, "override": override}


def delete_holding_override(bucket: str, symbol: str) -> None:
    with _write_lock, db() as conn:
        conn.execute(
            "DELETE FROM holding_overrides WHERE bucket = ? AND symbol = ?",
            (bucket, symbol),
        )


def upsert_instrument(symbol: str, **fields: Any) -> None:
    if not symbol:
        return
    allowed = {
        "name", "asset_class", "currency", "yahoo_symbol", "resolved_name",
        "status", "confidence", "alternatives", "error", "last_fetched", "updated_at",
    }
    fields = {k: v for k, v in fields.items() if k in allowed}
    if "alternatives" in fields and not isinstance(fields["alternatives"], str):
        fields["alternatives"] = json.dumps(fields["alternatives"])
    fields.setdefault("updated_at", utcnow())
    with _write_lock, db() as conn:
        existing = conn.execute("SELECT symbol FROM instruments WHERE symbol = ?", (symbol,)).fetchone()
        if existing:
            if fields:
                sets = ", ".join(f"{key} = ?" for key in fields)
                conn.execute(
                    f"UPDATE instruments SET {sets} WHERE symbol = ?",
                    [*fields.values(), symbol],
                )
        else:
            fields["symbol"] = symbol
            cols = ", ".join(fields)
            placeholders = ", ".join("?" for _ in fields)
            conn.execute(
                f"INSERT INTO instruments ({cols}) VALUES ({placeholders})",
                list(fields.values()),
            )


def ensure_instrument(symbol: str, name: str = "", asset_class: str = "") -> None:
    if not symbol:
        return
    with _write_lock, db() as conn:
        row = conn.execute("SELECT symbol FROM instruments WHERE symbol = ?", (symbol,)).fetchone()
        if row:
            if name or asset_class:
                conn.execute(
                    "UPDATE instruments SET "
                    "name = COALESCE(NULLIF(name, ''), ?), "
                    "asset_class = COALESCE(NULLIF(asset_class, ''), ?), "
                    "updated_at = ? WHERE symbol = ?",
                    (name, asset_class, utcnow(), symbol),
                )
        else:
            conn.execute(
                "INSERT INTO instruments(symbol, name, asset_class, status, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?)",
                (symbol, name, asset_class, utcnow()),
            )


# ---------------------------------------------------------------------------
# Prices / splits / FX
# ---------------------------------------------------------------------------


def upsert_prices(symbol: str, rows: Iterable[dict]) -> int:
    count = 0
    with _write_lock, db() as conn:
        for row in rows:
            conn.execute(
                "INSERT INTO prices(symbol, date, close, adj_close, raw_close, currency) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(symbol, date) DO UPDATE SET "
                "close = excluded.close, adj_close = excluded.adj_close, "
                "raw_close = excluded.raw_close, currency = excluded.currency",
                (
                    symbol, row["date"], row.get("close"), row.get("adj_close"),
                    row.get("raw_close"), row.get("currency"),
                ),
            )
            count += 1
    return count


def get_prices() -> dict[str, list[dict]]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM prices ORDER BY symbol, date").fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["symbol"], []).append(dict(r))
    return out


def replace_splits(symbol: str, rows: Iterable[dict]) -> None:
    with _write_lock, db() as conn:
        conn.execute("DELETE FROM splits WHERE symbol = ?", (symbol,))
        for row in rows:
            conn.execute(
                "INSERT OR REPLACE INTO splits(symbol, date, ratio, source) VALUES (?, ?, ?, ?)",
                (symbol, row["date"], row["ratio"], row.get("source", "yahoo")),
            )


def get_splits() -> dict[str, list[dict]]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM splits ORDER BY symbol, date").fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["symbol"], []).append(dict(r))
    return out


def upsert_fx(rows: Iterable[dict]) -> int:
    count = 0
    with _write_lock, db() as conn:
        for row in rows:
            conn.execute(
                "INSERT INTO fx_rates(date, currency, rate) VALUES (?, ?, ?) "
                "ON CONFLICT(date, currency) DO UPDATE SET rate = excluded.rate",
                (row["date"], row["currency"], row["rate"]),
            )
            count += 1
    return count


def get_fx() -> dict[str, list[dict]]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM fx_rates ORDER BY date").fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["currency"], []).append(dict(r))
    return out


# ---------------------------------------------------------------------------
# Import batches / maintenance
# ---------------------------------------------------------------------------


def create_batch(filename: str, report: dict) -> int:
    with _write_lock, db() as conn:
        cur = conn.execute(
            "INSERT INTO import_batches(filename, imported_at, rows_total, rows_imported, "
            "rows_duplicate, rows_error, report_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                filename, utcnow(), report.get("rows_total", 0),
                report.get("imported", 0), report.get("duplicates", 0),
                report.get("error_count", len(report.get("errors", []))), json.dumps(report, ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid)


def get_batches(limit: int = 20) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM import_batches ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["report"] = json.loads(d.pop("report_json") or "{}")
        except json.JSONDecodeError:
            d["report"] = {}
        out.append(d)
    return out


def delete_all_data() -> None:
    from .connectors import forget_portfolio_profiles

    forget_portfolio_profiles()
    with _write_lock, db() as conn:
        if vault_path(current_path()).exists():
            attach_vault(conn)
            conn.execute("DELETE FROM vault.sessions")
        for table in ("transactions", "prices", "splits", "fx_rates", "instruments", "import_batches", "fundamental_cache", "holding_overrides", "bank_accounts", "bank_connections"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM sqlite_sequence")
    bump_version()


# ---------------------------------------------------------------------------
# Bank connections and account snapshots
# ---------------------------------------------------------------------------


def _store_auth(conn: sqlite3.Connection, auth: dict, previous: dict) -> str:
    auth = dict(auth)
    state = auth.pop("sessionState", None)
    ref = previous.get("session_ref")
    if state or ref:
        attach_vault(conn)
        if state:
            ref = ref or uuid.uuid4().hex
            conn.execute("INSERT OR REPLACE INTO vault.sessions VALUES (?, ?)", (ref, state))
            auth["session_ref"] = ref
        else:
            conn.execute("DELETE FROM vault.sessions WHERE ref=?", (ref,))
    return json.dumps(auth, ensure_ascii=False)


def _connection_row(row: sqlite3.Row | None, conn: sqlite3.Connection) -> dict | None:
    if row is None:
        return None
    item = dict(row)
    try:
        item["auth"] = json.loads(item.pop("auth_json", None) or "{}")
    except json.JSONDecodeError:
        item["auth"] = {}
    if not isinstance(item["auth"], dict):
        item["auth"] = {}
    ref = item["auth"].pop("session_ref", None)
    if ref:
        attach_vault(conn)
        secret = conn.execute("SELECT state FROM vault.sessions WHERE ref=?", (ref,)).fetchone()
        if secret:
            item["auth"]["sessionState"] = secret[0]
    return item


def create_connection(provider: str, label: str, status: str = "pending") -> dict:
    now = utcnow()
    with _write_lock, db() as conn:
        cur = conn.execute(
            "INSERT INTO bank_connections(provider, label, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (provider, label, status, now, now),
        )
        row = conn.execute(
            "SELECT * FROM bank_connections WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _connection_row(row, conn) or {}


def get_connection(connection_id: int) -> dict | None:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM bank_connections WHERE id = ?", (int(connection_id),)
        ).fetchone()
        return _connection_row(row, conn)


def list_connections() -> list[dict]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM bank_connections ORDER BY id ASC").fetchall()
        return [_connection_row(row, conn) or {} for row in rows]


def update_connection(connection_id: int, **fields: Any) -> dict | None:
    allowed = {
        "label", "status", "process_id", "flow", "last_error", "last_sync_at",
    }
    sets: list[str] = []
    values: list[Any] = []
    for key, value in fields.items():
        if key in allowed:
            sets.append(f"{key} = ?")
            values.append(value)
    sets.append("updated_at = ?")
    values.append(utcnow())
    values.append(int(connection_id))
    with _write_lock, db() as conn:
        if fields.get("auth") is not None:
            previous = conn.execute("SELECT auth_json FROM bank_connections WHERE id=?", (connection_id,)).fetchone()
            if previous is None:
                return None
            sets.insert(0, "auth_json = ?")
            values.insert(0, _store_auth(conn, fields["auth"], json.loads(previous[0])))
        cur = conn.execute(
            f"UPDATE bank_connections SET {', '.join(sets)} WHERE id = ?", values
        )
        if not cur.rowcount:
            return None
        row = conn.execute(
            "SELECT * FROM bank_connections WHERE id = ?", (int(connection_id),)
        ).fetchone()
        return _connection_row(row, conn)


def delete_connection(connection_id: int, *, delete_transactions: bool = True) -> bool:
    conn_id = int(connection_id)
    with _write_lock, db() as conn:
        existed = conn.execute(
            "SELECT 1 FROM bank_connections WHERE id = ?", (conn_id,)
        ).fetchone() is not None
        conn.execute("DELETE FROM bank_accounts WHERE connection_id = ?", (conn_id,))
        previous = conn.execute("SELECT auth_json FROM bank_connections WHERE id=?", (conn_id,)).fetchone()
        if previous:
            _store_auth(conn, {}, json.loads(previous[0]))
        if delete_transactions:
            conn.execute("DELETE FROM transactions WHERE connection_id = ?", (conn_id,))
        conn.execute("DELETE FROM bank_connections WHERE id = ?", (conn_id,))
    if existed:
        bump_version()
    return existed


def replace_bank_accounts(connection_id: int, accounts: Iterable[dict]) -> int:
    conn_id = int(connection_id)
    now = utcnow()
    rows = list(accounts)
    with _write_lock, db() as conn:
        conn.execute("DELETE FROM bank_accounts WHERE connection_id = ?", (conn_id,))
        for row in rows:
            conn.execute(
                "INSERT OR REPLACE INTO bank_accounts("
                "connection_id, external_id, name, kind, bucket, currency, balance, "
                "balance_eur, parent_external_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    conn_id,
                    str(row.get("external_id") or ""),
                    str(row.get("name") or ""),
                    str(row.get("kind") or ""),
                    str(row.get("bucket") or "CASH").upper(),
                    str(row.get("currency") or "EUR").upper(),
                    float(row.get("balance") or 0.0),
                    float(row.get("balance_eur") or 0.0),
                    str(row.get("parent_external_id") or ""),
                    now,
                ),
            )
    return len(rows)


def list_bank_accounts(connection_id: int | None = None) -> list[dict]:
    with db() as conn:
        if connection_id is None:
            rows = conn.execute(
                "SELECT * FROM bank_accounts ORDER BY connection_id ASC, name ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM bank_accounts WHERE connection_id = ? ORDER BY name ASC",
                (int(connection_id),),
            ).fetchall()
    return [dict(row) for row in rows]


def get_stats() -> dict:
    with db() as conn:
        tx_count = int(conn.execute("SELECT COUNT(*) AS n FROM transactions").fetchone()["n"])
        row = conn.execute(
            "SELECT MIN(date) AS first, MAX(date) AS last FROM transactions"
        ).fetchone()
        inst_count = int(conn.execute("SELECT COUNT(*) AS n FROM instruments").fetchone()["n"])
        resolved = int(conn.execute(
            "SELECT COUNT(*) AS n FROM instruments WHERE yahoo_symbol IS NOT NULL AND yahoo_symbol != ''"
        ).fetchone()["n"])
        unresolved = int(conn.execute(
            "SELECT COUNT(*) AS n FROM instruments WHERE status = 'unresolved'"
        ).fetchone()["n"])
    return {
        "transactions": tx_count,
        "first_date": row["first"],
        "last_date": row["last"],
        "instruments": inst_count,
        "resolved_instruments": resolved,
        "unresolved_instruments": unresolved,
        "last_refresh": get_meta("last_refresh", ""),
        "last_import": get_meta("last_import", ""),
        "data_version": get_data_version(),
    }
