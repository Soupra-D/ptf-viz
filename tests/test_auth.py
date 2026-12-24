"""Tests for accounts, sessions, access control and per-user isolation."""

from __future__ import annotations

import http.cookiejar
import json
import os
import sqlite3
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from unittest import mock

try:
    from .support import TempDbTestCase
    from .test_api import make_csv, sample_rows
except ImportError:  # pragma: no cover
    from support import TempDbTestCase
    from test_api import make_csv, sample_rows

import app as app_module
from portfolio import auth, db, market

ADMIN_PASSWORD = "correct-horse-battery"
USER_PASSWORD = "alice-long-password"


class AuthModuleTest(TempDbTestCase):
    def test_first_admin_setup_sessions_are_hashed_and_expire(self) -> None:
        self.assertFalse(auth.has_users())
        admin = auth.create("admin", ADMIN_PASSWORD, admin=True)
        self.assertTrue(admin["is_admin"])
        self.assertEqual(auth.count_users(), 1)
        self.assertTrue(auth.has_users())
        self.assertEqual(auth.get_user_by_name("admin")["id"], admin["id"])
        self.assertEqual(auth.get_user(admin["id"])["name"], "admin")

        token = auth.login("admin", ADMIN_PASSWORD)
        self.assertTrue(token)
        session = auth.identify(token)
        self.assertIsNotNone(session)
        self.assertEqual(session["name"], "admin")
        self.assertGreater(session["session_expires"], 0)

        with auth.store() as conn:
            stored = conn.execute("SELECT token FROM sessions").fetchone()["token"]
        self.assertNotEqual(bytes(stored), token.encode())
        self.assertEqual(bytes(stored), auth.digest(token))

        auth.logout(token)
        self.assertIsNone(auth.identify(token))

        token2 = auth.login("admin", ADMIN_PASSWORD)
        self.assertTrue(token2)
        with auth.store() as conn:
            conn.execute("UPDATE sessions SET expires = 1")
        self.assertIsNone(auth.identify(token2))

        with mock.patch.dict(os.environ, {"FOLIO_SESSION_TTL": "600"}):
            self.assertEqual(auth.session_ttl(), 600)
        with mock.patch.dict(os.environ, {"FOLIO_SESSION_TTL": "1"}):
            self.assertEqual(auth.session_ttl(), auth.DEFAULT_SESSION_TTL)

    def test_existing_skeleton_accounts_database_migrates(self) -> None:
        path = auth.accounts_path()
        salt = b"0123456789abcdef"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript('''
                CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE,
                    salt BLOB NOT NULL, password BLOB NOT NULL, failures INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE sessions(token BLOB PRIMARY KEY, user INTEGER NOT NULL, expires INTEGER NOT NULL);
            ''')
            conn.execute(
                "INSERT INTO users(id, name, salt, password, failures) VALUES (1, ?, ?, ?, 0)",
                ("admin", salt, auth.derive(ADMIN_PASSWORD, salt)),
            )
            conn.commit()
        auth.init()
        user = auth.get_user(1)
        self.assertTrue(user["is_admin"])
        self.assertEqual(user["name"], "admin")
        self.assertFalse(user["locked"])
        self.assertFalse(user["must_change_password"])
        self.assertTrue(auth.login("admin", ADMIN_PASSWORD))

    def test_refresh_worker_uses_requested_isolated_database(self) -> None:
        admin = auth.create("admin", ADMIN_PASSWORD, admin=True)
        alice = auth.create("alice", USER_PASSWORD)
        alice_path = auth.ensure_portfolio_db(alice["id"])
        admin_path = auth.ensure_portfolio_db(admin["id"])
        market._refresh_worker(False, str(alice_path))
        state = market._refresh_states[str(alice_path)]
        self.assertFalse(state["running"])
        self.assertEqual(state["message"], "No transactions to refresh")
        self.assertNotIn(str(admin_path), market._refresh_states)
        with db.using_path(alice_path):
            status = market.get_refresh_status()
        self.assertEqual(status["message"], "No transactions to refresh")

    def test_env_bootstrap_creates_admin_once_and_requires_password_change(self) -> None:
        with mock.patch.dict(os.environ, {
            "FOLIO_ADMIN_USERNAME": "root",
            "FOLIO_ADMIN_PASSWORD": "bootstrap-admin-password",
        }):
            created = auth.bootstrap_admin_from_env()
            self.assertIsNotNone(created)
            self.assertEqual(created["name"], "root")
            self.assertTrue(created["is_admin"])
            self.assertTrue(created["must_change_password"])
            self.assertIsNone(auth.bootstrap_admin_from_env())
            self.assertEqual(auth.count_users(), 1)

            token = auth.login("root", "bootstrap-admin-password")
            self.assertTrue(token)
            session = auth.identify(token)
            self.assertTrue(session["must_change_password"])

            # Existing accounts are not touched by the environment again.
            with mock.patch.dict(os.environ, {"FOLIO_ADMIN_PASSWORD": "another-admin-password"}):
                self.assertIsNone(auth.bootstrap_admin_from_env())
            self.assertIsNone(auth.login("root", "another-admin-password"))
            self.assertTrue(auth.login("root", "bootstrap-admin-password"))

            auth.change_password(session["id"], "bootstrap-admin-password", "changed-admin-password")
            self.assertFalse(auth.get_user(session["id"])["must_change_password"])
            self.assertIsNone(auth.identify(token))
            self.assertTrue(auth.login("root", "changed-admin-password"))

    def test_env_bootstrap_validation_and_defaults(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("FOLIO_ADMIN_PASSWORD", None)
            os.environ.pop("FOLIO_ADMIN_USERNAME", None)
            self.assertIsNone(auth.bootstrap_admin_from_env())

        with mock.patch.dict(os.environ, {
            "FOLIO_ADMIN_PASSWORD": "change-me-before-deploying",
        }):
            with self.assertRaises(ValueError):
                auth.bootstrap_admin_from_env()

        with mock.patch.dict(os.environ, {"FOLIO_ADMIN_PASSWORD": "short"}):
            with self.assertRaises(ValueError):
                auth.bootstrap_admin_from_env()

        with mock.patch.dict(os.environ, {"FOLIO_ADMIN_PASSWORD": "env-admin-password"}):
            os.environ.pop("FOLIO_ADMIN_USERNAME", None)
            created = auth.bootstrap_admin_from_env()
        self.assertIsNotNone(created)
        self.assertEqual(created["name"], "admin")
        self.assertTrue(created["must_change_password"])

    def test_validation_lockout_unlock_reset_and_change_password(self) -> None:
        with self.assertRaises(ValueError):
            auth.create("bad name", ADMIN_PASSWORD)
        with self.assertRaises(ValueError):
            auth.create("admin", "short")
        admin = auth.create("admin", ADMIN_PASSWORD, admin=True)
        with self.assertRaises(ValueError):
            auth.create("ADMIN", USER_PASSWORD)
        with self.assertRaises(ValueError):
            auth.create("second", ADMIN_PASSWORD, only_if_empty=True)

        alice = auth.create("alice", USER_PASSWORD)
        self.assertFalse(alice["is_admin"])
        for _ in range(4):
            self.assertIsNone(auth.login("alice", "wrong-password-123"))
        self.assertFalse(auth.get_user(alice["id"])["locked"])
        self.assertIsNone(auth.login("alice", "wrong-password-123"))
        self.assertIsNone(auth.login("alice", USER_PASSWORD))
        self.assertTrue(auth.get_user(alice["id"])["locked"])
        auth.unlock_user(alice["id"])
        self.assertFalse(auth.get_user(alice["id"])["locked"])
        token = auth.login("alice", USER_PASSWORD)
        self.assertTrue(token)

        auth.reset_password(alice["id"], "new-alice-password")
        self.assertIsNone(auth.identify(token))
        self.assertIsNone(auth.login("alice", USER_PASSWORD))
        self.assertTrue(auth.login("alice", "new-alice-password"))

        with self.assertRaises(ValueError):
            auth.change_password(alice["id"], "not-current-password", "another-password-1")
        auth.change_password(alice["id"], "new-alice-password", "changed-alice-password")
        self.assertIsNone(auth.login("alice", "new-alice-password"))
        token2 = auth.login("alice", "changed-alice-password")
        self.assertTrue(token2)

        auth.set_disabled(alice["id"], True)
        self.assertIsNone(auth.identify(token2))
        self.assertIsNone(auth.login("alice", "changed-alice-password"))
        auth.set_disabled(alice["id"], False)
        self.assertTrue(auth.login("alice", "changed-alice-password"))

        auth.create("bob", "bob-long-password")
        self.assertIsNone(auth.login("nobody", "anything-long"))
        self.assertEqual(len(auth.list_users()), 3)
        self.assertEqual(auth.list_users()[0]["id"], admin["id"])

    def test_management_guards_and_isolated_portfolio_contexts(self) -> None:
        admin = auth.create("admin", ADMIN_PASSWORD, admin=True)
        second = auth.create("second", "second-long-password", admin=True)
        alice = auth.create("alice", USER_PASSWORD)

        with self.assertRaises(ValueError):
            auth.set_disabled(admin["id"], True, actor_id=admin["id"])
        with self.assertRaises(ValueError):
            auth.delete_user(admin["id"], actor_id=second["id"])
        with self.assertRaises(ValueError):
            auth.delete_user(admin["id"], actor_id=admin["id"])

        auth.set_disabled(second["id"], True)
        with self.assertRaises(ValueError):
            auth.set_disabled(admin["id"], True, actor_id=second["id"])
        with self.assertRaises(ValueError):
            auth.delete_user(admin["id"], actor_id=second["id"])

        with auth.user_context(admin["id"]):
            db.set_meta("marker", "admin")
            self.assertEqual(db.get_meta("marker"), "admin")
        with auth.user_context(alice["id"]):
            self.assertIsNone(db.get_meta("marker"))
            db.set_meta("marker", "alice")
        with auth.user_context(admin["id"]):
            self.assertEqual(db.get_meta("marker"), "admin")
        self.assertTrue(auth.portfolio_path(alice["id"]).exists())
        self.assertNotEqual(auth.portfolio_path(admin["id"]), auth.portfolio_path(alice["id"]))
        auth.remove_portfolio_data(alice["id"])
        self.assertFalse(auth.portfolio_path(alice["id"]).exists())
        with self.assertRaises(ValueError):
            auth.remove_portfolio_data(admin["id"])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class AuthApiTest(TempDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._patches = [
            mock.patch.object(market, "maybe_start_refresh", lambda: None),
            mock.patch.object(
                market, "start_refresh",
                side_effect=lambda force=False: market.get_refresh_status(),
            ),
        ]
        for patch in self._patches:
            patch.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app_module.FolioHandler)
        self.server.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        for patch in reversed(self._patches):
            patch.stop()
        super().tearDown()

    # -- helpers --------------------------------------------------------
    def client(self):
        return urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            NoRedirect(),
        )

    def call(self, opener, method: str, path: str, body: dict | None = None,
             headers: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request_headers = dict(headers or {})
        if data is not None:
            request_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base + path, data=data, headers=request_headers, method=method,
        )
        try:
            with opener.open(request, timeout=15) as response:
                status = response.status
                payload = response.read()
                response_headers = response.headers
        except urllib.error.HTTPError as exc:
            status = exc.code
            payload = exc.read()
            response_headers = exc.headers
        try:
            parsed = json.loads(payload) if payload else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            parsed = payload.decode("utf-8", "replace")
        return status, parsed, response_headers

    def setup_admin(self, opener, name: str = "admin") -> dict:
        status, data, _ = self.call(
            opener, "POST", "/api/auth/setup",
            {"name": name, "password": ADMIN_PASSWORD},
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data["user"]["is_admin"])
        return data["user"]

    def login(self, opener, name: str, password: str):
        return self.call(opener, "POST", "/api/auth/login", {"name": name, "password": password})

    def create_user(self, opener, name: str, password: str = USER_PASSWORD,
                    is_admin: bool = False) -> dict:
        status, data, _ = self.call(
            opener, "POST", "/api/users/create",
            {"name": name, "password": password, "is_admin": is_admin},
        )
        self.assertEqual(status, 200, data)
        return data["user"]

    # -- tests ----------------------------------------------------------
    def test_protected_routes_and_first_run_setup(self) -> None:
        anonymous = self.client()
        status, _, headers = self.call(anonymous, "GET", "/")
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].startswith("/login.html?next="))

        for path in ("/account.html", "/stock.html", "/app.js", "/stock.js"):
            status, _, headers = self.call(anonymous, "GET", path)
            self.assertEqual(status, 302, path)
            self.assertIn("/login.html?next=", headers["Location"])

        status, data, _ = self.call(anonymous, "GET", "/api/state")
        self.assertEqual(status, 401)
        self.assertIn("Authentication required", data["error"])

        status, body, headers = self.call(anonymous, "GET", "/login.html")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn('id="loginForm"', body)
        status, body, _ = self.call(anonymous, "GET", "/styles.css")
        self.assertEqual(status, 200)
        self.assertIn(".auth-shell", body)

        status, data, _ = self.call(anonymous, "GET", "/api/auth/status")
        self.assertEqual((status, data["authenticated"], data["setup_required"]), (200, False, True))

        status, data, _ = self.call(
            anonymous, "POST", "/api/auth/setup", {"name": "admin", "password": "short"},
        )
        self.assertEqual(status, 400)
        self.assertIn("password", data["error"].lower())

        status, data, headers = self.call(
            anonymous, "POST", "/api/auth/setup",
            {"name": "admin", "password": ADMIN_PASSWORD},
        )
        self.assertEqual(status, 200, data)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn(f"{app_module.SESSION_COOKIE}=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Path=/", cookie)
        self.assertIn("Max-Age=", cookie)
        self.assertNotIn("Secure", cookie)

        status, data, _ = self.call(anonymous, "GET", "/api/auth/status")
        self.assertEqual((status, data["authenticated"], data["setup_required"]), (200, True, False))
        status, data, _ = self.call(anonymous, "GET", "/api/account")
        self.assertEqual(status, 200)
        self.assertEqual(data["name"], "admin")
        self.assertTrue(data["is_admin"])
        status, body, _ = self.call(anonymous, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("app.js", body)
        status, body, _ = self.call(anonymous, "GET", "/account.html")
        self.assertEqual(status, 200)
        self.assertIn('id="usersSection"', body)

        status, data, _ = self.call(
            self.client(), "POST", "/api/auth/setup",
            {"name": "other", "password": ADMIN_PASSWORD},
        )
        self.assertEqual(status, 400)
        self.assertIn("already complete", data["error"].lower())

    def test_login_logout_lockout_and_admin_unlock(self) -> None:
        admin = self.client()
        self.setup_admin(admin)
        alice = self.create_user(admin, "alice")
        alice_client = self.client()

        for _ in range(5):
            status, data, _ = self.login(alice_client, "alice", "wrong-long-password")
            self.assertEqual(status, 401)
            self.assertIn("Invalid username or password", data["error"])
        status, _, _ = self.login(alice_client, "alice", USER_PASSWORD)
        self.assertEqual(status, 401)

        status, data, _ = self.call(admin, "GET", "/api/users")
        self.assertEqual(status, 200)
        alice_row = next(user for user in data["users"] if user["id"] == alice["id"])
        self.assertTrue(alice_row["locked"])

        status, data, _ = self.call(
            admin, "POST", "/api/users/unlock", {"user_id": alice["id"]},
        )
        self.assertEqual(status, 200)
        self.assertFalse(data["user"]["locked"])

        status, data, headers = self.login(alice_client, "alice", USER_PASSWORD)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["user"]["name"], "alice")
        self.assertIn("HttpOnly", headers.get("Set-Cookie", ""))
        status, _, _ = self.call(alice_client, "GET", "/api/state")
        self.assertEqual(status, 200)

        status, data, headers = self.call(alice_client, "POST", "/api/auth/logout", {})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertIn("Max-Age=0", headers.get("Set-Cookie", ""))
        status, _, _ = self.call(alice_client, "GET", "/api/state")
        self.assertEqual(status, 401)

        # HTTPS reverse proxies get a Secure session cookie.
        proxy_client = self.client()
        status, _, headers = self.call(
            proxy_client, "POST", "/api/auth/login",
            {"name": "alice", "password": USER_PASSWORD},
            headers={"X-Forwarded-Proto": "https"},
        )
        self.assertEqual(status, 200)
        self.assertIn("Secure", headers.get("Set-Cookie", ""))

    def test_admin_user_management_and_password_changes(self) -> None:
        admin = self.client()
        admin_user = self.setup_admin(admin)
        alice = self.create_user(admin, "alice")
        alice_client = self.client()
        self.assertEqual(self.login(alice_client, "alice", USER_PASSWORD)[0], 200)
        self.assertFalse(alice["is_admin"])

        status, data, _ = self.call(alice_client, "GET", "/api/users")
        self.assertEqual(status, 403)
        self.assertIn("Administrator", data["error"])
        status, data, _ = self.call(
            alice_client, "POST", "/api/users/create",
            {"name": "mallory", "password": USER_PASSWORD},
        )
        self.assertEqual(status, 403)

        status, data, _ = self.call(
            admin, "POST", "/api/users/reset-password",
            {"user_id": alice["id"], "password": "reset-alice-password"},
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(self.call(alice_client, "GET", "/api/account")[0], 401)
        self.assertEqual(self.login(self.client(), "alice", USER_PASSWORD)[0], 401)
        alice_client = self.client()
        self.assertEqual(self.login(alice_client, "alice", "reset-alice-password")[0], 200)

        status, data, _ = self.call(
            admin, "POST", "/api/users/disable", {"user_id": alice["id"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["user"]["disabled"])
        self.assertEqual(self.call(alice_client, "GET", "/api/account")[0], 401)
        self.assertEqual(self.login(self.client(), "alice", "reset-alice-password")[0], 401)

        status, data, _ = self.call(
            admin, "POST", "/api/users/enable", {"user_id": alice["id"]},
        )
        self.assertEqual(status, 200)
        self.assertFalse(data["user"]["disabled"])
        alice_client = self.client()
        self.assertEqual(self.login(alice_client, "alice", "reset-alice-password")[0], 200)

        status, data, headers = self.call(
            alice_client, "POST", "/api/account/password",
            {
                "current_password": "reset-alice-password",
                "new_password": "final-alice-password",
                "confirm": "final-alice-password",
            },
        )
        self.assertEqual(status, 200, data)
        self.assertIn("Max-Age=0", headers.get("Set-Cookie", ""))
        self.assertEqual(self.call(alice_client, "GET", "/api/account")[0], 401)
        self.assertEqual(self.login(self.client(), "alice", "reset-alice-password")[0], 401)
        self.assertEqual(self.login(self.client(), "alice", "final-alice-password")[0], 200)

        status, data, _ = self.call(
            admin, "POST", "/api/users/disable", {"user_id": admin_user["id"]},
        )
        self.assertEqual(status, 400)
        self.assertIn("own account", data["error"])
        status, data, _ = self.call(
            admin, "POST", "/api/users/delete", {"user_id": admin_user["id"]},
        )
        self.assertEqual(status, 400)

        status, data, _ = self.call(
            admin, "POST", "/api/users/delete", {"user_id": alice["id"]},
        )
        self.assertEqual(status, 200, data)
        self.assertFalse(auth.portfolio_path(alice["id"]).exists())
        self.assertEqual(self.login(self.client(), "alice", "final-alice-password")[0], 401)

    def test_env_bootstrap_admin_must_change_password_before_access(self) -> None:
        with mock.patch.dict(os.environ, {"FOLIO_ADMIN_PASSWORD": ADMIN_PASSWORD}):
            created = auth.bootstrap_admin_from_env()
        self.assertTrue(created["must_change_password"])

        client = self.client()
        status, data, headers = self.login(client, "admin", ADMIN_PASSWORD)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["user"]["must_change_password"])
        self.assertIn("HttpOnly", headers.get("Set-Cookie", ""))

        status, _, headers = self.call(client, "GET", "/")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/account.html?must_change=1")
        status, _, headers = self.call(client, "GET", "/stock.html")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/account.html?must_change=1")
        status, _, headers = self.call(client, "GET", "/login.html")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/account.html?must_change=1")

        status, body, _ = self.call(client, "GET", "/account.html")
        self.assertEqual(status, 200)
        self.assertIn('id="passwordForm"', body)
        status, data, _ = self.call(client, "GET", "/api/account")
        self.assertEqual(status, 200)
        self.assertTrue(data["must_change_password"])
        status, data, _ = self.call(client, "GET", "/api/state")
        self.assertEqual(status, 403)
        self.assertEqual(data["error"], "Password change required.")
        status, data, _ = self.call(client, "GET", "/api/users")
        self.assertEqual(status, 403)
        self.assertEqual(data["error"], "Password change required.")
        status, data, _ = self.call(client, "POST", "/api/import/preview", {"csv": "x"})
        self.assertEqual(status, 403)
        self.assertEqual(data["error"], "Password change required.")

        status, data, _ = self.call(client, "POST", "/api/account/password", {
            "current_password": "wrong-password-123",
            "new_password": "brand-new-admin-password",
            "confirm": "brand-new-admin-password",
        })
        self.assertEqual(status, 400)
        self.assertIn("Current password", data["error"])
        status, data, _ = self.call(client, "GET", "/api/state")
        self.assertEqual(status, 403)

        status, data, _ = self.call(client, "POST", "/api/account/password", {
            "current_password": ADMIN_PASSWORD,
            "new_password": ADMIN_PASSWORD,
            "confirm": ADMIN_PASSWORD,
        })
        self.assertEqual(status, 400)
        self.assertIn("differ", data["error"])
        status, data, _ = self.call(client, "GET", "/api/state")
        self.assertEqual(status, 403)

        status, data, headers = self.call(client, "POST", "/api/account/password", {
            "current_password": ADMIN_PASSWORD,
            "new_password": "brand-new-admin-password",
            "confirm": "brand-new-admin-password",
        })
        self.assertEqual(status, 200, data)
        self.assertIn("Max-Age=0", headers.get("Set-Cookie", ""))
        self.assertEqual(self.call(client, "GET", "/api/account")[0], 401)
        self.assertEqual(self.login(self.client(), "admin", ADMIN_PASSWORD)[0], 401)

        fresh = self.client()
        status, data, _ = self.login(fresh, "admin", "brand-new-admin-password")
        self.assertEqual(status, 200, data)
        self.assertFalse(data["user"]["must_change_password"])
        status, _, _ = self.call(fresh, "GET", "/api/state")
        self.assertEqual(status, 200)
        body = self.call(fresh, "GET", "/account.html")[1]
        self.assertIn('id="passwordForm"', body)

    def test_each_user_has_an_isolated_portfolio_database(self) -> None:
        admin = self.client()
        self.setup_admin(admin)
        bob = self.create_user(admin, "bob")
        bob_client = self.client()
        self.assertEqual(self.login(bob_client, "bob", USER_PASSWORD)[0], 200)

        status, report, _ = self.call(
            admin, "POST", "/api/import",
            {"csv": make_csv(sample_rows()), "filename": "sample.csv", "replace": False},
        )
        self.assertEqual(status, 200, report)
        self.assertGreater(report["imported"], 0)

        status, admin_summary, _ = self.call(admin, "GET", "/api/summary")
        self.assertEqual(status, 200)
        self.assertFalse(admin_summary["empty"])
        status, admin_tx, _ = self.call(admin, "GET", "/api/transactions")
        self.assertEqual(status, 200)
        self.assertEqual(admin_tx["total"], len(sample_rows()))

        status, bob_summary, _ = self.call(bob_client, "GET", "/api/summary")
        self.assertEqual(status, 200)
        self.assertTrue(bob_summary["empty"])
        status, bob_tx, _ = self.call(bob_client, "GET", "/api/transactions")
        self.assertEqual(status, 200)
        self.assertEqual(bob_tx["total"], 0)

        with auth.user_context(bob["id"]):
            self.assertEqual(db.count_transactions(), 0)
        with auth.user_context(1):
            self.assertEqual(db.count_transactions(), len(sample_rows()))

        # A cached model for one user must not leak to another.
        status, bob_summary_again, _ = self.call(bob_client, "GET", "/api/summary")
        self.assertEqual(status, 200)
        self.assertTrue(bob_summary_again["empty"])
        status, admin_summary_again, _ = self.call(admin, "GET", "/api/summary")
        self.assertEqual(status, 200)
        self.assertFalse(admin_summary_again["empty"])

        # Manual entries stay in the owning user's database.
        status, manual, _ = self.call(bob_client, "POST", "/api/transactions", {
            "type": "Buy", "ticker": "AAPL", "shares": 1, "price": 100,
        })
        self.assertEqual(status, 200, manual)
        self.assertEqual(manual["imported"], 1)
        status, bob_tx, _ = self.call(bob_client, "GET", "/api/transactions")
        self.assertEqual((status, bob_tx["total"]), (200, 1))
        status, admin_tx_again, _ = self.call(admin, "GET", "/api/transactions")
        self.assertEqual(admin_tx_again["total"], len(sample_rows()))


if __name__ == "__main__":
    unittest.main()
