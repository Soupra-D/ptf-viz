"""Local accounts, isolated portfolios and expiring server-side sessions.

Accounts and sessions live in a small SQLite database next to the main
portfolio database. Each user gets an isolated portfolio database; user 1
keeps using the existing ``portfolio.db`` so an existing local install keeps
its data when the first admin account is created.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import db

USERNAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
MIN_PASSWORD = 12
MAX_PASSWORD = 256
MAX_FAILURES = 3
DEFAULT_SESSION_TTL = 7 * 24 * 3600
PLACEHOLDER_ADMIN_PASSWORDS = {
    "change-me-before-deploying",
    "replace-with-a-strong-password",
    "choose-a-long-password",
}

_initialized: set[Path] = set()
_initialized_dbs: set[Path] = set()
_init_lock = threading.Lock()
_db_lock = threading.Lock()


def accounts_path() -> Path:
    return db.DB_PATH.with_name("accounts.sqlite3")


@contextmanager
def store() -> Iterator[sqlite3.Connection]:
    path = accounts_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def init() -> None:
    path = accounts_path()
    with _init_lock:
        if path in _initialized and path.exists():
            return
        with store() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS users(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    salt BLOB NOT NULL,
                    password BLOB NOT NULL,
                    failures INTEGER NOT NULL DEFAULT 0,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    disabled INTEGER NOT NULL DEFAULT 0,
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT '',
                    last_login TEXT
                );
                CREATE TABLE IF NOT EXISTS sessions(
                    token BLOB PRIMARY KEY,
                    user INTEGER NOT NULL,
                    expires INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user);
                CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires);
            ''')
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
            migrations = {
                "failures": "INTEGER NOT NULL DEFAULT 0",
                "is_admin": "INTEGER NOT NULL DEFAULT 0",
                "disabled": "INTEGER NOT NULL DEFAULT 0",
                "must_change_password": "INTEGER NOT NULL DEFAULT 0",
                "created_at": "TEXT NOT NULL DEFAULT ''",
                "last_login": "TEXT",
            }
            for column, definition in migrations.items():
                if column not in columns:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
            has_users = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            has_admin = conn.execute("SELECT 1 FROM users WHERE is_admin = 1 LIMIT 1").fetchone()
            if has_users and not has_admin:
                conn.execute("UPDATE users SET is_admin = 1 WHERE id = (SELECT MIN(id) FROM users)")
        _initialized.add(path)


def session_ttl() -> int:
    raw = os.environ.get("FOLIO_SESSION_TTL", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_SESSION_TTL
    return value if 300 <= value <= 90 * 24 * 3600 else DEFAULT_SESSION_TTL


def derive(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)


def digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _validate_password(password: Any) -> str:
    if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise ValueError(f"Use a password of {MIN_PASSWORD}–{MAX_PASSWORD} characters.")
    return password


def _validate_name(name: Any) -> str:
    if not isinstance(name, str) or not USERNAME_RE.fullmatch(name):
        raise ValueError("Use 1–64 letters, digits, dots, underscores or hyphens for the username.")
    return name


def _public_user(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "is_admin": bool(row["is_admin"]),
        "disabled": bool(row["disabled"]),
        "must_change_password": bool(row["must_change_password"]),
        "locked": int(row["failures"] or 0) >= MAX_FAILURES,
        "created_at": row["created_at"] or "",
        "last_login": row["last_login"],
    }


def count_users() -> int:
    init()
    with store() as conn:
        return int(conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"])


def has_users() -> bool:
    init()
    with store() as conn:
        return conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def get_user(user_id: int) -> dict[str, Any] | None:
    init()
    with store() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
    return _public_user(row) if row else None


def get_user_by_name(name: str) -> dict[str, Any] | None:
    init()
    with store() as conn:
        row = conn.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
    return _public_user(row) if row else None


def list_users() -> list[dict[str, Any]]:
    init()
    now = int(time.time())
    with store() as conn:
        rows = conn.execute(
            "SELECT u.*, (SELECT COUNT(*) FROM sessions s "
            "WHERE s.user = u.id AND s.expires > ?) AS active_sessions "
            "FROM users u ORDER BY u.id",
            (now,),
        ).fetchall()
    users = []
    for row in rows:
        user = _public_user(row)
        user["active_sessions"] = int(row["active_sessions"])
        users.append(user)
    return users


def create(
    name: str,
    password: str,
    admin: bool | None = None,
    *,
    only_if_empty: bool = False,
    must_change_password: bool = False,
) -> dict[str, Any]:
    init()
    name = _validate_name(name)
    password = _validate_password(password)
    salt = secrets.token_bytes(16)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        first = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] == 0
        if only_if_empty and not first:
            raise ValueError("Initial setup is already complete.")
        if admin is None:
            admin = first
        try:
            cur = conn.execute(
                "INSERT INTO users(name, salt, password, is_admin, created_at, must_change_password) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    name, salt, derive(password, salt), 1 if admin else 0, db.utcnow(),
                    1 if must_change_password else 0,
                ),
            )
        except sqlite3.IntegrityError:
            raise ValueError("Username already exists.") from None
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _public_user(row)


def bootstrap_admin_from_env() -> dict[str, Any] | None:
    """Create the first administrator from deployment environment variables.

    ``FOLIO_ADMIN_PASSWORD`` is required for bootstrap; ``FOLIO_ADMIN_USERNAME``
    defaults to ``admin``. Existing accounts are never modified by the
    environment, and the bootstrap account must change its password on first
    sign-in.
    """
    password = os.environ.get("FOLIO_ADMIN_PASSWORD", "")
    if not password:
        return None
    if password.strip().lower() in PLACEHOLDER_ADMIN_PASSWORDS:
        raise ValueError("FOLIO_ADMIN_PASSWORD is still a placeholder; set a unique password.")
    init()
    if has_users():
        return None
    name = (os.environ.get("FOLIO_ADMIN_USERNAME") or "admin").strip()
    try:
        return create(
            name,
            password,
            admin=True,
            only_if_empty=True,
            must_change_password=True,
        )
    except ValueError as exc:
        if str(exc) == "Initial setup is already complete.":
            return None
        raise


def login(name: str, password: str) -> str | None:
    init()
    if not isinstance(name, str) or not isinstance(password, str):
        return None
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
        if not user:
            # Keep unknown-user failures close to the cost of a real check.
            derive(password[:MAX_PASSWORD], b"\0" * 16)
            return None
        if user["disabled"] or int(user["failures"] or 0) >= MAX_FAILURES:
            return None
        if len(password) > MAX_PASSWORD or not secrets.compare_digest(
            derive(password, user["salt"]), user["password"]
        ):
            failures = int(user["failures"] or 0) + 1
            conn.execute("UPDATE users SET failures = ? WHERE id = ?", (failures, user["id"]))
            if failures >= MAX_FAILURES:
                conn.execute("DELETE FROM sessions WHERE user = ?", (user["id"],))
            return None
        now = int(time.time())
        token = secrets.token_urlsafe(32)
        conn.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
        conn.execute(
            "UPDATE users SET failures = 0, last_login = ? WHERE id = ?",
            (db.utcnow(), user["id"]),
        )
        conn.execute(
            "INSERT INTO sessions(token, user, expires) VALUES (?, ?, ?)",
            (digest(token), user["id"], now + session_ttl()),
        )
        return token


def identify(token: str | None) -> dict[str, Any] | None:
    if not token or not isinstance(token, str):
        return None
    init()
    with store() as conn:
        row = conn.execute(
            "SELECT users.*, sessions.expires AS session_expires "
            "FROM users JOIN sessions ON users.id = sessions.user "
            "WHERE sessions.token = ? AND sessions.expires > ? AND users.failures < ? "
            "AND users.disabled = 0",
            (digest(token), int(time.time()), MAX_FAILURES),
        ).fetchone()
    if not row:
        return None
    user = _public_user(row)
    user["session_expires"] = int(row["session_expires"])
    return user


def logout(token: str | None) -> None:
    if not token or not isinstance(token, str):
        return
    init()
    with store() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (digest(token),))


def unlock(name: str) -> None:
    init()
    with store() as conn:
        if not conn.execute("UPDATE users SET failures = 0 WHERE name = ?", (name,)).rowcount:
            raise ValueError("Unknown username.")


def unlock_user(user_id: int) -> dict[str, Any] | None:
    init()
    with store() as conn:
        cur = conn.execute("UPDATE users SET failures = 0 WHERE id = ?", (int(user_id),))
        if not cur.rowcount:
            raise ValueError("Unknown user.")
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
    return _public_user(row) if row else None


def set_disabled(
    user_id: int,
    disabled: bool = True,
    *,
    actor_id: int | None = None,
) -> dict[str, Any] | None:
    init()
    uid = int(user_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if not row:
            raise ValueError("Unknown user.")
        if disabled and actor_id is not None and int(actor_id) == uid:
            raise ValueError("You cannot disable your own account.")
        if disabled and row["is_admin"] and not row["disabled"]:
            remaining = conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE is_admin = 1 AND disabled = 0 AND id != ?",
                (uid,),
            ).fetchone()["n"]
            if remaining == 0:
                raise ValueError("Cannot disable the last active administrator.")
        conn.execute(
            "UPDATE users SET disabled = ? WHERE id = ?",
            (1 if disabled else 0, uid),
        )
        if disabled:
            conn.execute("DELETE FROM sessions WHERE user = ?", (uid,))
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return _public_user(row) if row else None


def delete_user(user_id: int, *, actor_id: int | None = None) -> None:
    init()
    uid = int(user_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if not row:
            raise ValueError("Unknown user.")
        if uid == 1:
            raise ValueError("The original account cannot be deleted.")
        if actor_id is not None and int(actor_id) == uid:
            raise ValueError("You cannot delete your own account.")
        if row["is_admin"] and not row["disabled"]:
            remaining = conn.execute(
                "SELECT COUNT(*) AS n FROM users "
                "WHERE is_admin = 1 AND disabled = 0 AND id != ?",
                (uid,),
            ).fetchone()["n"]
            if remaining == 0:
                raise ValueError("Cannot delete the last administrator.")
        conn.execute("DELETE FROM sessions WHERE user = ?", (uid,))
        conn.execute("DELETE FROM users WHERE id = ?", (uid,))


def reset_password(user_id: int, password: str) -> None:
    init()
    password = _validate_password(password)
    salt = secrets.token_bytes(16)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE users SET salt = ?, password = ?, failures = 0, "
            "must_change_password = 0 WHERE id = ?",
            (salt, derive(password, salt), int(user_id)),
        )
        if not cur.rowcount:
            raise ValueError("Unknown user.")
        conn.execute("DELETE FROM sessions WHERE user = ?", (int(user_id),))


def change_password(user_id: int, current_password: str, new_password: str) -> None:
    init()
    new_password = _validate_password(new_password)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if not user:
            raise ValueError("Unknown user.")
        if (
            not isinstance(current_password, str)
            or len(current_password) > MAX_PASSWORD
            or not secrets.compare_digest(derive(current_password, user["salt"]), user["password"])
        ):
            raise ValueError("Current password is incorrect.")
        if new_password == current_password:
            raise ValueError("New password must differ from the current password.")
        salt = secrets.token_bytes(16)
        conn.execute(
            "UPDATE users SET salt = ?, password = ?, failures = 0, "
            "must_change_password = 0 WHERE id = ?",
            (salt, derive(new_password, salt), int(user_id)),
        )
        conn.execute("DELETE FROM sessions WHERE user = ?", (int(user_id),))


def portfolio_path(user_id: int) -> Path:
    """Return the isolated portfolio database path for a user."""
    if int(user_id) == 1:
        return db.DB_PATH
    return db.DB_PATH.with_name("users") / f"user-{int(user_id)}.db"


def ensure_portfolio_db(user_id: int) -> Path:
    """Create a user's portfolio database and schema on first use."""
    path = portfolio_path(user_id)
    with _db_lock:
        if path in _initialized_dbs and path.exists():
            return path
        with db.using_path(path):
            db.init()
        _initialized_dbs.add(path)
    return path


@contextmanager
def user_context(user_id: int) -> Iterator[Path]:
    """Bind this thread/request to one user's isolated portfolio database."""
    path = ensure_portfolio_db(user_id)
    with db.using_path(path):
        yield path


def remove_portfolio_data(user_id: int) -> None:
    """Remove a non-primary user's isolated database files."""
    uid = int(user_id)
    if uid == 1:
        raise ValueError("The original account's data cannot be removed.")
    path = portfolio_path(uid)
    with _db_lock:
        for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass
        _initialized_dbs.discard(path)
