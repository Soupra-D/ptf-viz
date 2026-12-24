"""In-process HTTP API smoke tests against a temporary database."""

from __future__ import annotations

import csv
import io
import json
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from unittest import mock

try:
    from .support import TempDbTestCase, reset_caches
except ImportError:  # pragma: no cover
    from support import TempDbTestCase, reset_caches

import app as app_module
from portfolio import analytics, auth, connectors, db, importer, market


TODAY = date.today()

COLUMNS = [
    "datetime", "date", "account_type", "category", "type", "asset_class",
    "name", "symbol", "shares", "price", "amount", "fee", "tax", "currency",
    "original_amount", "original_currency", "fx_rate", "description",
    "transaction_id", "counterparty_name", "counterparty_iban",
    "payment_reference", "mcc_code",
]


def day(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()


def make_csv(rows: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, restval="", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: row.get(key, "") for key in COLUMNS})
    return buffer.getvalue()


def sample_rows() -> list[dict]:
    return [
        {"datetime": day(60) + "T10:00:00.000Z", "date": day(60), "account_type": "DEFAULT",
         "category": "CASH", "type": "CUSTOMER_INPAYMENT", "name": "Deposit",
         "shares": 0, "price": 0, "amount": 1500, "fee": 0, "tax": 0, "currency": "EUR",
         "description": "Initial deposit", "transaction_id": "TEST-DEP"},
        {"datetime": day(60) + "T11:00:00.000Z", "date": day(60), "account_type": "DEFAULT",
         "category": "TRADING", "type": "BUY", "asset_class": "STOCK", "name": "Sym",
         "symbol": "SYM", "shares": 10, "price": 100, "amount": -1000, "fee": 0, "tax": 0,
         "currency": "EUR", "description": "Buy Sym", "transaction_id": "TEST-BUY"},
        {"datetime": day(20) + "T09:00:00.000Z", "date": day(20), "account_type": "DEFAULT",
         "category": "CASH", "type": "DIVIDEND", "asset_class": "STOCK", "name": "Sym",
         "symbol": "SYM", "shares": 10, "price": 0, "amount": 8.49, "fee": 0, "tax": 1.27,
         "currency": "EUR", "description": "Dividend Sym", "transaction_id": "TEST-DIV"},
    ]


class ApiTest(TempDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._patches = [
            mock.patch.object(market, "maybe_start_refresh", lambda: None),
            mock.patch.object(market, "start_refresh", side_effect=lambda force=False: market.get_refresh_status()),
        ]
        for patch in self._patches:
            patch.start()
        self.server = app_module.FolioServer(("127.0.0.1", 0), app_module.FolioHandler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        auth.create("admin", "correct-horse-battery", admin=True)
        token = auth.login("admin", "correct-horse-battery")
        self.assertTrue(token)
        self.cookie = f"{app_module.SESSION_COOKIE}={token}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        for patch in reversed(self._patches):
            patch.stop()
        super().tearDown()

    # -- HTTP helpers ---------------------------------------------------
    def call(self, method: str, path: str, body: dict | None = None, raw: bool = False,
             *, authenticated: bool = True):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if authenticated and self.cookie:
            headers["Cookie"] = self.cookie
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = response.read()
                status = response.status
                response_headers = dict(response.headers)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            status = exc.code
            response_headers = dict(exc.headers)
        if raw:
            return status, payload, response_headers
        try:
            return status, json.loads(payload), response_headers
        except (json.JSONDecodeError, UnicodeDecodeError):
            return status, payload.decode("utf-8", "replace"), response_headers

    def call_raw_body(self, method: str, path: str, data: bytes, content_type: str = "application/json"):
        request = urllib.request.Request(
            self.base + path, data=data, headers={"Content-Type": content_type}, method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def import_sample(self) -> dict:
        status, report, _ = self.call("POST", "/api/import", {
            "csv": make_csv(sample_rows()), "filename": "sample.csv", "replace": False,
        })
        self.assertEqual(status, 200, report)
        return report

    def seed_sample_market(self) -> None:
        self.seed_market("SYM", [(day(60), 100.0), (day(20), 110.0), (day(0), 110.0)])

    # -- tests ----------------------------------------------------------
    def test_health_static_files_and_unknown_routes(self) -> None:
        status, data, _ = self.call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["version"], "1.0.0")

        status, body, headers = self.call("GET", "/", raw=True)
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"<!doctype html>", body.lower())
        self.assertIn(b"app.js", body)

        status, body, headers = self.call("GET", "/app.js", raw=True)
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["Content-Type"])

        status, body, headers = self.call("GET", "/styles.css", raw=True)
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers["Content-Type"])

        status, body, headers = self.call("GET", "/vendor/chart.umd.min.js", raw=True)
        self.assertEqual(status, 200)
        self.assertIn("immutable", headers["Cache-Control"])

        status, data, _ = self.call("GET", "/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(data, {"error": "Not found"})

        status, data, _ = self.call("POST", "/api/nope", {})
        self.assertEqual(status, 404)

        # Path traversal outside the static folder is rejected.
        status, body, _ = self.call("GET", "/..%2fapp.py", raw=True)
        self.assertEqual(status, 403)

    def test_stock_quality_endpoints_and_page(self) -> None:
        status, body, headers = self.call("GET", "/stock", raw=True)
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"stock.js", body)

        status, providers, _ = self.call("GET", "/api/stock/providers")
        self.assertEqual(status, 200)
        self.assertEqual(providers["default"], "sec")
        self.assertIn("sec", [item["id"] for item in providers["providers"]])

        analysis = {"name": "Microsoft", "ticker": "MSFT", "source": "sec",
                    "summary": {"revenue_growth": 12.5}, "years": [], "history": []}
        years = [{"end": "2024-12-31", "pe": 25.0}]
        with mock.patch.object(app_module.fundamentals, "lookup", return_value=analysis) as lookup, \
                mock.patch.object(app_module.fundamentals, "pe_history", return_value=years):
            status, data, _ = self.call(
                "GET", "/api/stock-analysis?ticker=MSFT&provider=sec")
            self.assertEqual(status, 200)
            self.assertEqual(data["name"], "Microsoft")
            lookup.assert_called_once_with("MSFT", "sec")
            status, data, _ = self.call(
                "GET", "/api/stock-pe?ticker=MSFT&provider=sec")
            self.assertEqual(status, 200)
            self.assertEqual(data[0]["pe"], 25.0)

        status, data, _ = self.call("GET", "/api/stock-analysis?ticker=")
        self.assertEqual(status, 400)
        self.assertIn("Missing ticker", data["error"])

        with mock.patch.object(
                app_module.fundamentals, "lookup",
                side_effect=app_module.fundamentals.ProviderError("No provider key")):
            status, data, _ = self.call(
                "GET", "/api/stock-analysis?ticker=MSFT&provider=alphavantage")
            self.assertEqual(status, 502)
            self.assertEqual(data["error"], "No provider key")

    def test_stock_analysis_cache_prompt_and_refresh(self) -> None:
        first = {"name": "Apple Old", "ticker": "AAPL", "source": "alphavantage",
                 "summary": {"revenue_growth": 8.0}, "years": [], "history": [],
                 "earnings": {"2024-09-30": {"filed": "2024-11-01", "eps": 6.0}}}
        updated = {**first, "name": "Apple New", "summary": {"revenue_growth": 9.0}}
        with mock.patch.object(
                app_module.fundamentals, "lookup", side_effect=[first, updated]) as lookup, \
                mock.patch.object(app_module.fundamentals, "pe_history", return_value=[]) as pe:
            status, data, _ = self.call(
                "GET", "/api/stock-analysis?ticker=AAPL&provider=alphavantage")
            self.assertEqual(status, 200)
            self.assertFalse(data["cached"])
            self.assertTrue(data["updated_at"])
            self.assertEqual(data["name"], "Apple Old")
            lookup.assert_called_once_with("AAPL", "alphavantage")

            status, data, _ = self.call(
                "GET", "/api/stock-analysis?ticker=AAPL&provider=alphavantage")
            self.assertEqual(status, 200)
            self.assertTrue(data["cached"])
            self.assertEqual(data["name"], "Apple Old")
            self.assertTrue(data["updated_at"])
            self.assertEqual(lookup.call_count, 1)

            status, data, _ = self.call(
                "GET", "/api/stock-analysis?ticker=AAPL&provider=alphavantage&refresh=1")
            self.assertEqual(status, 200)
            self.assertFalse(data["cached"])
            self.assertEqual(data["name"], "Apple New")
            lookup.assert_called_with("AAPL", "alphavantage", force=True)

            status, data, _ = self.call(
                "GET", "/api/stock-analysis?ticker=AAPL&provider=alphavantage")
            self.assertEqual(status, 200)
            self.assertTrue(data["cached"])
            self.assertEqual(data["name"], "Apple New")

            status, data, _ = self.call(
                "GET", "/api/stock-pe?ticker=AAPL&provider=alphavantage")
            self.assertEqual(status, 200)
            self.assertEqual(data, [])
            self.assertEqual(pe.call_args.kwargs["analysis"]["name"], "Apple New")

        status, data, _ = self.call(
            "GET", "/api/stock-analysis?ticker=AAPL&provider=nope")
        self.assertEqual(status, 400)

    def test_empty_state_and_validation_errors(self) -> None:
        status, state, _ = self.call("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertTrue(state["empty"])
        self.assertEqual(state["stats"]["transactions"], 0)
        self.assertEqual(state["settings"]["include_cash"], "auto")
        self.assertTrue(state["presets"])
        self.assertIn("CW8:EPA", [p["ticker"] for p in state["presets"]])
        self.assertTrue(state["demo_available"])

        for path in ("/api/summary", "/api/performance?period=1Y", "/api/holdings"):
            status, data, _ = self.call("GET", path)
            self.assertEqual(status, 200, path)
            self.assertTrue(data.get("empty"), path)

        status, data, _ = self.call("GET", "/api/transactions")
        self.assertEqual((status, data["total"], data["rows"]), (200, 0, []))
        status, data, _ = self.call("GET", "/api/instruments")
        self.assertEqual((status, data["instruments"]), (200, []))
        status, data, _ = self.call("GET", "/api/imports")
        self.assertEqual((status, data["batches"]), (200, []))
        status, data, _ = self.call("GET", "/api/refresh/status")
        self.assertEqual(status, 200)
        self.assertIn("status", data)
        self.assertIn("stale", data)

        status, body, headers = self.call("GET", "/api/export.csv", raw=True)
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers["Content-Type"])
        lines = body.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].split(","), COLUMNS)

        status, data, _ = self.call("GET", "/api/performance?period=BAD")
        self.assertEqual(status, 400)
        self.assertIn("Unknown period", data["error"])
        status, data, _ = self.call("GET", "/api/compare")
        self.assertEqual(status, 400)
        status, data, _ = self.call("GET", "/api/compare?ticker=ANY")
        self.assertEqual(status, 200)
        self.assertTrue(data["empty"])

        status, data, _ = self.call("POST", "/api/import", {"csv": "   "})
        self.assertEqual(status, 400)
        status, data, _ = self.call("POST", "/api/import/preview", {"csv": ""})
        self.assertEqual(status, 400)
        status, data, _ = self.call("POST", "/api/data/delete", {})
        self.assertEqual(status, 400)
        status, data, _ = self.call("POST", "/api/instruments/NOPE", {"yahoo_symbol": "AAPL"})
        self.assertEqual(status, 400)

        # Protected routes reject anonymous requests before parsing their bodies.
        status, data = self.call_raw_body("POST", "/api/import", b"{not json")
        self.assertEqual(status, 401)
        status, data = self.call_raw_body("POST", "/api/auth/login", b"{not json")
        self.assertEqual(status, 400)
        self.assertIn("Invalid JSON", data["error"])
        status, _ = self.call_raw_body("POST", "/api/auth/login", b" " * 8193)
        self.assertEqual(status, 413)

    def test_import_preview_dedup_and_transactions_queries(self) -> None:
        text = make_csv(sample_rows())
        status, preview, _ = self.call("POST", "/api/import/preview", {"csv": text, "replace": False})
        self.assertEqual(status, 200)
        self.assertEqual((preview["rows_total"], preview["parsed"], preview["imported"], preview["duplicates"]),
                         (3, 3, 3, 0))
        self.assertEqual(db.count_transactions(), 0, "preview must not write")

        # Mixed valid/invalid CSV preview reports the error row cleanly.
        bad_text = COLUMNS[0] + "," + ",".join(COLUMNS[1:]) + "\n" + \
            "xx,not-a-date,DEFAULT,CASH,CUSTOMER_INPAYMENT,,Deposit,,0,0,100,0,0,EUR,,,,,x,BAD-1,,,\n"
        status, bad_preview, _ = self.call("POST", "/api/import/preview", {"csv": bad_text})
        self.assertEqual(status, 200)
        self.assertEqual((bad_preview["rows_total"], bad_preview["parsed"], bad_preview["error_count"]), (1, 0, 1))
        self.assertEqual(bad_preview["errors"][0]["row"], 2)

        status, report, _ = self.call("POST", "/api/import", {
            "csv": text, "filename": "sample.csv", "replace": False,
        })
        self.assertEqual(status, 200)
        self.assertEqual(report["imported"], 3)
        self.assertEqual(report["duplicates"], 0)
        self.assertEqual(report["filename"], "sample.csv")
        self.assertIn("refreshing", report)
        self.assertEqual(db.count_transactions(), 3)
        self.assertEqual(db.get_instruments()["SYM"]["name"], "Sym")

        # Re-importing the same file imports nothing and flags every row.
        status, preview_again, _ = self.call("POST", "/api/import/preview", {"csv": text})
        self.assertEqual((preview_again["imported"], preview_again["duplicates"]), (0, 3))
        self.assertEqual(len(preview_again["duplicate_samples"]), 3)
        status, again, _ = self.call("POST", "/api/import", {"csv": text, "filename": "sample.csv"})
        self.assertEqual((again["imported"], again["duplicates"]), (0, 3))
        self.assertEqual(db.count_transactions(), 3)

        # Pagination & filters.
        status, data, _ = self.call("GET", "/api/transactions?limit=2&offset=0")
        self.assertEqual((status, data["total"], data["limit"], data["offset"], len(data["rows"])), (200, 3, 2, 0, 2))
        status, data, _ = self.call("GET", "/api/transactions?limit=2&offset=2")
        self.assertEqual(len(data["rows"]), 1)
        status, data, _ = self.call("GET", "/api/transactions?account=DEFAULT")
        self.assertEqual(data["total"], 3)
        status, data, _ = self.call("GET", "/api/transactions?type=DIVIDEND")
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["rows"][0]["symbol"], "SYM")
        self.assertEqual(data["rows"][0]["type"], "DIVIDEND")
        status, data, _ = self.call("GET", "/api/transactions?q=dividend")
        self.assertEqual(data["total"], 1)
        status, data, _ = self.call("GET", "/api/transactions?q=sym")
        self.assertEqual(data["total"], 2)
        status, data, _ = self.call("GET", "/api/transactions?q=initial")
        self.assertEqual(data["total"], 1)
        status, data, _ = self.call("GET", "/api/transactions?account=PEA")
        self.assertEqual(data["total"], 0)

        status, imports, _ = self.call("GET", "/api/imports")
        self.assertEqual(len(imports["batches"]), 2)
        latest, first = imports["batches"]
        self.assertEqual((latest["filename"], latest["rows_imported"], latest["rows_duplicate"]), ("sample.csv", 0, 3))
        self.assertEqual((first["filename"], first["rows_imported"], first["rows_duplicate"]), ("sample.csv", 3, 0))

    def test_import_essentials_only_option(self) -> None:
        rows = sample_rows()
        rows[1] = {
            **rows[1],
            "counterparty_name": "Broker",
            "counterparty_iban": "DE123456",
            "payment_reference": "Order 42",
            "mcc_code": "6011",
        }
        rows.append({
            "datetime": day(10) + "T10:00:00.000Z", "date": day(10),
            "account_type": "DEFAULT", "category": "CASH", "type": "CARD_TRANSACTION",
            "name": "Coffee shop", "amount": -4.5, "currency": "EUR",
            "counterparty_name": "Cafe", "mcc_code": "5814",
            "transaction_id": "TEST-CARD",
        })
        text = make_csv(rows)

        status, preview, _ = self.call(
            "POST", "/api/import/preview", {"csv": text, "essentials_only": True, "replace": False}
        )
        self.assertEqual(status, 200, preview)
        self.assertTrue(preview["essentials_only"])
        self.assertEqual(preview["filtered_out"], 1)
        self.assertEqual(preview["parsed"], 3)
        self.assertEqual(db.count_transactions(), 0)

        status, report, _ = self.call("POST", "/api/import", {
            "csv": text, "filename": "essentials.csv",
            "essentials_only": True, "replace": False,
        })
        self.assertEqual(status, 200, report)
        self.assertEqual(report["imported"], 3)
        self.assertEqual(report["filtered_out"], 1)
        status, data, _ = self.call("GET", "/api/transactions?limit=50")
        self.assertEqual(data["total"], 3)
        self.assertNotIn("CARD_TRANSACTION", {r["type"] for r in data["rows"]})
        buy = next(r for r in data["rows"] if r["transaction_id"] == "TEST-BUY")
        self.assertEqual(buy["type"], "BUY")
        self.assertEqual(buy["counterparty_name"], "")
        self.assertEqual(buy["counterparty_iban"], "")
        self.assertEqual(buy["payment_reference"], "")
        self.assertIsNone(buy["mcc_code"])

        # Explicit false keeps the full behavior, including metadata and card rows.
        status, full, _ = self.call("POST", "/api/import", {
            "csv": text, "filename": "full.csv",
            "essentials_only": False, "replace": True,
        })
        self.assertEqual(status, 200, full)
        self.assertEqual(full["imported"], 4)
        self.assertFalse(full["essentials_only"])
        self.assertEqual(full["filtered_out"], 0)
        status, data, _ = self.call("GET", "/api/transactions?type=CARD_TRANSACTION")
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["rows"][0]["counterparty_name"], "Cafe")

        status, data, _ = self.call(
            "POST", "/api/import", {"csv": text, "essentials_only": "maybe"}
        )
        self.assertEqual(status, 400)
        self.assertIn("essentials_only", data["error"])

    def test_manual_transaction_endpoint_labels_and_validation(self) -> None:
        status, data, _ = self.call("POST", "/api/transactions", {
            "date": day(5), "type": "Sell", "account_type": "CTO",
            "ticker": "aapl", "asset_class": "Stock", "shares": 2, "price": 150,
        })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["imported"], 1)
        tx = data["transaction"]
        self.assertEqual(tx["type"], "SELL")
        self.assertEqual(tx["account_type"], "DEFAULT")
        self.assertEqual(tx["symbol"], "AAPL")
        self.assertEqual(tx["shares"], 2.0)
        self.assertEqual(tx["price"], 150.0)
        self.assertEqual(tx["amount"], 300.0)
        self.assertEqual(tx["cash_flow"], 300.0)

        status, data, _ = self.call("POST", "/api/transactions/manual", {
            "date": day(4), "type": "Buy", "account_type": "PEA",
            "ticker": "BTC", "asset_class": "Crypto", "shares": 0.5, "price": 20000,
        })
        self.assertEqual(status, 200, data)
        tx = data["transaction"]
        self.assertEqual(tx["type"], "BUY")
        self.assertEqual(tx["account_type"], "PEA")
        self.assertEqual(tx["symbol"], "BTC")
        self.assertEqual(tx["asset_class"], "CRYPTO")
        self.assertEqual(tx["amount"], -10000.0)

        status, data, _ = self.call("POST", "/api/transactions", {
            "date": day(3), "type": "BUY", "ticker": "MSFT",
            "shares": 2, "amount": 800, "asset_class": "Stock",
        })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["transaction"]["price"], 400.0)
        self.assertEqual(data["transaction"]["amount"], -800.0)

        status, data, _ = self.call("POST", "/api/transactions", {
            "date": day(2), "type": "Deposit", "account_type": "CTO", "amount": 1000,
        })
        self.assertEqual(status, 200, data)
        tx = data["transaction"]
        self.assertEqual(tx["type"], "CUSTOMER_INPAYMENT")
        self.assertEqual(tx["symbol"], "")
        self.assertEqual(tx["external_flow"], 1000.0)

        status, data, _ = self.call("GET", "/api/transactions?limit=50")
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 4)
        self.assertEqual(
            {row["type"] for row in data["rows"]},
            {"SELL", "BUY", "CUSTOMER_INPAYMENT"},
        )
        self.assertEqual(db.get_instruments()["AAPL"]["asset_class"], "STOCK")
        self.assertEqual(db.get_instruments()["BTC"]["asset_class"], "CRYPTO")

        bad_cases = [
            ({"type": "Teleport", "amount": 10}, "Unsupported"),
            ({"type": "Sell", "shares": 1, "price": 10}, "Ticker"),
            ({"type": "Buy", "ticker": "AAPL", "shares": "abc", "price": 10}, "Shares"),
            ({"type": "Deposit"}, "positive amount"),
            ({"type": "Buy", "ticker": "AAPL", "shares": 1, "price": 10, "account": "ISA"}, "account_type"),
            ({"type": "Buy", "ticker": "AAPL", "shares": 1, "price": 10, "date": "bad"}, "date"),
        ]
        for body, needle in bad_cases:
            status, data, _ = self.call("POST", "/api/transactions", body)
            self.assertEqual(status, 400, body)
            self.assertIn(needle, data["error"])

    def test_holding_edit_and_history(self) -> None:
        self.import_sample()
        self.seed_sample_market()
        db.upsert_fx([{'date': day(0), 'currency': 'JPY', 'rate': 150}])
        body = {'symbol': 'SYM', 'bucket': 'CTO', 'shares': 3, 'average_cost': 8,
                'price': 1500, 'price_currency': 'JPY'}
        path = '/api/holdings/edit'
        self.assertEqual(self.call('POST', path, body, authenticated=False)[0], 401)
        self.assertEqual(self.call('POST', path, {**body, 'shares': -1})[0], 400)
        for _ in range(2):
            status, result, _ = self.call('POST', path, body)
            self.assertEqual(status, 200, result)
        holding = self.call('GET', '/api/holdings')[1]['holdings'][0]
        self.assertEqual((holding['market_value'], holding['cost'], holding['pnl']), (30, 24, 6))
        history = self.call('GET', '/api/imports')[1]['batches']
        self.assertEqual([b['filename'] for b in history], ['Web entry', 'Web entry', 'sample.csv'])

    def test_staged_changes_commit_together(self) -> None:
        self.import_sample()
        path = '/api/holdings/transactions'
        original = self.call('GET', path + '?bucket=CTO&symbol=SYM')[1]['transactions']
        add = {'action': 'add', 'type': 'BUY', 'date': day(30), 'shares': 3, 'price': 10}
        body = {'symbol': 'SYM', 'bucket': 'CTO', 'original': original,
                'changes': [{'action': 'delete', 'id': original[0]['id']}, {**add, 'shares': -1}]}
        self.assertEqual(self.call('POST', path + '/batch', body)[0], 400)
        self.assertEqual(self.call('GET', path + '?bucket=CTO&symbol=SYM')[1]['transactions'], original)
        self.assertEqual(len(db.get_batches()), 1)
        body['changes'][1] = add
        status, result, _ = self.call('POST', path + '/batch', body)
        self.assertEqual(status, 200, result)
        self.assertEqual(self.call('GET', '/api/holdings')[1]['holdings'][0]['shares'], 3)
        self.assertEqual(self.call('POST', path + '/batch', body)[0], 400)
        self.assertEqual(len(db.get_batches()), 2)
        self.assertEqual(db.get_batches()[0]['rows_imported'], 2)

    def test_transferred_shares_use_effective_date_and_rebuild_compare(self) -> None:
        self.import_sample()
        self.seed_sample_market()
        for account, bucket in [('PEA', 'PEA'), ('DEFAULT', 'CTO')]:
            receipt = {'datetime': day(5) + 'T20:46:25.333Z', 'date': day(30),
                       'account_type': account, 'category': 'DELIVERY', 'type': 'FREE_RECEIPT',
                       'asset_class': 'MUTUAL_FUND', 'symbol': 'FUND', 'shares': '123.3246200000',
                       'transaction_id': 'receipt-' + account}
            self.add_rows([receipt])
            self.seed_market('FUND', [(day(30), 10), (day(0), 12)])
            path = '/api/holdings/transactions'
            row, = self.call('GET', f'{path}?bucket={bucket}&symbol=FUND')[1]['transactions']
            self.assertEqual((row['date'], row['shares'], row['price']), (day(30), 123.32462, 0))
            chart, resolved = self._stub_benchmark()
            with mock.patch.object(market, 'resolve_ticker', return_value=resolved), \
                 mock.patch.object(market, 'fetch_chart', return_value=chart):
                compare = '/api/compare?ticker=BENCH&period=ALL'
                before = self.call('GET', compare)[1]['periods']['ALL']['portfolio']
                status, result, _ = self.call('POST', path, {**row, 'bucket': bucket, 'shares': 60.5, 'price': 10})
                self.assertEqual(status, 200, result)
                saved = result['transaction']
                self.assertEqual((saved['category'], saved['type'], saved['cash_flow'], saved['external_flow']),
                                 ('DELIVERY', 'FREE_RECEIPT', 0, 605))
                self.assertEqual(saved['transaction_id'], receipt['transaction_id'])
                after = self.call('GET', compare)[1]['periods']['ALL']['portfolio']
                self.assertNotAlmostEqual(before, after)
            holding = next(r for r in self.call('GET', '/api/holdings')[1]['holdings']
                           if r['symbol'] == 'FUND' and r['bucket'] == bucket)
            self.assertEqual((holding['shares'], holding['cost'], holding['market_value']), (60.5, 605, 726))

    def test_advanced_holding_trade_edit_updates_history_and_compare(self) -> None:
        self.import_sample()
        self.seed_sample_market()
        chart, resolved = self._stub_benchmark()

        status, trades, _ = self.call(
            "GET", "/api/holdings/transactions?bucket=CTO&symbol=SYM")
        self.assertEqual(status, 200, trades)
        self.assertEqual(len(trades["transactions"]), 1)
        original = trades["transactions"][0]
        self.assertEqual((original["type"], original["shares"], original["date"]),
                         ("BUY", 10.0, day(60)))

        status, data, _ = self.call(
            "POST", "/api/holdings/transactions", {
                "bucket": "CTO", "symbol": "SYM", "date": day(30),
                "type": "BUY", "shares": 5, "price": 100,
            }, authenticated=False)
        self.assertEqual(status, 401, data)

        bad_cases = [
            ({"bucket": "CTO", "symbol": "SYM", "date": "30/12/2025",
              "type": "BUY", "shares": 1, "price": 100}, "YYYY-MM-DD"),
            ({"bucket": "CTO", "symbol": "SYM", "date": day(30),
              "type": "DIVIDEND", "shares": 1, "price": 100}, "BUY or SELL"),
            ({"bucket": "CTO", "symbol": "SYM", "date": day(30),
              "type": "BUY", "shares": -1, "price": 100}, "Shares"),
            ({"bucket": "CTO", "symbol": "NOPE", "date": day(30),
              "type": "BUY", "shares": 1, "price": 100}, "Holding not found"),
        ]
        for body, needle in bad_cases:
            status, data, _ = self.call("POST", "/api/holdings/transactions", body)
            self.assertEqual(status, 400, data)
            self.assertIn(needle, data["error"])

        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", return_value=chart):
            status, before, _ = self.call("GET", "/api/compare?ticker=BENCH&period=ALL")
            self.assertEqual(status, 200, before)
            self.assertAlmostEqual(before["periods"]["ALL"]["portfolio"], 107.22 / 1500.0, places=6)

        status, added, _ = self.call("POST", "/api/holdings/transactions", {
            "bucket": "CTO", "symbol": "SYM", "date": day(30),
            "type": "BUY", "shares": 5, "price": 100,
        })
        self.assertEqual(status, 200, added)
        self.assertEqual(added["action"], "added")
        added_id = added["transaction"]["id"]
        holding = self.call("GET", "/api/holdings")[1]["holdings"][0]
        self.assertAlmostEqual(holding["shares"], 15.0)
        self.assertAlmostEqual(holding["cost"], 1500.0)

        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", return_value=chart):
            status, after, _ = self.call("GET", "/api/compare?ticker=BENCH&period=ALL")
            self.assertEqual(status, 200, after)
            self.assertNotAlmostEqual(
                after["periods"]["ALL"]["portfolio"],
                before["periods"]["ALL"]["portfolio"], places=6)
            self.assertAlmostEqual(after["periods"]["ALL"]["portfolio"], 157.22 / 1500.0, places=6)

        status, edited, _ = self.call("POST", "/api/holdings/transactions", {
            "id": added_id, "bucket": "CTO", "symbol": "SYM", "date": day(30),
            "type": "BUY", "shares": 2, "price": 100,
        })
        self.assertEqual(status, 200, edited)
        self.assertEqual(edited["action"], "updated")
        holding = self.call("GET", "/api/holdings")[1]["holdings"][0]
        self.assertAlmostEqual(holding["shares"], 12.0)
        self.assertAlmostEqual(holding["cost"], 1200.0)

        status, deleted, _ = self.call("POST", "/api/holdings/transactions/delete", {
            "id": added_id, "bucket": "CTO", "symbol": "SYM",
        })
        self.assertEqual(status, 200, deleted)
        self.assertEqual(deleted["action"], "deleted")
        holding = self.call("GET", "/api/holdings")[1]["holdings"][0]
        self.assertAlmostEqual(holding["shares"], 10.0)
        status, trades, _ = self.call(
            "GET", "/api/holdings/transactions?bucket=CTO&symbol=SYM")
        self.assertEqual(len(trades["transactions"]), 1)
        history = self.call("GET", "/api/imports")[1]["batches"]
        self.assertEqual(
            [b["filename"] for b in history],
            ["Advanced edit", "Advanced edit", "Advanced edit", "sample.csv"],
        )

    def test_summary_performance_holdings_and_instruments_after_seed(self) -> None:
        self.import_sample()
        self.seed_sample_market()

        status, s, _ = self.call("GET", "/api/summary")
        self.assertEqual(status, 200)
        self.assertFalse(s["empty"])
        self.assertEqual(s["mode"], "full")
        self.assertAlmostEqual(s["holdings_value"], 1100.0, places=6)
        self.assertAlmostEqual(s["cash"], 507.22, places=6)
        self.assertAlmostEqual(s["total_value"], 1607.22, places=6)
        self.assertAlmostEqual(s["invested"], 1500.0, places=6)
        self.assertAlmostEqual(s["pnl"], 107.22, places=6)
        self.assertAlmostEqual(s["income"]["dividends"], 7.22, places=6)
        self.assertAlmostEqual(s["periods"]["ALL"]["return"], 107.22 / 1500.0, places=6)
        self.assertEqual(set(s["buckets"]), {"CTO", "PEA", "BTC"})
        self.assertEqual(s["inception"], day(60))
        self.assertEqual(s["stats"]["transactions"], 3)
        self.assertEqual(len(s["holdings"]), 1)
        self.assertEqual(s["holdings"][0]["symbol"], "SYM")

        status, perf, _ = self.call("GET", "/api/performance?period=1M")
        self.assertEqual(status, 200)
        self.assertEqual(perf["period"], "1M")
        self.assertIn("series", perf)
        self.assertTrue(perf["series"])
        self.assertAlmostEqual(perf["series"][-1]["value"] / perf["series"][0]["value"] - 1.0,
                               s["periods"]["1M"]["return"], places=9)

        status, holdings, _ = self.call("GET", "/api/holdings")
        self.assertEqual(status, 200)
        self.assertFalse(holdings["empty"])
        self.assertEqual(len(holdings["holdings"]), 1)
        row = holdings["holdings"][0]
        self.assertEqual((row["symbol"], row["bucket"], row["yahoo_symbol"]), ("SYM", "CTO", "STUB-SYM"))
        self.assertAlmostEqual(row["market_value"], 1100.0, places=6)
        self.assertAlmostEqual(holdings["cash"], 507.22, places=6)
        self.assertAlmostEqual(holdings["invested"], 1500.0, places=6)
        # Dividend tax is reported separately; no sells yet so realised P&L is 0.
        self.assertAlmostEqual(holdings["realized"], 0.0, places=6)
        self.assertEqual(set(holdings["buckets"]), {"CTO", "PEA", "BTC"})
        self.assertAlmostEqual(holdings["buckets"]["CTO"], 1607.22, places=6)

        status, instruments, _ = self.call("GET", "/api/instruments")
        self.assertEqual(status, 200)
        sym = [i for i in instruments["instruments"] if i["symbol"] == "SYM"][0]
        self.assertEqual(sym["yahoo_symbol"], "STUB-SYM")
        self.assertEqual(sym["status"], "manual")
        self.assertEqual(sym["price_count"], 3)
        self.assertEqual(sym["transactions"], 2)
        self.assertEqual(sym["price_first"], day(60))
        self.assertEqual(sym["price_last"], day(0))

    def test_settings_update_modes_and_validation(self) -> None:
        self.import_sample()
        self.seed_sample_market()

        status, current, _ = self.call("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(current, {"include_cash": "auto", "default_benchmark": "CW8.PA", "risk_free": 0.0})

        status, updated, _ = self.call("POST", "/api/settings", {
            "include_cash": "off", "risk_free": 0.02, "default_benchmark": "CSSPX.MI",
        })
        self.assertEqual(status, 200)
        self.assertEqual(updated, {"include_cash": "off", "default_benchmark": "CSSPX.MI", "risk_free": 0.02})
        status, s, _ = self.call("GET", "/api/summary")
        self.assertEqual(s["mode"], "holdings")
        self.assertAlmostEqual(s["total_value"], 1107.22, places=6)
        self.assertEqual(s["settings"]["risk_free"], 0.02)

        status, _, _ = self.call("POST", "/api/settings", {"include_cash": "on"})
        self.assertEqual(status, 200)
        status, s, _ = self.call("GET", "/api/summary")
        self.assertEqual(s["mode"], "full")
        self.assertAlmostEqual(s["total_value"], 1607.22, places=6)

        status, _, _ = self.call("POST", "/api/settings", {"include_cash": "true"})
        self.assertEqual(status, 200)
        status, settings, _ = self.call("GET", "/api/settings")
        self.assertEqual(settings["include_cash"], "on")

        status, _, _ = self.call("POST", "/api/settings", {"include_cash": "auto", "risk_free": 0.0, "default_benchmark": "CW8.PA"})
        self.assertEqual(status, 200)
        status, s, _ = self.call("GET", "/api/summary")
        self.assertEqual(s["mode"], "full")

        for body, needle in (
            ({"include_cash": "sometimes"}, "include_cash"),
            ({"risk_free": "abc"}, "risk_free"),
            ({"risk_free": 5}, "risk_free"),
        ):
            status, data, _ = self.call("POST", "/api/settings", body)
            self.assertEqual(status, 400, body)
            self.assertIn(needle, data["error"])

    def _stub_benchmark(self):
        dates = [(TODAY - timedelta(days=n)).isoformat() for n in range(60, -1, -1)]
        closes = [100.0 + 20.0 * (60 - n) / 60.0 for n in range(60, -1, -1)]
        points = [{"date": d, "close": c, "adj_close": c, "raw_close": c, "currency": "EUR"}
                  for d, c in zip(dates, closes)]
        chart = {"symbol": "BENCH.X", "name": "Stub Benchmark", "currency": "EUR",
                 "exchange": "Test", "points": points, "splits": [], "dividends": []}
        resolved = {"symbol": "BENCH.X", "name": "Stub Benchmark", "exchange": "Test",
                    "status": "resolved", "confidence": 1.0, "alternatives": []}
        return chart, resolved

    def test_compare_and_benchmark_endpoints_with_stubbed_market(self) -> None:
        self.import_sample()
        self.seed_sample_market()
        chart, resolved = self._stub_benchmark()

        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", return_value=chart):
            status, data, _ = self.call("GET", "/api/compare?ticker=" + urllib.parse.quote("BENCH:TEST") + "&period=1Y")
            self.assertEqual(status, 200, data)
            self.assertFalse(data["empty"])
            self.assertEqual(data["benchmark"]["symbol"], "BENCH.X")
            self.assertEqual(data["benchmark"]["name"], "Stub Benchmark")
            self.assertEqual(data["period"], "1Y")
            self.assertTrue(data["partial"])
            self.assertTrue(data["periods"]["1Y"]["partial"])
            self.assertAlmostEqual(data["periods"]["ALL"]["portfolio"], 107.22 / 1500.0, places=6)
            self.assertAlmostEqual(data["periods"]["ALL"]["benchmark"], 0.20, places=6)
            self.assertAlmostEqual(data["periods"]["ALL"]["diff"],
                                   data["periods"]["ALL"]["portfolio"] - 0.20, places=6)
            self.assertEqual(len(data["series"]["dates"]), len(data["series"]["portfolio"]))
            self.assertEqual(len(data["series"]["dates"]), len(data["series"]["benchmark"]))
            self.assertEqual(data["stats"]["portfolio"]["days"], 60)

            status, data, _ = self.call(
                "GET", "/api/compare?ticker=BENCH&period=ALL&scope=cto")
            self.assertEqual(status, 200, data)
            self.assertEqual(data["scope"], "cto")
            self.assertEqual(data["scopes"], ["cto"])
            self.assertEqual(data["scope_label"], "CTO")
            self.assertEqual(data["series"]["components"], [])

            status, data, _ = self.call(
                "GET", "/api/compare?ticker=BENCH&period=ALL&scope=" + urllib.parse.quote("cto,pea"))
            self.assertEqual(status, 200, data)
            self.assertEqual(data["scope"], "cto,pea")
            self.assertEqual(data["scopes"], ["cto", "pea"])
            self.assertEqual(data["scope_label"], "CTO + PEA")
            self.assertEqual(
                [item["key"] for item in data["series"]["components"]], ["cto", "pea"]
            )

            status, data, _ = self.call(
                "GET", "/api/compare?ticker=BENCH&period=ALL&scope=BAD")
            self.assertEqual(status, 400)
            self.assertIn("Unknown portfolio scope", data["error"])

            status, data, _ = self.call("GET", "/api/compare?ticker=BENCH&period=BAD")
            self.assertEqual(status, 400)

            status, data, _ = self.call("GET", "/api/benchmark/resolve?q=BENCH:TEST")
            self.assertEqual(status, 200)
            self.assertEqual(data["resolved"]["symbol"], "BENCH.X")
            self.assertEqual(data["quote"]["symbol"], "BENCH.X")
            self.assertEqual(data["quote"]["price"], 120.0)
            self.assertEqual(data["quote"]["name"], "Stub Benchmark")

            status, data, _ = self.call("POST", "/api/benchmark/test", {"ticker": "BENCH:TEST"})
            self.assertEqual(status, 200)
            self.assertEqual(data["resolved"]["symbol"], "BENCH.X")
            self.assertEqual(data["quote"]["price"], 120.0)

            status, data, _ = self.call("POST", "/api/benchmark/test", {"ticker": ""})
            self.assertEqual(status, 400)

        with mock.patch.object(market, "resolve_ticker", return_value={"symbol": "", "status": "unresolved"}):
            status, data, _ = self.call("GET", "/api/benchmark/resolve?q=NOPE")
            self.assertEqual(status, 200)
            self.assertEqual(data["resolved"]["symbol"], "")
            self.assertEqual(data["resolved"]["status"], "unresolved")
            self.assertIsNone(data["quote"])
            self.assertIsNone(data["error"])

        status, data, _ = self.call("GET", "/api/benchmark/resolve")
        self.assertEqual(status, 400)

        empty_chart = {"symbol": "NOPE.X", "name": "Nope", "currency": "EUR",
                       "exchange": "Test", "points": [], "splits": [], "dividends": []}
        with mock.patch.object(market, "resolve_ticker", return_value={"symbol": "NOPE.X"}), \
             mock.patch.object(market, "fetch_chart", return_value=empty_chart):
            status, data, _ = self.call("GET", "/api/compare?ticker=NOPE&period=1Y")
            self.assertEqual(status, 400)
            self.assertIn("No price history", data["error"])

    def test_instrument_mapping_override_and_reset(self) -> None:
        self.import_sample()
        self.seed_sample_market()
        chart, _ = self._stub_benchmark()

        with mock.patch.object(market, "fetch_chart", return_value=chart):
            status, data, _ = self.call("POST", "/api/instruments/SYM", {"yahoo_symbol": "BENCH.X"})
            self.assertEqual(status, 200, data)
            self.assertEqual(data["instrument"]["yahoo_symbol"], "BENCH.X")
            self.assertEqual(data["instrument"]["status"], "manual")
            self.assertEqual(data["quote"]["name"], "Stub Benchmark")
            self.assertEqual(data["instrument"]["resolved_name"], "Stub Benchmark")

            # Reset to automatic resolution.
            status, data, _ = self.call("POST", "/api/instruments/SYM", {"yahoo_symbol": ""})
            self.assertEqual(status, 200)
            self.assertEqual(data["instrument"]["status"], "pending")
            self.assertEqual(data["instrument"]["yahoo_symbol"], "")

        with mock.patch.object(market, "fetch_chart", side_effect=ValueError("No data found")):
            status, data, _ = self.call("POST", "/api/instruments/SYM", {"yahoo_symbol": "BAD"})
            self.assertEqual(status, 400)
            self.assertIn("No data found", data["error"])

        status, data, _ = self.call("POST", "/api/instruments/MISSING", {"yahoo_symbol": "AAPL"})
        self.assertEqual(status, 400)
        self.assertIn("Unknown instrument", data["error"])

    def test_bank_connector_api_routes_and_summary(self) -> None:
        status, payload, _ = self.call("GET", "/api/banks", authenticated=False)
        self.assertEqual(status, 401)
        self.assertIn("error", payload)

        status, data, _ = self.call("GET", "/api/banks")
        self.assertEqual(status, 200)
        self.assertEqual(
            [provider["id"] for provider in data["providers"]],
            ["credit_agricole", "revolut", "trade_republic"],
        )

        def sidecar(provider, method, path, payload=None, **kwargs):
            self.assertEqual(provider, "credit_agricole")
            if path == "/banks":
                return [{"identifier": "12345678", "structureId": "ca-nord", "name": "CA Nord"}]
            if path == "/initiate":
                return {
                    "processId": "api-process",
                    "keypad": {"keys": list("1234567890"), "columns": 4},
                }
            if path == "/keypad":
                self.assertEqual(payload["positions"], [0, 1, 2, 3, 4, 5])
                return {"processId": "api-process", "status": "AUTHENTICATED"}
            if path == "/complete":
                return {"sessionState": "api-session"}
            if path == "/accounts":
                self.assertEqual(payload, {"sessionState": "api-session"})
                return {
                    "accounts": [
                        {"externalId": "ca-1", "name": "Current", "kind": "CURRENT_ACCOUNT",
                         "balance": "2500", "currency": "EUR"},
                        {"externalId": "ca-2", "name": "PEA", "kind": "PEA",
                         "balance": "7000", "currency": "EUR"},
                    ],
                    "listingComplete": True,
                    "completeFamilies": ["COMPTES", "PLACEMENTS"],
                }
            raise AssertionError(f"unexpected {method} {path}")

        with mock.patch.object(connectors, "_request", side_effect=sidecar):
            status, data, _ = self.call("GET", "/api/banks/credit-agricole/banks")
            self.assertEqual(status, 200)
            self.assertEqual(data["banks"][0]["name"], "CA Nord")

            status, error, _ = self.call("POST", "/api/banks/credit-agricole/auth/start", {
                "customer_id": "abc", "structure_id": "ca-nord",
            })
            self.assertEqual(status, 400)
            self.assertIn("6 to 16 digits", error["error"])

            status, started, _ = self.call("POST", "/api/banks/credit-agricole/auth/start", {
                "label": "API CA", "customer_id": "12345678", "structure_id": "ca-nord",
            })
            self.assertEqual(status, 200, started)
            connection_id = started["connection"]["id"]
            self.assertEqual(started["keypad"]["columns"], 4)

            status, keypad, _ = self.call(
                "POST", f"/api/banks/{connection_id}/auth/keypad",
                {"positions": [0, 1, 2, 3, 4, 5]},
            )
            self.assertEqual(status, 200, keypad)
            self.assertEqual(keypad["status"], "AUTHENTICATED")

            status, done, _ = self.call(
                "POST", f"/api/banks/{connection_id}/auth/complete", {},
            )
            self.assertEqual(status, 200, done)
            self.assertTrue(done["completed"])
            self.assertEqual(done["sync"]["accounts_count"], 2)

        status, summary, _ = self.call("GET", "/api/banks/summary")
        self.assertEqual(status, 200)
        self.assertEqual(len(summary["connections"]), 1)
        stats = summary["connections"][0]["stats"]
        self.assertAlmostEqual(stats["cash"], 2500.0)
        self.assertAlmostEqual(stats["pea"], 7000.0)
        self.assertAlmostEqual(stats["total"], 9500.0)
        self.assertNotIn("sessionState", json.dumps(summary))

        status, overview, _ = self.call("GET", "/api/summary")
        self.assertEqual(status, 200)
        self.assertFalse(overview["empty"])
        self.assertAlmostEqual(overview["accounts"]["cash"], 2500.0)
        self.assertAlmostEqual(overview["accounts"]["total"], 9500.0)

        status, error, _ = self.call("POST", "/api/banks/9999/sync", {})
        self.assertEqual(status, 400)
        self.assertIn("not found", error["error"].lower())

    def test_export_roundtrip_and_delete_data(self) -> None:
        self.import_sample()
        self.seed_sample_market()

        status, body, headers = self.call("GET", "/api/export.csv", raw=True)
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers["Content-Type"])
        self.assertIn("attachment", headers["Content-Disposition"])
        exported = body.decode("utf-8")
        parsed = list(csv.DictReader(io.StringIO(exported)))
        self.assertEqual(len(parsed), 3)
        self.assertEqual(list(parsed[0].keys()), COLUMNS)
        self.assertEqual({r["transaction_id"] for r in parsed}, {"TEST-DEP", "TEST-BUY", "TEST-DIV"})
        buy_row = [r for r in parsed if r["transaction_id"] == "TEST-BUY"][0]
        self.assertEqual(buy_row["symbol"], "SYM")
        self.assertEqual(float(buy_row["shares"]), 10.0)

        # Replacing the database with the exported CSV reproduces the same data.
        status, report, _ = self.call("POST", "/api/import", {
            "csv": exported, "filename": "export.csv", "replace": True,
        })
        self.assertEqual(status, 200, report)
        self.assertEqual(report["imported"], 3)
        self.assertEqual(report["duplicates"], 0)
        self.assertEqual(db.count_transactions(), 3)
        # replace=True clears cached prices too, so the summary initially falls
        # back to CSV trade prices until market data is seeded again.
        status, s, _ = self.call("GET", "/api/summary")
        self.assertAlmostEqual(s["total_value"], 1507.22, places=6)
        reset_caches()
        self.seed_sample_market()
        status, s, _ = self.call("GET", "/api/summary")
        self.assertAlmostEqual(s["total_value"], 1607.22, places=6)

        status, data, _ = self.call("POST", "/api/data/delete", {"confirm": "delete"})
        self.assertEqual(status, 400)
        status, data, _ = self.call("POST", "/api/data/delete", {"confirm": "DELETE"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

        status, state, _ = self.call("GET", "/api/state")
        self.assertTrue(state["empty"])
        self.assertEqual(state["stats"]["transactions"], 0)
        self.assertEqual(state["stats"]["instruments"], 0)
        status, s, _ = self.call("GET", "/api/summary")
        self.assertTrue(s["empty"])
        status, data, _ = self.call("GET", "/api/transactions")
        self.assertEqual(data["total"], 0)
        status, data, _ = self.call("GET", "/api/imports")
        self.assertEqual(data["batches"], [])
        status, body, _ = self.call("GET", "/api/export.csv", raw=True)
        self.assertEqual(body.decode("utf-8").strip().split(","), COLUMNS)
        reset_caches()
        status, h, _ = self.call("GET", "/api/holdings")
        self.assertTrue(h["empty"])


if __name__ == "__main__":
    unittest.main()
