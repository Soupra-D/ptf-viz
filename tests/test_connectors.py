"""Bank connector flow tests with the sidecar HTTP boundary mocked."""

from __future__ import annotations

import io
import unittest
import urllib.error
from datetime import date, timedelta
from unittest import mock

try:
    from .support import TempDbTestCase
except ImportError:  # pragma: no cover
    from support import TempDbTestCase

from portfolio import analytics, connectors, db, importer


TR_CSV = """datetime,date,account_type,category,type,asset_class,name,symbol,shares,price,amount,fee,tax,currency,description,transaction_id
2026-01-02T10:00:00Z,2026-01-02,DEFAULT,CASH,CUSTOMER_INPAYMENT,,Deposit,,0,0,1000,0,0,EUR,Deposit,TR-DEP
2026-01-03T10:00:00Z,2026-01-03,DEFAULT,TRADING,BUY,STOCK,Stock,SYM,5,100,-500,0,0,EUR,Buy,SYM,TR-BUY
2026-01-04T10:00:00Z,2026-01-04,DEFAULT,TRADING,BUY,CRYPTO,Bitcoin,BTC,0.01,20000,-200,0,0,EUR,Buy BTC,TR-BTC
"""


class ConnectorFlowTest(TempDbTestCase):
    def test_legacy_bank_secret_migration_and_removal(self) -> None:
        row = db.create_connection("trade_republic", "TR")
        with db.db() as conn:
            conn.execute("UPDATE bank_connections SET auth_json=? WHERE id=?",
                         ('{"sessionState":"legacy-bank-token"}', row["id"]))
        db.init()
        self.assertEqual(db.get_connection(row["id"])["auth"]["sessionState"], "legacy-bank-token")
        with db.db() as conn:
            self.assertNotIn("legacy-bank-token", conn.execute("SELECT auth_json FROM bank_connections").fetchone()[0])
        self.assertEqual(db.current_path().stat().st_mode & 0o777, 0o600)
        self.assertEqual(db.vault_path(db.current_path()).stat().st_mode & 0o777, 0o600)
        db.delete_connection(row["id"])
        with db.db() as conn:
            db.attach_vault(conn)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM vault.sessions").fetchone()[0], 0)

    def test_bulk_erase_retains_profile_until_sidecar_confirms(self) -> None:
        row = db.create_connection("revolut", "Rev")
        db.update_connection(row["id"], auth={"member_id": "123"})
        with mock.patch.object(connectors, "_request", side_effect=connectors.ConnectorError("offline")):
            with self.assertRaises(connectors.ConnectorError):
                db.delete_all_data()
        self.assertTrue((connectors._cleanup_directory() / "123").exists())
        self.assertIsNotNone(db.get_connection(row["id"]))
        with mock.patch.object(connectors, "_request", return_value={"cleared": True}):
            db.delete_all_data()
        self.assertFalse((connectors._cleanup_directory() / "123").exists())
        self.assertIsNone(db.get_connection(row["id"]))

    def test_credit_agricole_keypad_login_and_sync(self) -> None:
        calls: list[tuple[str, str, object]] = []

        def sidecar(provider, method, path, payload=None, *, raw=False, timeout=30):
            calls.append((provider, method, path))
            if path == "/banks":
                return [{"identifier": "12345678", "structureId": "ca-nord", "name": "CA Nord"}]
            if path == "/initiate":
                self.assertEqual(payload, {"customerId": "12345678", "structureId": "ca-nord"})
                return {
                    "processId": "p1",
                    "keypad": {"keys": ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"], "columns": 4},
                    "expiresInSeconds": 120,
                }
            if path == "/keypad":
                self.assertEqual(payload["positions"], [0, 1, 2, 3, 4, 5])
                return {"processId": "p1", "status": "AUTHENTICATED"}
            if path == "/complete":
                return {"sessionState": "state-1"}
            if path == "/accounts":
                self.assertIn(payload.get("sessionState"), {"state-1", "state-2"})
                return {
                    "accounts": [
                        {"externalId": "n1", "name": "Compte courant", "kind": "CURRENT_ACCOUNT",
                         "family": "COMPTES", "balance": "1200.50", "currency": "EUR"},
                        {"externalId": "n2", "name": "PEA", "kind": "PEA",
                         "family": "PLACEMENTS", "balance": "3000", "currency": "EUR"},
                        {"externalId": "n3", "name": "Compte titres", "kind": "COMPTE_TITRES",
                         "family": "PLACEMENTS", "balance": "4500", "currency": "EUR"},
                    ],
                    "unsupported": [],
                    "actionRequired": None,
                    "listingComplete": True,
                    "completeFamilies": ["COMPTES", "EPARGNE", "PLACEMENTS"],
                    "sessionState": "state-2",
                }
            raise AssertionError(f"unexpected {provider} {method} {path}")

        with mock.patch.object(connectors, "_request", side_effect=sidecar):
            self.assertEqual(connectors.credit_agricole_banks()[0]["name"], "CA Nord")
            started = connectors.start_auth("credit-agricole", {
                "label": "My CA", "customer_id": "12345678", "structure_id": "ca-nord",
            })
            connection_id = started["connection"]["id"]
            self.assertEqual(started["connection"]["status"], "pending")
            self.assertEqual(started["keypad"]["columns"], 4)

            keypad = connectors.submit_keypad(connection_id, {"positions": [0, 1, 2, 3, 4, 5]})
            self.assertEqual(keypad["status"], "AUTHENTICATED")
            done = connectors.complete_auth(connection_id, {})
            self.assertTrue(done["completed"])
            connection = done["connection"]
            self.assertEqual(connection["status"], "connected")
            self.assertEqual(connection["accounts_count"], 3)
            self.assertEqual(done["sync"]["accounts_count"], 3)
            self.assertNotIn("sessionState", connection)
            self.assertEqual(connection["auth_status"], None)

            # Subsequent sync uses the refreshed session state from /accounts.
            response = connectors.sync_connection(connection_id)
            self.assertEqual(response["sync"]["accounts_count"], 3)
            self.assertIn(("credit_agricole", "POST", "/accounts"), calls[-1:])

        summary = connectors.bank_summary()
        stats = summary["connections"][0]["stats"]
        self.assertAlmostEqual(stats["cash"], 1200.5)
        self.assertAlmostEqual(stats["cto"], 4500.0)
        self.assertAlmostEqual(stats["pea"], 3000.0)
        self.assertAlmostEqual(summary["all_totals"]["total"], 8700.5)

    def test_credit_agricole_second_factor_and_expired_sync(self) -> None:
        responses = [
            {"processId": "p2", "keypad": {"keys": list("0123456789"), "columns": 4}},
            {"processId": "p2", "status": "AUTHENTICATED"},
            {"processId": "p2", "status": "CODE_REQUIRED"},
            {"sessionState": "state-a"},
        ]
        with mock.patch.object(connectors, "_request", side_effect=lambda *a, **k: responses.pop(0)):
            started = connectors.start_auth("credit_agricole", {
                "customer_id": "12345678", "structure_id": "ca-nord",
            })
            cid = started["connection"]["id"]
            connectors.submit_keypad(cid, {"positions": [0] * 6})
            waiting = connectors.complete_auth(cid, {})
            self.assertFalse(waiting["completed"])
            self.assertEqual(waiting["status"], "CODE_REQUIRED")
            self.assertEqual(waiting["connection"]["auth_status"], "CODE_REQUIRED")

        with mock.patch.object(
            connectors, "_request",
            side_effect=lambda *a, **k: (_ for _ in ()).throw(
                connectors.ConnectorError("expired", 400, code="SESSION_EXPIRED")
            ),
        ):
            row = db.get_connection(cid)
            with self.assertRaises(connectors.ConnectorError):
                connectors._sync_credit_agricole(row, "state-a")
        self.assertEqual(db.get_connection(cid)["status"], "expired")

    def test_revolut_remote_login_and_parent_balance_dedup(self) -> None:
        def sidecar(provider, method, path, payload=None, *, raw=False, timeout=30):
            if path == "/remote/start":
                self.assertRegex(payload["profileKey"], r"^member-[1-9][0-9]+$")
                return {"processId": "remote-process", "status": "WAITING_LOGIN"}
            if path == "/remote/status/remote-process":
                return {"status": "DONE"}
            if path == "/sync":
                self.assertEqual(payload, {"memberId": member_id})
                return {
                    "accounts": [
                        {"externalId": "wallet-1", "name": "Revolut", "type": "CHECKING",
                         "balance": 1400, "currency": "EUR", "parentExternalId": None,
                         "transactions": []},
                        {"externalId": "pocket-1", "name": "Revolut EUR", "type": "CHECKING",
                         "balance": 1000, "currency": "EUR", "parentExternalId": "wallet-1",
                         "transactions": [{"externalId": "tx1", "date": "2026-01-01",
                                            "description": "Coffee", "amount": -4,
                                            "currency": "EUR"}]},
                        {"externalId": "vault-1", "name": "Vault", "type": "SAVINGS",
                         "balance": 400, "currency": "EUR", "parentExternalId": "wallet-1",
                         "transactions": []},
                    ],
                }
            raise AssertionError(f"unexpected {method} {path}")

        with mock.patch.object(connectors, "_request", side_effect=sidecar):
            started = connectors.start_auth("revolut", {"label": "Rev"})
            cid = started["connection"]["id"]
            member_id = db.get_connection(cid)["auth"]["member_id"]
            self.assertEqual(started["profile_key"], f"member-{member_id}")
            with db.using_path(db.current_path().with_name("second-user.db")):
                db.init()
                other = connectors.start_auth("revolut", {})
                self.assertEqual(other["connection"]["id"], cid)
                self.assertNotEqual(other["profile_key"], started["profile_key"])
            self.assertEqual(connectors.remote_ws_target("remote-process")["path"], "/remote/view/remote-process")
            polled = connectors.poll_connection(cid)
            self.assertTrue(polled["completed"])
            self.assertEqual(polled["sync"]["accounts_count"], 3)
            self.assertEqual(polled["connection"]["status"], "connected")

        summary = connectors.bank_summary()
        connection = next(row for row in summary["connections"] if row["provider"] == "revolut")
        # Child pockets/vaults are excluded when their parent is present.
        self.assertAlmostEqual(connection["stats"]["cash"], 1400.0)
        self.assertAlmostEqual(summary["all_totals"]["cash"], 1400.0)

    def test_trade_republic_login_sync_and_attribution_isolation(self) -> None:
        def sidecar(provider, method, path, payload=None, *, raw=False, timeout=30):
            if path == "/initiate":
                self.assertEqual(payload["phoneNumber"], "+33600000000")
                self.assertEqual(payload["pin"], "1234")
                return {"processId": "tr-1", "flow": "confirmInApp", "countdownInSeconds": 120}
            if path == "/complete":
                self.assertEqual(payload, {"processId": "tr-1"})
                return {"sessionState": "tr-state"}
            if path == "/transactions":
                self.assertEqual(payload["from"], (date.today() - timedelta(days=1830)).isoformat())
                self.assertEqual(payload["to"], date.today().isoformat())
                return TR_CSV.encode("utf-8")
            raise AssertionError(f"unexpected {provider} {method} {path}")

        with mock.patch.object(connectors, "_request", side_effect=sidecar), \
             mock.patch.object(connectors, "TR_MAX_DAYS", 1830):
            started = connectors.start_auth("trade_republic", {
                "label": "TR", "phone_number": "+33600000000", "pin": "1234",
            })
            cid = started["connection"]["id"]
            self.assertEqual(started["flow"], "confirmInApp")
            done = connectors.complete_auth(cid, {})
            self.assertTrue(done["completed"])
            self.assertEqual(done["sync"]["from"], (date.today() - timedelta(days=1830)).isoformat())
            self.assertEqual(done["sync"]["to"], date.today().isoformat())
            self.assertEqual(done["sync"]["imported"], 3)
            summary_after = connectors.bank_summary()
            self.assertEqual(
                next(row for row in summary_after["connections"] if row["id"] == cid)["transaction_count"], 3
            )

        # A CSV import of the same rows and a second bank connection stay isolated.
        importer.import_text(TR_CSV, filename="manual.csv")
        second = db.create_connection("trade_republic", "TR 2", status="connected")
        db.update_connection(second["id"], auth={"sessionState": "tr-state-2"})
        with mock.patch.object(connectors, "_request", side_effect=sidecar):
            second_sync = connectors.sync_connection(second["id"])
        self.assertEqual(second_sync["sync"]["imported"], 3)

        txs = db.all_transactions()
        self.assertEqual(sum(1 for tx in txs if tx["connection_id"] == cid), 3)
        self.assertEqual(sum(1 for tx in txs if tx["connection_id"] == second["id"]), 3)
        self.assertEqual(sum(1 for tx in txs if tx["connection_id"] is None and tx["source"] == "csv"), 3)
        self.assertTrue(all(tx["source"] == "trade_republic" for tx in txs if tx["connection_id"] == cid))

        summary = connectors.bank_summary()
        connection = next(row for row in summary["connections"] if row["id"] == cid)
        self.assertAlmostEqual(connection["stats"]["cash"], 300.0)
        self.assertAlmostEqual(connection["stats"]["cto"], 500.0)
        self.assertAlmostEqual(connection["stats"]["btc"], 200.0)
        self.assertAlmostEqual(summary["local"]["stats"]["cash"], 300.0)

        overview = analytics.summary()
        self.assertFalse(overview["empty"])
        self.assertAlmostEqual(overview["accounts"]["cash"], 900.0)
        self.assertAlmostEqual(overview["accounts"]["cto"], 1500.0)
        self.assertAlmostEqual(overview["accounts"]["btc"], 600.0)

        # Disconnecting removes the bank's attributed transactions only.
        connectors.disconnect_connection(cid)
        remaining = db.all_transactions()
        self.assertEqual(len(remaining), 6)
        self.assertTrue(all(tx["connection_id"] != cid for tx in remaining))


    def test_editing_bank_attributed_holding_preserves_attribution(self) -> None:
        connection = db.create_connection("trade_republic", "TR", status="connected")
        cid = connection["id"]
        importer.import_text(TR_CSV, filename="tr.csv", connection_id=cid, source="trade_republic")
        original = next(
            tx for tx in db.all_transactions()
            if tx["connection_id"] == cid and tx["symbol"] == "SYM"
        )
        self.assertTrue(original["dedup_key"].startswith(f"conn:{cid}:"))
        edited = importer.save_holding_transaction({
            "id": original["id"],
            "bucket": "CTO", "symbol": "SYM", "date": original["date"],
            "type": "BUY", "shares": 6, "price": 100,
        })
        saved = edited["transaction"]
        self.assertEqual(saved["connection_id"], cid)
        self.assertEqual(saved["source"], "trade_republic")
        self.assertEqual(saved["dedup_key"], original["dedup_key"])
        self.assertEqual(db.get_transaction(original["id"])["connection_id"], cid)

    def test_revolut_cancel_cleans_sidecar_attempt_and_profile(self) -> None:
        calls: list[tuple[str, str, object]] = []

        def sidecar(provider, method, path, payload=None, **kwargs):
            calls.append((method, path, payload))
            if path == "/remote/start":
                return {"processId": "remote-1", "status": "WAITING_LOGIN"}
            if path.startswith("/remote/cancel/"):
                return {"cancelled": True}
            if path == "/remote/forget":
                return {}
            if path.startswith("/session/"):
                return {"cleared": True}
            raise AssertionError(f"unexpected {method} {path}")

        with mock.patch.object(connectors, "_request", side_effect=sidecar):
            started = connectors.start_auth("revolut", {"label": "Rev cancel"})
            cid = started["connection"]["id"]
            result = connectors.cancel_pending(cid)
        self.assertTrue(result["ok"])
        self.assertIsNone(db.get_connection(cid))
        self.assertIn(("POST", "/remote/cancel/remote-1", None), calls)
        profile_key = started["profile_key"]
        self.assertIn(("POST", "/remote/forget", {"profileKey": profile_key}), calls)
        self.assertIn(("DELETE", "/session/" + profile_key.removeprefix("member-"), None), calls)

    def test_revolut_poll_missing_attempt_marks_connection_error(self) -> None:
        with mock.patch.object(
            connectors, "_request",
            side_effect=[{"processId": "remote-gone", "status": "WAITING_LOGIN"}],
        ):
            started = connectors.start_auth("revolut", {})
            cid = started["connection"]["id"]
        with mock.patch.object(
            connectors, "_request",
            side_effect=connectors.ConnectorError("Remote login session was not found.", 400, code="NOT_FOUND"),
        ):
            result = connectors.poll_connection(cid)
        self.assertEqual(result["error"], connectors._ERROR_MESSAGES["AUTH_ATTEMPT_EXPIRED"])
        row = db.get_connection(cid)
        self.assertEqual(row["status"], "error")
        self.assertIsNone(row["process_id"])

    def test_sidecar_http_error_mapping(self) -> None:
        url = "http://127.0.0.1:8001/keypad"
        invalid_otp = urllib.error.HTTPError(
            url, 422, "Unprocessable", {}, io.BytesIO(b'{"detail":"INVALID_OTP"}'),
        )
        with mock.patch.object(connectors.urllib.request, "urlopen", side_effect=invalid_otp):
            with self.assertRaises(connectors.ConnectorError) as caught:
                connectors._request("credit_agricole", "POST", "/keypad", {})
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(caught.exception.code, "INVALID_OTP")
        self.assertEqual(str(caught.exception), connectors._ERROR_MESSAGES["INVALID_OTP"])

        unauthorized = urllib.error.HTTPError(
            url, 401, "Unauthorized", {}, io.BytesIO(b'{"detail":"UNAUTHORIZED"}'),
        )
        with mock.patch.object(connectors.urllib.request, "urlopen", side_effect=unauthorized):
            with self.assertRaises(connectors.ConnectorError) as caught:
                connectors._request("credit_agricole", "GET", "/banks")
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.code, "UNAUTHORIZED")
        self.assertIn("sidecar rejected the API key", str(caught.exception))

        with mock.patch.object(
            connectors.urllib.request, "urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            with self.assertRaises(connectors.ConnectorError) as caught:
                connectors._request("revolut", "GET", "/remote/status/x")
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.code, "SIDECAR_UNREACHABLE")
        self.assertIn("127.0.0.1:8002", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
