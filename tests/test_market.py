"""Offline tests for ticker resolution, Yahoo chart parsing and FX fetching."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from datetime import date, datetime, timezone
from unittest import mock

try:
    from .support import TempDbTestCase, reset_caches
except ImportError:  # pragma: no cover
    from support import TempDbTestCase, reset_caches

from portfolio import market


def ts(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp())


class GoogleTickerTest(unittest.TestCase):
    def test_google_and_plain_tickers_convert_to_yahoo_symbols(self) -> None:
        cases = {
            "CW8:EPA": "CW8.PA",
            "CW8.PA": None,
            "CSSPX:BIT": "CSSPX.MI",
            "MC:EPA": "MC.PA",
            "SHOP:TOR": "SHOP.TO",
            "AAPL:NASDAQ": "AAPL",
            "XDEW:LON": "XDEW.L",
            ".INX:INDEXSP": "^GSPC",
            "https://www.google.com/finance/quote/CW8:EPA?hl=fr": "CW8.PA",
            "SAP:ETR": "SAP.DE",
            "UNKNOWN:XYZ": None,
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(market._google_to_yahoo(query), expected)

    def test_resolve_ticker_shortcuts_do_not_touch_the_network(self) -> None:
        with mock.patch.object(market, "search_yahoo", side_effect=AssertionError("no search")):
            cw8 = market.resolve_ticker("CW8:EPA")
            self.assertEqual(cw8["symbol"], "CW8.PA")
            self.assertEqual(cw8["status"], "resolved")
            index = market.resolve_ticker(".INX:INDEXSP")
            self.assertEqual(index["symbol"], "^GSPC")
            btc = market.resolve_ticker("BTC")
            self.assertEqual(btc["symbol"], "BTC-EUR")
            self.assertEqual(market.resolve_ticker("^FCHI")["symbol"], "^FCHI")
            with self.assertRaises(ValueError):
                market.resolve_ticker("   ")


class ResolveIsinTest(TempDbTestCase):
    def test_isin_resolution_uses_name_and_longname_similarity(self) -> None:
        quotes = [
            {"symbol": "MC.PA", "shortname": "LVMH",
             "longname": "LVMH Moët Hennessy - Louis Vuitton, Société Européenne",
             "quoteType": "EQUITY", "exchange": "PAR", "exchDisp": "Paris"},
            {"symbol": "MC.SW", "shortname": "LVMH", "longname": "LVMH",
             "quoteType": "EQUITY", "exchange": "SWX", "exchDisp": "Swiss"},
        ]
        with mock.patch.object(market, "search_yahoo", return_value=quotes) as search:
            result = market.resolve_ticker("FR0000121014", "LVMH Moët Hennessy Louis Vuitton SE")
        self.assertEqual(search.call_args.args[0], "FR0000121014")
        self.assertEqual(result["symbol"], "MC.PA")
        self.assertEqual(result["status"], "resolved")
        self.assertGreaterEqual(result["confidence"], 0.45)
        self.assertTrue(result["alternatives"])

    def test_isin_exact_symbol_match_wins(self) -> None:
        quotes = [{"symbol": "IE00B5BMR087", "shortname": "iShares Core S&P 500",
                   "quoteType": "ETF", "exchange": "MIL"}]
        with mock.patch.object(market, "search_yahoo", return_value=quotes):
            result = market.resolve_ticker("IE00B5BMR087", "Something Else Entirely")
        self.assertEqual(result["symbol"], "IE00B5BMR087")
        self.assertEqual(result["status"], "resolved")

    def test_weak_match_is_flagged_low_confidence_and_empty_is_unresolved(self) -> None:
        weak = [{"symbol": "ABC.PA", "shortname": "Completely Different",
                 "longname": "Completely Different", "quoteType": "EQUITY"}]
        with mock.patch.object(market, "search_yahoo", return_value=weak):
            result = market.resolve_ticker("XX0000000000", "")
        self.assertEqual(result["symbol"], "ABC.PA")
        self.assertEqual(result["status"], "low_confidence")
        self.assertLess(result["confidence"], 0.45)

        with mock.patch.object(market, "search_yahoo", return_value=[]):
            missing = market.resolve_ticker("ZZZZZZZZ")
        self.assertEqual(missing["symbol"], "")
        self.assertEqual(missing["status"], "unresolved")
        self.assertEqual(missing["confidence"], 0.0)

    def test_name_search_retry_when_isin_search_is_empty(self) -> None:
        calls = []

        def fake_search(query: str, count: int = 10) -> list[dict]:
            calls.append(query)
            if query == "IE00BLNMYC90":
                return []
            return [{"symbol": "XDEW.L", "shortname": "Xtrackers S&P 500 Equal Weight",
                     "longname": "Xtrackers S&P 500 Equal Weight UCITS ETF 1C",
                     "quoteType": "ETF", "exchange": "LSE"}]

        with mock.patch.object(market, "search_yahoo", side_effect=fake_search):
            result = market.resolve_ticker("IE00BLNMYC90", "Xtrackers S&P 500 Equal Weight UCITS ETF 1C")
        self.assertEqual(calls, ["IE00BLNMYC90", "Xtrackers S&P 500 Equal Weight UCITS ETF 1C"])
        self.assertEqual(result["symbol"], "XDEW.L")


class ChartAndFxTest(TempDbTestCase):
    def _chart_payload(self) -> dict:
        return {"chart": {"result": [{
            "meta": {"currency": "USD", "longName": "Test Corp", "fullExchangeName": "NASDAQ"},
            "timestamp": [ts(2024, 6, 7), ts(2024, 6, 10), ts(2024, 6, 11)],
            "indicators": {
                "quote": [{"close": [90.0, 95.0, 100.0]}],
                "adjclose": [{"adjclose": [81.0, 85.5, 100.0]}],
            },
            "events": {
                "splits": {"0": {"date": ts(2024, 6, 10), "numerator": 10, "denominator": 1}},
                "dividends": {"0": {"date": ts(2024, 6, 7), "amount": 0.25}},
            },
        }], "error": None}}

    def test_fetch_chart_reconstructs_raw_close_around_splits(self) -> None:
        with mock.patch.object(market, "_http_json", return_value=self._chart_payload()) as http:
            chart = market.fetch_chart("TEST", date(2024, 6, 1), date(2024, 6, 15))
            # A second call within the cache TTL reuses the cached result.
            market.fetch_chart("TEST", date(2024, 6, 1), date(2024, 6, 15))
        self.assertEqual(http.call_count, 1)
        self.assertEqual(chart["name"], "Test Corp")
        self.assertEqual(chart["currency"], "USD")
        self.assertEqual(chart["exchange"], "NASDAQ")
        self.assertEqual(chart["splits"], [{"date": "2024-06-10", "ratio": 10.0}])
        self.assertEqual(chart["dividends"], [{"date": "2024-06-07", "amount": 0.25}])
        points = {p["date"]: p for p in chart["points"]}
        self.assertEqual(set(points), {"2024-06-07", "2024-06-10", "2024-06-11"})
        # Before the split: close was split-adjusted (90) so raw close was 900.
        self.assertAlmostEqual(points["2024-06-07"]["close"], 90.0)
        self.assertAlmostEqual(points["2024-06-07"]["raw_close"], 900.0)
        self.assertAlmostEqual(points["2024-06-07"]["adj_close"], 81.0)
        # On and after the split date, raw and adjusted close are the same scale.
        self.assertAlmostEqual(points["2024-06-10"]["raw_close"], 95.0)
        self.assertAlmostEqual(points["2024-06-11"]["raw_close"], 100.0)
        self.assertEqual(points["2024-06-11"]["currency"], "USD")

    def test_fetch_chart_reports_yahoo_errors(self) -> None:
        payload = {"chart": {"result": None, "error": {"code": "Not Found",
                   "description": "No data found, symbol may be delisted"}}}
        with mock.patch.object(market, "_http_json", return_value=payload):
            with self.assertRaisesRegex(ValueError, "No data found"):
                market.fetch_chart("NOPE", date(2024, 1, 1), date(2024, 1, 5))

    def test_http_json_returns_chart_error_payload_for_http_404(self) -> None:
        body = io.BytesIO(json.dumps({
            "chart": {"result": None, "error": {"description": "No data found"}}
        }).encode())
        error = urllib.error.HTTPError("https://example.test/chart", 404, "Not Found", {}, body)
        with mock.patch.object(market.urllib.request, "urlopen", side_effect=error):
            parsed = market._http_json("https://example.test/chart", retries=1)
        self.assertEqual(parsed["chart"]["error"]["description"], "No data found")

    def test_fetch_fx_uses_frankfurter_then_yahoo_fallback(self) -> None:
        def fake_fetch_chart(symbol: str, start: date, end: date) -> dict:
            self.assertEqual(symbol, "EURGBP=X")
            return {"points": [
                {"date": "2024-01-02", "close": 0.86},
                {"date": "2024-01-03", "close": 0.85},
            ]}

        with mock.patch.object(market, "_http_json", return_value={
            "rates": {"2024-01-02": {"USD": 1.10}, "2024-01-03": {"USD": 1.09}}
        }) as http, mock.patch.object(market, "fetch_chart", side_effect=fake_fetch_chart):
            rows = market.fetch_fx(date(2024, 1, 2), date(2024, 1, 3), {"EUR", "USD", "GBP"})
        self.assertTrue(any("frankfurter" in call.args[0] for call in http.call_args_list))
        as_set = {(r["date"], r["currency"], round(r["rate"], 4)) for r in rows}
        self.assertIn(("2024-01-02", "USD", 1.10), as_set)
        self.assertIn(("2024-01-03", "USD", 1.09), as_set)
        self.assertIn(("2024-01-02", "GBP", 0.86), as_set)
        self.assertIn(("2024-01-03", "GBP", 0.85), as_set)
        self.assertFalse(any(r["currency"] == "EUR" for r in rows))
        with mock.patch.object(market, "_http_json", side_effect=AssertionError("no call")):
            self.assertEqual(market.fetch_fx(date(2024, 1, 2), date(2024, 1, 3), {"EUR"}), [])

    def test_latest_quote_shape(self) -> None:
        chart = {
            "name": "Test Corp", "currency": "USD", "exchange": "NASDAQ",
            "points": [
                {"date": "2024-01-01", "close": 100.0, "adj_close": 100.0, "raw_close": 100.0},
                {"date": "2024-01-02", "close": 105.0, "adj_close": 105.0, "raw_close": 105.0},
            ],
        }
        with mock.patch.object(market, "fetch_chart", return_value=chart):
            quote = market.latest_quote("TEST")
        self.assertEqual(quote["symbol"], "TEST")
        self.assertEqual(quote["name"], "Test Corp")
        self.assertEqual(quote["currency"], "USD")
        self.assertEqual(quote["price"], 105.0)
        self.assertEqual(quote["date"], "2024-01-02")
        self.assertAlmostEqual(quote["change_pct"], 0.05)
        self.assertEqual(quote["exchange"], "NASDAQ")


if __name__ == "__main__":
    unittest.main()
