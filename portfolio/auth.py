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
MAX_FAILURES = 5
DEFAULT_SESSION_TTL = 7 * 24 * 3600
COMPARE_ACCESS_TTL = 15 * 60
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
    path = db.private_database(accounts_path())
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
                CREATE TABLE IF NOT EXISTS friendships(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    requester_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    addressee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'accepted')),
                    created_at TEXT NOT NULL DEFAULT '',
                    accepted_at TEXT,
                    UNIQUE(requester_id, addressee_id),
                    CHECK(requester_id != addressee_id)
                );
                CREATE INDEX IF NOT EXISTS idx_friendships_requester
                    ON friendships(requester_id);
                CREATE INDEX IF NOT EXISTS idx_friendships_addressee
                    ON friendships(addressee_id);
                CREATE TABLE IF NOT EXISTS friend_compare_requests(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pair_key TEXT NOT NULL UNIQUE,
                    requester_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    friend_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'accepted')),
                    created_at TEXT NOT NULL DEFAULT '',
                    accepted_at TEXT,
                    expires_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_compare_requester
                    ON friend_compare_requests(requester_id);
                CREATE INDEX IF NOT EXISTS idx_compare_friend
                    ON friend_compare_requests(friend_id);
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
        if portfolio_path(uid).exists():
            from .connectors import forget_portfolio_profiles

            with user_context(uid):
                forget_portfolio_profiles()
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
        for candidate in (Path(str(base) + suffix) for base in (path, db.vault_path(path))
                          for suffix in ("", "-wal", "-shm", "-journal")):
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass
        _initialized_dbs.discard(path)


# ---------------------------------------------------------------------------
# Friendships
# ---------------------------------------------------------------------------


def _friendship_between(conn: sqlite3.Connection, a: int, b: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM friendships "
        "WHERE (requester_id = ? AND addressee_id = ?) "
        "   OR (requester_id = ? AND addressee_id = ?)",
        (a, b, b, a),
    ).fetchone()


def _pair_key(a: int, b: int) -> str:
    low, high = sorted((int(a), int(b)))
    return f"{low}:{high}"


def _compare_row(conn: sqlite3.Connection, a: int, b: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM friend_compare_requests WHERE pair_key = ?",
        (_pair_key(a, b),),
    ).fetchone()


def _compare_state(row: sqlite3.Row | None, viewer_id: int, now: int) -> dict[str, Any]:
    if not row:
        return {"compare_status": "none"}
    if row["status"] == "accepted":
        expires_at = int(row["expires_at"] or 0)
        if expires_at > now:
            return {
                "compare_status": "active",
                "compare_request_id": int(row["id"]),
                "compare_expires_at": expires_at,
            }
        return {
            "compare_status": "expired",
            "compare_request_id": int(row["id"]),
            "compare_expires_at": expires_at,
        }
    if int(row["requester_id"]) == int(viewer_id):
        return {
            "compare_status": "pending_outgoing",
            "compare_request_id": int(row["id"]),
        }
    return {
        "compare_status": "pending_incoming",
        "compare_request_id": int(row["id"]),
    }


def _friend_summary(conn: sqlite3.Connection, user_id: int) -> dict[str, Any]:
    uid = int(user_id)
    now = int(time.time())
    rows = conn.execute(
        "SELECT f.id AS friendship_id, f.requester_id, f.addressee_id, f.status, "
        "       f.created_at, f.accepted_at, "
        "       u.id, u.name, u.disabled "
        "FROM friendships f "
        "JOIN users u ON u.id = CASE WHEN f.requester_id = ? THEN f.addressee_id ELSE f.requester_id END "
        "WHERE f.requester_id = ? OR f.addressee_id = ? "
        "ORDER BY u.name COLLATE NOCASE, u.id",
        (uid, uid, uid),
    ).fetchall()
    compare_rows = conn.execute(
        "SELECT c.*, "
        "       ru.name AS requester_name, fu.name AS friend_name "
        "FROM friend_compare_requests c "
        "JOIN users ru ON ru.id = c.requester_id "
        "JOIN users fu ON fu.id = c.friend_id "
        "WHERE c.requester_id = ? OR c.friend_id = ? "
        "ORDER BY c.created_at, c.id",
        (uid, uid),
    ).fetchall()
    compare_incoming: list[dict[str, Any]] = []
    compare_outgoing: list[dict[str, Any]] = []
    for crow in compare_rows:
        if crow["status"] != "pending":
            continue
        if int(crow["friend_id"]) == uid:
            compare_incoming.append({
                "request_id": int(crow["id"]),
                "user_id": int(crow["requester_id"]),
                "name": crow["requester_name"],
                "created_at": crow["created_at"] or "",
            })
        else:
            compare_outgoing.append({
                "request_id": int(crow["id"]),
                "user_id": int(crow["friend_id"]),
                "name": crow["friend_name"],
                "created_at": crow["created_at"] or "",
            })
    friends: list[dict[str, Any]] = []
    incoming: list[dict[str, Any]] = []
    outgoing: list[dict[str, Any]] = []
    relationship: dict[int, str] = {}
    friend_compare: dict[int, dict[str, Any]] = {}
    for row in rows:
        if row["disabled"]:
            continue
        other_id = int(row["id"])
        other = {
            "id": other_id,
            "name": row["name"],
            "created_at": row["created_at"] or "",
        }
        if row["status"] == "accepted":
            other["since"] = row["accepted_at"] or row["created_at"] or ""
            state = _compare_state(_compare_row(conn, uid, other_id), uid, now)
            other.update(state)
            friend_compare[other_id] = state
            friends.append(other)
            relationship[other_id] = "friends"
        elif int(row["requester_id"]) == uid:
            outgoing.append(other)
            relationship[other_id] = "pending_outgoing"
        else:
            incoming.append(other)
            relationship[other_id] = "pending_incoming"
    users = []
    for row in conn.execute(
        "SELECT id, name, created_at FROM users "
        "WHERE disabled = 0 AND id != ? ORDER BY name COLLATE NOCASE, id",
        (uid,),
    ):
        other_id = int(row["id"])
        entry = {
            "id": other_id,
            "name": row["name"],
            "created_at": row["created_at"] or "",
            "relationship": relationship.get(other_id, "none"),
        }
        if other_id in friend_compare:
            entry.update(friend_compare[other_id])
        users.append(entry)
    return {
        "user_id": uid,
        "friends": friends,
        "incoming": incoming,
        "outgoing": outgoing,
        "compare_incoming": compare_incoming,
        "compare_outgoing": compare_outgoing,
        "users": users,
    }


def friends_summary(user_id: int) -> dict[str, Any]:
    init()
    with store() as conn:
        return _friend_summary(conn, int(user_id))


def compare_access_expiry(user_a: int, user_b: int) -> int | None:
    """Return the active compare-access expiry epoch for this pair, if any."""
    init()
    with store() as conn:
        row = _compare_row(conn, int(user_a), int(user_b))
    if row and row["status"] == "accepted":
        expires_at = int(row["expires_at"] or 0)
        if expires_at > int(time.time()):
            return expires_at
    return None


def request_compare(user_id: int, friend_id: int) -> dict[str, Any]:
    init()
    uid, fid = int(user_id), int(friend_id)
    if uid == fid:
        raise ValueError("You cannot compare with yourself.")
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _active_user(conn, uid)
        _active_user(conn, fid)
        friendship = _friendship_between(conn, uid, fid)
        if not friendship or friendship["status"] != "accepted":
            raise PermissionError("You can only request a comparison with accepted friends.")
        now = int(time.time())
        row = _compare_row(conn, uid, fid)
        if row:
            if row["status"] == "pending":
                if int(row["requester_id"]) == fid and int(row["friend_id"]) == uid:
                    expires_at = now + COMPARE_ACCESS_TTL
                    conn.execute(
                        "UPDATE friend_compare_requests SET status = 'accepted', "
                        "accepted_at = ?, expires_at = ?, requester_id = ?, friend_id = ? "
                        "WHERE id = ?",
                        (db.utcnow(), expires_at, fid, uid, row["id"]),
                    )
                    return {
                        "ok": True, "status": "accepted",
                        "expires_at": expires_at,
                        **_friend_summary(conn, uid),
                    }
                raise ValueError("Comparison request already sent.")
            if int(row["expires_at"] or 0) > now:
                raise ValueError("Comparison access is already active.")
            conn.execute("DELETE FROM friend_compare_requests WHERE id = ?", (row["id"],))
        cur = conn.execute(
            "INSERT INTO friend_compare_requests"
            "(pair_key, requester_id, friend_id, status, created_at) "
            "VALUES (?, ?, ?, 'pending', ?)",
            (_pair_key(uid, fid), uid, fid, db.utcnow()),
        )
        return {
            "ok": True,
            "status": "pending",
            "request_id": int(cur.lastrowid),
            **_friend_summary(conn, uid),
        }


def accept_compare(user_id: int, requester_id: int) -> dict[str, Any]:
    init()
    uid, rid = int(user_id), int(requester_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM friend_compare_requests "
            "WHERE requester_id = ? AND friend_id = ? AND status = 'pending'",
            (rid, uid),
        ).fetchone()
        if not row:
            raise ValueError("No pending comparison request from this user.")
        if not _friendship_between(conn, uid, rid):
            raise PermissionError("You can only compare with accepted friends.")
        expires_at = int(time.time()) + COMPARE_ACCESS_TTL
        conn.execute(
            "UPDATE friend_compare_requests SET status = 'accepted', "
            "accepted_at = ?, expires_at = ? WHERE id = ?",
            (db.utcnow(), expires_at, row["id"]),
        )
        return {
            "ok": True,
            "status": "accepted",
            "request_id": int(row["id"]),
            "expires_at": expires_at,
            **_friend_summary(conn, uid),
        }


def accept_compare_request(user_id: int, request_id: int) -> dict[str, Any]:
    init()
    uid, fid = int(user_id), int(request_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM friend_compare_requests "
            "WHERE id = ? AND friend_id = ? AND status = 'pending'",
            (fid, uid),
        ).fetchone()
        if not row:
            raise ValueError("No pending comparison request found.")
        if not _friendship_between(conn, uid, int(row["requester_id"])):
            raise PermissionError("You can only compare with accepted friends.")
        expires_at = int(time.time()) + COMPARE_ACCESS_TTL
        conn.execute(
            "UPDATE friend_compare_requests SET status = 'accepted', "
            "accepted_at = ?, expires_at = ? WHERE id = ?",
            (db.utcnow(), expires_at, row["id"]),
        )
        return {
            "ok": True,
            "status": "accepted",
            "request_id": int(row["id"]),
            "expires_at": expires_at,
            **_friend_summary(conn, uid),
        }


def decline_compare(user_id: int, requester_id: int) -> dict[str, Any]:
    init()
    uid, rid = int(user_id), int(requester_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM friend_compare_requests "
            "WHERE requester_id = ? AND friend_id = ? AND status = 'pending'",
            (rid, uid),
        ).fetchone()
        if not row:
            raise ValueError("No pending comparison request from this user.")
        conn.execute("DELETE FROM friend_compare_requests WHERE id = ?", (row["id"],))
        return {"ok": True, "status": "declined", **_friend_summary(conn, uid)}


def cancel_compare(user_id: int, friend_id: int) -> dict[str, Any]:
    init()
    uid, fid = int(user_id), int(friend_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM friend_compare_requests "
            "WHERE requester_id = ? AND friend_id = ? AND status = 'pending'",
            (uid, fid),
        ).fetchone()
        if not row:
            raise ValueError("No pending comparison request to cancel.")
        conn.execute("DELETE FROM friend_compare_requests WHERE id = ?", (row["id"],))
        return {"ok": True, "status": "cancelled", **_friend_summary(conn, uid)}


def _active_user(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
    if not row or row["disabled"]:
        raise ValueError("Unknown user.")
    return row


def are_friends(user_a: int, user_b: int) -> bool:
    init()
    with store() as conn:
        row = _friendship_between(conn, int(user_a), int(user_b))
    return bool(row and row["status"] == "accepted")


def request_friend(user_id: int, target_id: int) -> dict[str, Any]:
    init()
    uid, tid = int(user_id), int(target_id)
    if uid == tid:
        raise ValueError("You cannot add yourself as a friend.")
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _active_user(conn, uid)
        _active_user(conn, tid)
        row = _friendship_between(conn, uid, tid)
        if row and row["status"] == "accepted":
            raise ValueError("Already friends.")
        if row and row["status"] == "pending":
            if int(row["requester_id"]) == tid and int(row["addressee_id"]) == uid:
                now = db.utcnow()
                conn.execute(
                    "UPDATE friendships SET status = 'accepted', accepted_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                return {"ok": True, "status": "accepted", **_friend_summary(conn, uid)}
            raise ValueError("Friend request already sent.")
        conn.execute(
            "INSERT INTO friendships(requester_id, addressee_id, status, created_at) "
            "VALUES (?, ?, 'pending', ?)",
            (uid, tid, db.utcnow()),
        )
        return {"ok": True, "status": "pending", **_friend_summary(conn, uid)}


def accept_friend(user_id: int, requester_id: int) -> dict[str, Any]:
    init()
    uid, rid = int(user_id), int(requester_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM friendships WHERE requester_id = ? AND addressee_id = ? "
            "AND status = 'pending'",
            (rid, uid),
        ).fetchone()
        if not row:
            raise ValueError("No pending friend request from this user.")
        conn.execute(
            "UPDATE friendships SET status = 'accepted', accepted_at = ? WHERE id = ?",
            (db.utcnow(), row["id"]),
        )
        return {"ok": True, "status": "accepted", **_friend_summary(conn, uid)}


def accept_friend_request(user_id: int, request_id: int) -> dict[str, Any]:
    init()
    uid, fid = int(user_id), int(request_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM friendships WHERE id = ? AND addressee_id = ? AND status = 'pending'",
            (fid, uid),
        ).fetchone()
        if not row:
            raise ValueError("No pending friend request found.")
        conn.execute(
            "UPDATE friendships SET status = 'accepted', accepted_at = ? WHERE id = ?",
            (db.utcnow(), row["id"]),
        )
        return {"ok": True, "status": "accepted", **_friend_summary(conn, uid)}


def remove_friend(user_id: int, other_id: int) -> dict[str, Any]:
    init()
    uid, oid = int(user_id), int(other_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _friendship_between(conn, uid, oid)
        if not row:
            raise ValueError("No friendship or request found.")
        conn.execute("DELETE FROM friendships WHERE id = ?", (row["id"],))
        conn.execute(
            "DELETE FROM friend_compare_requests WHERE pair_key = ?",
            (_pair_key(uid, oid),),
        )
        return {"ok": True, "status": "removed", **_friend_summary(conn, uid)}


def decline_friend(user_id: int, requester_id: int) -> dict[str, Any]:
    init()
    uid, rid = int(user_id), int(requester_id)
    with store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM friendships WHERE requester_id = ? AND addressee_id = ? "
            "AND status = 'pending'",
            (rid, uid),
        ).fetchone()
        if not row:
            raise ValueError("No pending friend request from this user.")
        conn.execute("DELETE FROM friendships WHERE id = ?", (row["id"],))
        return {"ok": True, "status": "declined", **_friend_summary(conn, uid)}
