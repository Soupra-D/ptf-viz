"""Friendship requests, acceptance and friend portfolio comparison tests."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from unittest import mock

try:
    from .support import TempDbTestCase, reset_caches
except ImportError:  # pragma: no cover
    from support import TempDbTestCase, reset_caches

import app as app_module
from portfolio import analytics, auth, market

ADMIN_PASSWORD = "correct-horse-battery"
USER_PASSWORD = "alice-long-password"
TODAY = date.today()


def day(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()


def seed_portfolio(case: TempDbTestCase, symbol: str, prices: list[tuple[str, float]]) -> None:
    case.add_rows([
        {
            "date": day(60), "account_type": "DEFAULT", "category": "CASH",
            "type": "CUSTOMER_INPAYMENT", "name": "Deposit", "amount": 1500,
            "currency": "EUR", "transaction_id": "DEP-" + symbol,
        },
        {
            "date": day(60), "account_type": "DEFAULT", "category": "TRADING",
            "type": "BUY", "asset_class": "STOCK", "name": "Stock " + symbol,
            "symbol": symbol, "shares": 10, "price": 100, "amount": -1000,
            "currency": "EUR", "transaction_id": "BUY-" + symbol,
        },
    ])
    case.seed_market(symbol, prices)


class FriendshipAuthTest(TempDbTestCase):
    def test_friend_request_accept_decline_and_remove(self) -> None:
        admin = auth.create("admin", ADMIN_PASSWORD, admin=True)
        alice = auth.create("alice", USER_PASSWORD)
        bob = auth.create("bob", USER_PASSWORD)

        summary = auth.friends_summary(admin["id"])
        self.assertEqual(summary["friends"], [])
        self.assertEqual([u["relationship"] for u in summary["users"]], ["none", "none"])

        with self.assertRaises(ValueError):
            auth.request_friend(admin["id"], admin["id"])
        with self.assertRaises(ValueError):
            auth.request_friend(admin["id"], 9999)

        result = auth.request_friend(admin["id"], alice["id"])
        self.assertEqual(result["status"], "pending")
        self.assertEqual([f["name"] for f in result["outgoing"]], ["alice"])
        alice_summary = auth.friends_summary(alice["id"])
        self.assertEqual([f["name"] for f in alice_summary["incoming"]], ["admin"])

        with self.assertRaises(ValueError):
            auth.request_friend(admin["id"], alice["id"])
        with self.assertRaises(ValueError):
            auth.accept_friend(bob["id"], admin["id"])

        accepted = auth.accept_friend(alice["id"], admin["id"])
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual([f["name"] for f in accepted["friends"]], ["admin"])
        self.assertTrue(auth.are_friends(admin["id"], alice["id"]))
        self.assertTrue(auth.are_friends(alice["id"], admin["id"]))

        # A reciprocal request accepts automatically.
        auth.request_friend(alice["id"], bob["id"])
        reciprocal = auth.request_friend(bob["id"], alice["id"])
        self.assertEqual(reciprocal["status"], "accepted")
        self.assertTrue(auth.are_friends(alice["id"], bob["id"]))

        # Decline deletes only the pending request.
        auth.request_friend(bob["id"], admin["id"])
        declined = auth.decline_friend(admin["id"], bob["id"])
        self.assertEqual(declined["status"], "declined")
        self.assertFalse(auth.are_friends(admin["id"], bob["id"]))

        removed = auth.remove_friend(admin["id"], alice["id"])
        self.assertEqual(removed["status"], "removed")
        self.assertFalse(auth.are_friends(admin["id"], alice["id"]))


class FriendsApiTest(TempDbTestCase):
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

        self.admin = auth.create("admin", ADMIN_PASSWORD, admin=True)
        self.alice = auth.create("alice", USER_PASSWORD)
        self.admin_cookie = "folio_session=" + auth.login("admin", ADMIN_PASSWORD)
        self.alice_cookie = "folio_session=" + auth.login("alice", USER_PASSWORD)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        for patch in reversed(self._patches):
            patch.stop()
        super().tearDown()

    def call(self, method: str, path: str, body: dict | None = None, cookie: str | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if cookie:
            headers["Cookie"] = cookie
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_friends_list_and_request_flow(self) -> None:
        status, data = self.call("GET", "/api/friends", cookie=self.admin_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["friends"], [])
        self.assertEqual([u["name"] for u in data["users"]], ["alice"])
        self.assertEqual(data["users"][0]["relationship"], "none")

        status, data = self.call(
            "POST", "/api/friends/request", {"user_id": self.alice["id"]},
            cookie=self.admin_cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "pending")

        status, data = self.call("GET", "/api/friends", cookie=self.alice_cookie)
        self.assertEqual(status, 200)
        self.assertEqual([u["name"] for u in data["incoming"]], ["admin"])

        # Compare is refused before the request is accepted.
        status, data = self.call(
            "GET", f"/api/friends/compare?friend_id={self.alice['id']}",
            cookie=self.admin_cookie,
        )
        self.assertEqual(status, 403)
        self.assertIn("accepted friends", data["error"])

        status, data = self.call(
            "POST", "/api/friends/accept", {"user_id": self.admin["id"]},
            cookie=self.alice_cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "accepted")
        self.assertEqual([f["name"] for f in data["friends"]], ["admin"])

        status, data = self.call(
            "POST", "/api/friends/decline", {"user_id": self.alice["id"]},
            cookie=self.admin_cookie,
        )
        # No pending incoming request for admin: decline rejects cleanly.
        self.assertEqual(status, 400)

    def test_compare_portfolios_and_scopes(self) -> None:
        with auth.user_context(self.admin["id"]):
            seed_portfolio(self, "SYM", [
                (day(60), 100.0), (day(30), 110.0), (day(0), 120.0),
            ])
        with auth.user_context(self.alice["id"]):
            seed_portfolio(self, "ALICE", [
                (day(60), 100.0), (day(30), 105.0), (day(0), 115.0),
            ])
        reset_caches()

        self.call("POST", "/api/friends/request", {"user_id": self.alice["id"]}, cookie=self.admin_cookie)
        self.call("POST", "/api/friends/accept", {"user_id": self.admin["id"]}, cookie=self.alice_cookie)

        # A comparison must be requested first.
        status, data = self.call(
            "GET", f"/api/friends/compare?friend_id={self.alice['id']}", cookie=self.admin_cookie,
        )
        self.assertEqual(status, 403)

        status, data = self.call(
            "POST", "/api/friends/compare/request", {"user_id": self.alice["id"]},
            cookie=self.admin_cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "pending")
        status, data = self.call("GET", "/api/friends", cookie=self.alice_cookie)
        self.assertEqual([r["name"] for r in data["compare_incoming"]], ["admin"])

        # Cannot compare while the request is still pending.
        status, data = self.call(
            "GET", f"/api/friends/compare?friend_id={self.alice['id']}", cookie=self.admin_cookie,
        )
        self.assertEqual(status, 403)

        status, data = self.call(
            "POST", "/api/friends/compare/accept", {"user_id": self.admin["id"]},
            cookie=self.alice_cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "accepted")
        self.assertGreater(data["expires_at"], 0)

        status, data = self.call(
            "GET",
            f"/api/friends/compare?friend_id={self.alice['id']}&period=ALL&scope=cto&friend_scope=cto",
            cookie=self.admin_cookie,
        )
        self.assertEqual(status, 200, data)
        self.assertIn("expires_at", data)
        expires_at = data["expires_at"]
        self.assertFalse(data["empty"])
        self.assertEqual(data["friend"]["name"], "alice")
        self.assertEqual(data["scope_label"], "CTO")
        self.assertEqual(data["friend_scope_label"], "CTO")
        self.assertTrue(data["series"]["dates"])
        self.assertEqual(len(data["series"]["own"]), len(data["series"]["friend"]))
        self.assertIn("ALL", data["periods"])
        self.assertIsNotNone(data["periods"]["ALL"]["own"])
        self.assertIsNotNone(data["periods"]["ALL"]["friend"])
        self.assertTrue(data["annual_returns"])
        self.assertIn("own", data["stats"])

        # Multi-bucket combinations and the reverse direction work too.
        status, data = self.call(
            "GET",
            f"/api/friends/compare?friend_id={self.admin['id']}&period=1Y&scope=cto,pea",
            cookie=self.alice_cookie,
        )
        self.assertEqual(status, 200, data)
        self.assertFalse(data["empty"])
        self.assertEqual(data["scopes"], ["cto", "pea"])

        status, data = self.call(
            "GET",
            f"/api/friends/compare?friend_id={self.alice['id']}&scope=nope",
            cookie=self.admin_cookie,
        )
        self.assertEqual(status, 400)
        self.assertIn("Unknown portfolio scope", data["error"])

        # Access expires after the 15-minute window.
        with mock.patch.object(auth.time, "time", return_value=expires_at + 1):
            status, data = self.call(
                "GET", f"/api/friends/compare?friend_id={self.alice['id']}&scope=cto",
                cookie=self.admin_cookie,
            )
            self.assertEqual(status, 403)
            # The pair can request access again after expiry.
            status, data = self.call(
                "POST", "/api/friends/compare/request", {"user_id": self.alice["id"]},
                cookie=self.admin_cookie,
            )
            self.assertEqual(status, 200)

        # Removing the friendship revokes access.
        status, data = self.call(
            "POST", "/api/friends/remove", {"user_id": self.alice["id"]},
            cookie=self.admin_cookie,
        )
        self.assertEqual(status, 200)
        status, data = self.call(
            "GET", f"/api/friends/compare?friend_id={self.alice['id']}",
            cookie=self.admin_cookie,
        )
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
