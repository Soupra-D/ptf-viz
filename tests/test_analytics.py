"""Tests for the portfolio simulation, TWR buckets, risk metrics and compare."""

from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest import mock

try:
    from .support import TempDbTestCase, reset_caches
except ImportError:  # pragma: no cover
    from support import TempDbTestCase, reset_caches

from portfolio import analytics, db, market


TODAY = date.today()


def day(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()


def tx(account: str, type_: str, **fields) -> dict:
    row = {
        "date": day(0),
        "account_type": account,
        "type": type_,
        "currency": "EUR",
    }
    row.update(fields)
    return row


def deposit(days_ago: int, amount: float, account: str = "DEFAULT") -> dict:
    return tx(account, "CUSTOMER_INPAYMENT", date=day(days_ago), category="CASH",
              shares=0, price=0, amount=amount, fee=0, tax=0, description="Deposit")


def buy(days_ago: int, symbol: str, shares: float, price: float, amount: float,
        account: str = "DEFAULT", **extra) -> dict:
    row = tx(account, "BUY", date=day(days_ago), category="TRADING", asset_class="STOCK",
             name=symbol.title(), symbol=symbol, shares=shares, price=price,
             amount=amount, fee=0, tax=0)
    row.update(extra)
    return row


class SimpleReturnTest(TempDbTestCase):
    def test_merger_moves_shares_and_basis_before_sale(self):
        self.add_rows([
            deposit(4, 500), buy(3, 'OLD', 2, 100, -200),
            tx('DEFAULT', 'MERGER', date=day(2), name='Issuer', symbol='NEW', shares=4),
            tx('DEFAULT', 'MERGER', date=day(2), name='Issuer', symbol='OLD', shares=-2),
            tx('DEFAULT', 'SELL', date=day(1), symbol='NEW', shares=4, amount=300),
        ])
        summary = analytics.summary()
        self.assertEqual(summary['holdings'], [])
        self.assertEqual(summary['income']['realized'], 100)

    def test_signed_credits_and_prepaid_allocation(self):
        self.add_rows([
            deposit(5, 1000),
            tx('DEFAULT', 'IPO_SUBSCRIPTION', date=day(4), symbol='IPO', amount=-500, fee=-1),
            tx('DEFAULT', 'IPO_SUBSCRIPTION', date=day(3), symbol='IPO', amount=300),
            buy(3, 'IPO', 2, 100, ''),
            tx('DEFAULT', 'CARD_TRANSACTION', amount=20),
            tx('DEFAULT', 'TRANSFER_DIRECT_DEBIT_INBOUND', amount=-30),
            tx('DEFAULT', 'DIVIDEND', amount=-10, tax=1),
        ])
        self.seed_market('IPO', [(day(3), 100)])
        self.assertAlmostEqual(analytics.summary()['cash'], 780)
        self.assertAlmostEqual(analytics.build_model()['total']['cost']['IPO'], 201)

    def test_buy_and_hold_twr_and_summary(self) -> None:
        self.add_rows([
            deposit(60, 1000),
            buy(60, "SYM", 10, 100, -1000),
        ])
        self.seed_market("SYM", [(day(60), 100.0), (day(30), 110.0), (day(0), 110.0)])

        s = analytics.summary()
        self.assertFalse(s["empty"])
        self.assertEqual(s["mode"], "full")
        self.assertAlmostEqual(s["total_value"], 1100.0, places=6)
        self.assertAlmostEqual(s["cash"], 0.0, places=6)
        self.assertAlmostEqual(s["holdings_value"], 1100.0, places=6)
        self.assertAlmostEqual(s["invested"], 1000.0, places=6)
        self.assertAlmostEqual(s["pnl"], 100.0, places=6)
        self.assertAlmostEqual(s["pnl_pct"], 0.1, places=6)
        self.assertAlmostEqual(s["periods"]["ALL"]["return"], 0.1, places=6)
        self.assertFalse(s["periods"]["ALL"]["partial"])
        self.assertTrue(s["periods"]["1Y"]["partial"])
        self.assertAlmostEqual(s["periods"]["1Y"]["return"], 0.1, places=6)
        self.assertAlmostEqual(s["risk"]["total_return"], 0.1, places=6)
        self.assertAlmostEqual(s["risk"]["cagr"], 1.1 ** (365.0 / 60.0) - 1.0, places=6)
        self.assertAlmostEqual(s["risk"]["max_drawdown"], 0.0, places=6)
        self.assertEqual(s["warnings"], [])
        self.assertAlmostEqual(s["income"]["deposits"], 1000.0, places=6)
        self.assertEqual(s["income"]["dividends"], 0.0)

        holdings = analytics.holdings_table(analytics.build_model())
        self.assertEqual(len(holdings), 1)
        h = holdings[0]
        self.assertEqual(h["bucket"], "CTO")
        self.assertAlmostEqual(h["shares"], 10.0)
        self.assertAlmostEqual(h["market_value"], 1100.0)
        self.assertAlmostEqual(h["cost"], 1000.0)
        self.assertAlmostEqual(h["pnl"], 100.0)
        self.assertAlmostEqual(h["pnl_pct"], 0.1)
        self.assertAlmostEqual(h["price_eur"], 110.0)
        self.assertAlmostEqual(h["weight"], 1.0)
        self.assertFalse(h["stale"])

    def test_external_deposits_and_withdrawals_are_removed_from_twr(self) -> None:
        self.add_rows([
            deposit(60, 1000),
            buy(60, "SYM", 10, 100, -1000),
            deposit(20, 1000),
            tx("DEFAULT", "TRANSFER_OUT", date=day(10), amount=-500, fee=0, tax=0,
               description="Withdraw"),
        ])
        self.seed_market("SYM", [(day(60), 100.0), (day(30), 110.0), (day(0), 110.0)])

        s = analytics.summary()
        # 1100 holdings + (1000 - 500) cash.
        self.assertAlmostEqual(s["total_value"], 1600.0, places=6)
        self.assertAlmostEqual(s["cash"], 500.0, places=6)
        self.assertAlmostEqual(s["invested"], 1500.0, places=6)
        self.assertAlmostEqual(s["pnl"], 100.0, places=6)
        self.assertAlmostEqual(s["risk"]["total_return"], 0.1, places=6)
        self.assertAlmostEqual(s["periods"]["ALL"]["return"], 0.1, places=6)
        self.assertAlmostEqual(s["income"]["deposits"], 2000.0, places=6)
        self.assertAlmostEqual(s["income"]["withdrawals"], -500.0, places=6)
        self.assertFalse(any("negative" in w.lower() for w in s["warnings"]))

    def test_risk_metrics_drawdown_volatility_and_risk_free(self) -> None:
        self.add_rows([deposit(60, 1000), buy(60, "SYM", 10, 100, -1000)])
        self.add_prices("SYM", [
            (day(60), 100.0), (day(41), 100.0), (day(40), 120.0),
            (day(21), 120.0), (day(20), 90.0), (day(0), 90.0),
        ])
        s = analytics.summary()
        self.assertAlmostEqual(s["total_value"], 900.0, places=6)
        self.assertAlmostEqual(s["risk"]["total_return"], -0.1, places=6)
        self.assertAlmostEqual(s["risk"]["max_drawdown"], -0.25, places=6)
        self.assertGreater(s["risk"]["volatility"], 0.0)
        self.assertAlmostEqual(s["risk"]["cagr"], 0.9 ** (365.0 / 60.0) - 1.0, places=6)
        vol = s["risk"]["volatility"]
        self.assertAlmostEqual(s["risk"]["sharpe"], s["risk"]["cagr"] / vol, places=6)

        db.set_meta("risk_free", "0.02")
        db.bump_version()
        s2 = analytics.summary()
        self.assertAlmostEqual(s2["risk"]["sharpe"], (s2["risk"]["cagr"] - 0.02) / vol, places=6)

    def test_modes_auto_full_and_holdings(self) -> None:
        self.add_rows([deposit(30, 1500), buy(30, "SYM", 10, 100, -1000)])
        self.seed_market("SYM", [(day(30), 100.0), (day(10), 120.0), (day(0), 120.0)])

        auto = analytics.summary()
        self.assertEqual(auto["mode"], "full")
        self.assertAlmostEqual(auto["total_value"], 1200.0 + 500.0, places=6)
        self.assertAlmostEqual(auto["cash"], 500.0, places=6)
        self.assertAlmostEqual(auto["holdings_value"], 1200.0, places=6)
        self.assertAlmostEqual(auto["pnl"], 200.0, places=6)

        db.set_meta("include_cash", "on")
        db.bump_version()
        on = analytics.summary()
        self.assertEqual(on["mode"], "full")
        self.assertAlmostEqual(on["total_value"], 1700.0, places=6)

        db.set_meta("include_cash", "off")
        db.bump_version()
        off = analytics.summary()
        self.assertEqual(off["mode"], "holdings")
        self.assertAlmostEqual(off["total_value"], 1200.0, places=6)
        self.assertAlmostEqual(off["cash"], 0.0, places=6)
        self.assertAlmostEqual(off["invested"], 1000.0, places=6)
        self.assertAlmostEqual(off["pnl"], 200.0, places=6)
        self.assertAlmostEqual(off["periods"]["ALL"]["return"], 0.2, places=6)

    def test_no_deposits_defaults_to_holdings_mode(self) -> None:
        self.add_rows([buy(30, "SYM", 10, 100, -1000)])
        self.seed_market("SYM", [(day(30), 100.0), (day(10), 120.0), (day(0), 120.0)])
        s = analytics.summary()
        self.assertEqual(s["mode"], "holdings")
        self.assertFalse(s["income"]["deposits"])
        self.assertAlmostEqual(s["total_value"], 1200.0, places=6)
        self.assertAlmostEqual(s["invested"], 1000.0, places=6)
        self.assertAlmostEqual(s["periods"]["ALL"]["return"], 0.2, places=6)
        self.assertTrue(any("holdings-only" in w for w in s["warnings"]))

    def test_income_dividends_interest_fees_and_realized_pnl(self) -> None:
        self.add_rows([
            deposit(40, 2000),
            buy(40, "SYM", 10, 100, -1000),
            tx("DEFAULT", "DIVIDEND", date=day(20), category="CASH", symbol="SYM",
               shares=10, amount=8.49, fee=0, tax=1.27, description="Dividend"),
            tx("DEFAULT", "INTEREST_PAYMENT", date=day(15), category="CASH",
               amount=2.5, fee=0, tax=0, description="Interest"),
            tx("DEFAULT", "SELL", date=day(10), category="TRADING", symbol="SYM",
               shares=2, price=110, amount=220, fee=1, tax=0),
        ])
        self.seed_market("SYM", [(day(40), 100.0), (day(20), 110.0), (day(0), 110.0)])
        s = analytics.summary()
        self.assertAlmostEqual(s["income"]["dividends"], 7.22, places=9)
        self.assertAlmostEqual(s["income"]["interest"], 2.5, places=9)
        self.assertAlmostEqual(s["income"]["income"], 7.22 + 2.5, places=9)
        self.assertEqual(s["income"]["fees"], -1.0)
        self.assertEqual(s["income"]["taxes"], -1.27)
        # Sold 2 shares bought at 100 for 219 net: realized PnL = 19.
        self.assertAlmostEqual(s["income"]["realized"], 19.0, places=6)
        # Cash: 2000 - 1000 + 7.22 + 2.5 + 219 = 1228.72
        self.assertAlmostEqual(s["cash"], 1228.72, places=6)
        # Holdings: 8 shares * 110 = 880; total = 2108.72
        self.assertAlmostEqual(s["total_value"], 2108.72, places=6)


class FxAndSplitTest(TempDbTestCase):
    def test_usd_prices_converted_with_fx_rates(self) -> None:
        db.upsert_fx([
            {"date": day(40), "currency": "USD", "rate": 1.25},
            {"date": day(20), "currency": "USD", "rate": 1.10},
        ])
        db.bump_version()
        self.add_rows([
            deposit(40, 1000),
            buy(40, "USDSTK", 10, 100, -1000, asset_class="STOCK",
                original_amount=-1000, original_currency="USD", fx_rate=1.25),
        ])
        # The CSV bought 10 shares at 100 USD with USD/EUR = 1.25 => 800 EUR.
        with db.db() as conn:
            conn.execute("UPDATE transactions SET amount = -800, cash_flow = -800 WHERE symbol = 'USDSTK'")
        db.upsert_instrument("USDSTK", currency="USD", yahoo_symbol="STUB-USDSTK",
                             status="manual", confidence=1.0, resolved_name="USD Stock")
        self.add_prices("USDSTK", [(day(40), 100.0), (day(20), 125.0), (day(0), 125.0)], currency="USD")
        db.bump_version()

        s = analytics.summary()
        # 10 shares * 125 USD / 1.10 USD-per-EUR = 1136.36 EUR, plus 200 EUR cash.
        expected_holdings = 10 * 125.0 / 1.10
        self.assertAlmostEqual(s["holdings_value"], expected_holdings, places=4)
        self.assertAlmostEqual(s["cash"], 200.0, places=6)
        self.assertAlmostEqual(s["total_value"], expected_holdings + 200.0, places=4)
        expected_return = (expected_holdings + 200.0) / 1000.0 - 1.0
        self.assertAlmostEqual(s["risk"]["total_return"], expected_return, places=4)

        h = analytics.holdings_table(analytics.build_model())[0]
        self.assertEqual(h["currency"], "USD")
        self.assertAlmostEqual(h["price_native"], 125.0)
        self.assertAlmostEqual(h["price_eur"], 125.0 / 1.10, places=4)
        self.assertAlmostEqual(h["market_value"], expected_holdings, places=4)
        self.assertAlmostEqual(h["cost"], 800.0)
        self.assertAlmostEqual(h["pnl"], expected_holdings - 800.0, places=4)

    def test_split_event_scales_position_without_double_counting_csv_split(self) -> None:
        split_day = day(40)
        buy_day = day(90)
        self.add_rows([
            deposit(90, 900),
            buy(90, "SPL", 1, 900, -900),
            tx("DEFAULT", "SPLIT", date=split_day, category="CORPORATE_ACTION",
               symbol="SPL", shares=10, price=0, amount=0,
               description="Stock split 10:1 — SPL (new share count 10)"),
        ])
        self.seed_market("SPL", [(buy_day, 900.0), (day(41), 900.0), (split_day, 100.0), (day(0), 100.0)])
        db.replace_splits("SPL", [{"date": split_day, "ratio": 10.0}])
        db.bump_version()

        s = analytics.summary()
        self.assertAlmostEqual(s["total_value"], 1000.0, places=6)
        self.assertAlmostEqual(s["cash"], 0.0, places=6)
        self.assertAlmostEqual(s["risk"]["total_return"], 1000.0 / 900.0 - 1.0, places=6)

        h = analytics.holdings_table(analytics.build_model())[0]
        self.assertAlmostEqual(h["shares"], 10.0, places=8)
        self.assertAlmostEqual(h["market_value"], 1000.0, places=6)
        self.assertAlmostEqual(h["cost"], 900.0, places=6)
        self.assertAlmostEqual(h["pnl"], 100.0, places=6)

    def test_csv_split_is_applied_when_no_yahoo_split_event_exists(self) -> None:
        split_day = day(40)
        buy_day = day(90)
        self.add_rows([
            deposit(90, 900),
            buy(90, "SPL", 1, 900, -900),
            tx("DEFAULT", "SPLIT", date=split_day, category="CORPORATE_ACTION",
               symbol="SPL", shares=10, price=0, amount=0,
               description="Stock split 10:1 — SPL"),
        ])
        self.seed_market("SPL", [(buy_day, 900.0), (day(41), 900.0), (split_day, 100.0), (day(0), 100.0)])

        s = analytics.summary()
        self.assertAlmostEqual(s["total_value"], 1000.0, places=6)
        self.assertAlmostEqual(s["risk"]["total_return"], 1000.0 / 900.0 - 1.0, places=6)
        h = analytics.holdings_table(analytics.build_model())[0]
        self.assertAlmostEqual(h["shares"], 10.0, places=8)
        self.assertAlmostEqual(h["market_value"], 1000.0, places=6)


class MirrorReceiptTest(TempDbTestCase):
    def test_repeated_free_receipt_matching_held_position_is_not_added(self) -> None:
        receipt_day = day(30)
        self.add_rows([
            deposit(60, 1000),
            buy(60, "SYM", 10, 100, -1000),
            tx("DEFAULT", "FREE_RECEIPT", date=receipt_day, category="DELIVERY",
               asset_class="STOCK", symbol="SYM", shares=10, price=0, amount=0,
               fee=0, tax=0, description="FREE_RECEIPT SYM", transaction_id="FR-1"),
            tx("DEFAULT", "FREE_RECEIPT", date=receipt_day, category="DELIVERY",
               asset_class="STOCK", symbol="SYM", shares=10, price=0, amount=0,
               fee=0, tax=0, description="FREE_RECEIPT SYM", transaction_id="FR-2"),
            # A genuine one-off in-kind receipt on a new symbol still counts.
            tx("DEFAULT", "FREE_RECEIPT", date=receipt_day, category="DELIVERY",
               asset_class="STOCK", symbol="BONUS", shares=5, price=0, amount=0,
               fee=0, tax=0, description="FREE_RECEIPT BONUS", transaction_id="FR-3"),
        ])
        self.seed_market("SYM", [(day(60), 100.0), (day(30), 110.0), (day(0), 110.0)])
        self.seed_market("BONUS", [(day(30), 20.0), (day(0), 20.0)])

        s = analytics.summary()
        # 10 SYM (not 30) + 5 BONUS at zero cost.
        self.assertAlmostEqual(s["holdings_value"], 10 * 110.0 + 5 * 20.0, places=6)
        self.assertAlmostEqual(s["total_value"], 1200.0, places=6)
        holdings = {r["symbol"]: r for r in analytics.holdings_table(analytics.build_model())}
        self.assertAlmostEqual(holdings["SYM"]["shares"], 10.0, places=9)
        self.assertAlmostEqual(holdings["BONUS"]["shares"], 5.0, places=9)

    def test_single_free_receipt_matching_position_still_counts(self) -> None:
        self.add_rows([
            deposit(60, 1000),
            buy(60, "SYM", 10, 100, -1000),
            tx("DEFAULT", "FREE_RECEIPT", date=day(30), category="DELIVERY",
               asset_class="STOCK", symbol="SYM", shares=10, price=0, amount=0,
               fee=0, tax=0, description="Stock dividend"),
        ])
        self.seed_market("SYM", [(day(60), 100.0), (day(30), 110.0), (day(0), 110.0)])
        holdings = {r["symbol"]: r for r in analytics.holdings_table(analytics.build_model())}
        self.assertAlmostEqual(holdings["SYM"]["shares"], 20.0, places=9)


class BucketsTest(TempDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_rows([
            deposit(40, 10000),
            buy(40, "CTO1", 10, 100, -1000),
            deposit(40, 3000, account="PEA"),
            buy(40, "PEA1", 5, 100, -500, account="PEA"),
            tx("DEFAULT", "BUY", date=day(40), category="TRADING", asset_class="CRYPTO",
               name="Bitcoin", symbol="BTC", shares=0.04, price=20000,
               amount=-800, fee=0, tax=0),
        ])
        self.set_instrument("CTO1", "STUB-CTO1", name="CTO Stock")
        self.set_instrument("PEA1", "STUB-PEA1", name="PEA Stock")
        self.set_instrument("BTC", "BTC-EUR", name="Bitcoin EUR")
        self.add_prices("CTO1", [(day(40), 100.0), (day(20), 110.0), (day(0), 110.0)])
        self.add_prices("PEA1", [(day(40), 100.0), (day(20), 120.0), (day(0), 120.0)])
        self.add_prices("BTC", [(day(40), 20000.0), (day(20), 25000.0), (day(0), 25000.0)])
        db.bump_version()

    def test_bucket_values_pnl_and_allocation(self) -> None:
        s = analytics.summary()
        self.assertAlmostEqual(s["total_value"], 13400.0, places=6)
        self.assertEqual(set(s["buckets"]), {"CTO", "PEA", "BTC"})

        cto, pea, btc = s["buckets"]["CTO"], s["buckets"]["PEA"], s["buckets"]["BTC"]
        self.assertAlmostEqual(cto["value"], 9300.0, places=6)   # 1100 stock + 8200 cash
        self.assertAlmostEqual(pea["value"], 3100.0, places=6)   # 600 stock + 2500 cash
        self.assertAlmostEqual(btc["value"], 1000.0, places=6)   # 0.04 * 25000
        self.assertAlmostEqual(cto["invested"], 9200.0, places=6)
        self.assertAlmostEqual(pea["invested"], 3000.0, places=6)
        self.assertAlmostEqual(btc["invested"], 800.0, places=6)
        self.assertAlmostEqual(cto["pnl"], 100.0, places=6)
        self.assertAlmostEqual(pea["pnl"], 100.0, places=6)
        self.assertAlmostEqual(btc["pnl"], 200.0, places=6)
        self.assertAlmostEqual(s["pnl"], cto["pnl"] + pea["pnl"] + btc["pnl"], places=6)
        self.assertAlmostEqual(cto["value"] + pea["value"] + btc["value"], s["total_value"], places=6)
        for bucket in (cto, pea, btc):
            self.assertIn("ALL", bucket["periods"])
            self.assertIn("1Y", bucket["periods"])
            self.assertIn("max_drawdown", bucket["risk"])

        self.assertEqual(s["allocation"]["by_bucket"], {
            "CTO": cto["value"], "PEA": pea["value"], "BTC": btc["value"],
        })
        self.assertAlmostEqual(s["allocation"]["by_asset"]["CASH"], 10700.0, places=6)

    def test_holdings_rows_carry_bucket_labels(self) -> None:
        rows = analytics.holdings_table(analytics.build_model())
        by_symbol = {row["symbol"]: row for row in rows}
        self.assertEqual(set(by_symbol), {"CTO1", "PEA1", "BTC"})
        self.assertEqual(by_symbol["CTO1"]["bucket"], "CTO")
        self.assertEqual(by_symbol["PEA1"]["bucket"], "PEA")
        self.assertEqual(by_symbol["BTC"]["bucket"], "BTC")
        self.assertAlmostEqual(by_symbol["CTO1"]["market_value"], 1100.0)
        self.assertAlmostEqual(by_symbol["PEA1"]["market_value"], 600.0)
        self.assertAlmostEqual(by_symbol["BTC"]["market_value"], 1000.0)
        self.assertEqual(by_symbol["BTC"]["asset_class"], "CRYPTO")


class PerformanceAndCompareTest(TempDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_rows([deposit(60, 1000), buy(60, "SYM", 10, 100, -1000)])
        prices = []
        for n in range(60, -1, -1):
            if n >= 31:
                price = 100.0
            elif n >= 2:
                price = 110.0
            elif n == 1:
                price = 121.0
            else:
                price = 125.0
            prices.append((day(n), price))
        self.seed_market("SYM", prices)

    def test_performance_chart_matches_period_table(self) -> None:
        s = analytics.summary()
        self.assertAlmostEqual(s["risk"]["total_return"], 0.25, places=6)
        for period in analytics.PERIODS:
            with self.subTest(period=period):
                perf = analytics.performance(period)
                self.assertEqual(perf["period"], period)
                series = perf["series"]
                self.assertGreaterEqual(len(series), 1)
                self.assertAlmostEqual(series[0]["value"], 100.0, places=9)
                chart_return = series[-1]["value"] / series[0]["value"] - 1.0
                table = s["periods"][period]["return"]
                self.assertAlmostEqual(chart_return, table, places=9)
                self.assertEqual(perf["partial"], s["periods"][period]["partial"])
                if period != "1D":
                    self.assertEqual(perf["end"], TODAY.isoformat())
        # 1D is the latest close-to-close move: 125 / 121 - 1.
        self.assertAlmostEqual(s["periods"]["1D"]["return"], 125.0 / 121.0 - 1.0, places=9)

    def test_annual_returns_partition_the_history(self) -> None:
        rows = analytics.summary()["annual_returns"]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["year"], (TODAY - timedelta(days=60)).year)
        self.assertEqual(rows[-1]["year"], TODAY.year)
        compounded = 1.0
        for row in rows:
            self.assertIn("portfolio", row)
            self.assertIn("benchmark", row)
            self.assertIsNone(row["benchmark"])
            if row["portfolio"] is not None:
                compounded *= 1.0 + row["portfolio"]
        self.assertAlmostEqual(compounded - 1.0, 0.25, places=6)

    def _stub_benchmark(self, ticker: str, currency: str = "EUR"):
        dates = [(TODAY - timedelta(days=n)).isoformat() for n in range(60, -1, -1)]
        closes = [100.0 + 20.0 * (60 - n) / 60.0 for n in range(60, -1, -1)]
        points = [{"date": d, "close": c, "adj_close": c, "raw_close": c, "currency": currency}
                  for d, c in zip(dates, closes)]
        resolved = {
            "symbol": "BENCH-" + ticker, "name": "Benchmark " + ticker, "exchange": "Test",
            "status": "resolved", "confidence": 1.0, "alternatives": [],
        }
        chart = {
            "symbol": resolved["symbol"], "name": resolved["name"], "currency": currency,
            "exchange": "Test", "points": points, "splits": [], "dividends": [],
        }

        def fake_chart(symbol: str, start: date, end: date) -> dict:
            self.assertEqual(symbol, resolved["symbol"])
            return chart

        return resolved, fake_chart

    def test_compare_contract_and_consistency_across_periods(self) -> None:
        resolved, fake_chart = self._stub_benchmark("BENCH")
        reset_caches()
        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", side_effect=fake_chart):
            result = analytics.compare("BENCH", "ALL")
            self.assertFalse(result["empty"])
            self.assertEqual(result["benchmark"]["symbol"], "BENCH-BENCH")
            self.assertEqual(result["benchmark"]["currency"], "EUR")
            self.assertEqual(result["benchmark"]["latest"], 120.0)
            self.assertAlmostEqual(result["periods"]["ALL"]["portfolio"], 0.25, places=6)
            self.assertAlmostEqual(result["periods"]["ALL"]["benchmark"], 0.20, places=6)
            self.assertAlmostEqual(result["periods"]["ALL"]["diff"], 0.05, places=6)
            self.assertFalse(result["periods"]["ALL"]["partial"])
            self.assertTrue(result["periods"]["1Y"]["partial"])
            self.assertAlmostEqual(result["periods"]["1Y"]["benchmark"], 0.20, places=6)
            self.assertEqual(result["periods"]["1Y"]["end"], TODAY.isoformat())

            stats = result["stats"]
            self.assertAlmostEqual(stats["portfolio"]["total_return"], 0.25, places=6)
            self.assertAlmostEqual(stats["benchmark"]["total_return"], 0.20, places=6)
            self.assertIsNotNone(stats["portfolio"]["cagr"])
            self.assertIsNotNone(stats["benchmark"]["cagr"])
            self.assertIsNotNone(stats["portfolio"]["volatility"])
            self.assertIsNotNone(stats["benchmark"]["volatility"])
            self.assertIsNotNone(stats["portfolio"]["max_drawdown"])
            self.assertIsNotNone(stats["benchmark"]["max_drawdown"])
            self.assertIsNotNone(stats["correlation"])
            self.assertIsNotNone(stats["beta"])
            self.assertIsNotNone(stats["tracking_error"])
            self.assertTrue(-1.0 <= stats["correlation"] <= 1.0)

            series = result["series"]
            self.assertAlmostEqual(series["portfolio"][0], 100.0)
            self.assertAlmostEqual(series["benchmark"][0], 100.0)
            self.assertAlmostEqual(series["portfolio"][-1] / 100.0 - 1.0, 0.25, places=6)
            self.assertAlmostEqual(series["benchmark"][-1] / 100.0 - 1.0, 0.20, places=6)
            self.assertEqual(len(series["dates"]), len(series["portfolio"]))
            self.assertEqual(len(series["dates"]), len(series["benchmark"]))

            annual = result["annual_returns"]
            self.assertTrue(annual)
            for row in annual:
                self.assertIsNotNone(row["benchmark"])

            for period in analytics.PERIODS:
                with self.subTest(period=period):
                    period_result = analytics.compare("BENCH", period)
                    row = period_result["periods"][period]
                    chart = period_result["series"]
                    chart_port = chart["portfolio"][-1] / chart["portfolio"][0] - 1.0
                    chart_bench = chart["benchmark"][-1] / chart["benchmark"][0] - 1.0
                    self.assertAlmostEqual(chart_port, row["portfolio"], places=9)
                    self.assertAlmostEqual(chart_bench, row["benchmark"], places=9)
                    self.assertAlmostEqual(row["diff"], row["portfolio"] - row["benchmark"], places=9)
                    self.assertAlmostEqual(period_result["stats"]["portfolio"]["total_return"], row["portfolio"], places=9)
                    self.assertAlmostEqual(period_result["stats"]["benchmark"]["total_return"], row["benchmark"], places=9)
                    self.assertEqual(period_result["period"], period)

    def test_compare_converts_benchmark_currency_to_eur(self) -> None:
        resolved, fake_chart = self._stub_benchmark("BENCHUSD", currency="USD")
        # Our stub chart is in USD at 125..150; with USD/EUR = 1.25 it is
        # worth 100..120 EUR and still returns +20% in EUR.
        fx_rows = []
        for n in range(60, -1, -1):
            d = (TODAY - timedelta(days=n)).isoformat()
            fx_rows.append({"date": d, "currency": "USD", "rate": 1.25})
        db.upsert_fx(fx_rows)
        db.bump_version()
        reset_caches()
        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", side_effect=fake_chart):
            result = analytics.compare("BENCHUSD", "ALL")
        self.assertEqual(result["benchmark"]["currency"], "USD")
        self.assertAlmostEqual(result["periods"]["ALL"]["benchmark"], 0.20, places=6)
        self.assertAlmostEqual(result["stats"]["benchmark"]["total_return"], 0.20, places=6)

    def test_compare_rejects_unknown_benchmark_and_empty_portfolio(self) -> None:
        reset_caches()
        with mock.patch.object(market, "resolve_ticker", return_value={"symbol": "", "status": "unresolved"}):
            with self.assertRaises(ValueError):
                analytics.compare("NOPE", "1Y")

        db.delete_all_data()
        reset_caches()
        self.assertTrue(analytics.summary()["empty"])
        self.assertTrue(analytics.performance("1Y")["empty"])
        self.assertTrue(analytics.compare("BENCH", "1Y")["empty"])
        self.assertEqual(analytics.annual_returns(analytics.build_model()), [])

    def test_compare_rejects_unknown_scope(self) -> None:
        resolved, fake_chart = self._stub_benchmark("BENCH")
        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", side_effect=fake_chart):
            with self.assertRaisesRegex(ValueError, "Unknown portfolio scope"):
                analytics.compare("BENCH", "ALL", "invalid")


class CompareScopeTest(TempDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_rows([
            deposit(60, 1500),
            buy(60, "CTO", 10, 100, -1000),
            deposit(60, 1000, account="PEA"),
            buy(60, "PEA", 10, 100, -1000, account="PEA"),
            buy(60, "BTC", 1, 500, -500, asset_class="CRYPTO"),
        ])
        for symbol, values in (
            ("CTO", (100.0, 110.0, 120.0)),
            ("PEA", (100.0, 110.0, 130.0)),
            ("BTC", (500.0, 500.0, 1000.0)),
        ):
            self.seed_market(symbol, [
                (day(60), values[0]), (day(30), values[1]), (day(0), values[2]),
            ])

    def _stub_benchmark(self):
        dates = [(TODAY - timedelta(days=n)).isoformat() for n in range(60, -1, -1)]
        closes = [100.0 + 20.0 * (60 - n) / 60.0 for n in range(60, -1, -1)]
        points = [{"date": d, "close": c, "adj_close": c, "raw_close": c, "currency": "EUR"}
                  for d, c in zip(dates, closes)]
        resolved = {"symbol": "BENCH.X", "name": "Benchmark", "exchange": "Test",
                    "status": "resolved", "confidence": 1.0, "alternatives": []}
        chart = {"symbol": "BENCH.X", "name": "Benchmark", "currency": "EUR",
                 "exchange": "Test", "points": points, "splits": [], "dividends": []}
        return resolved, chart

    def test_compare_scopes_select_expected_portfolio(self) -> None:
        resolved, chart = self._stub_benchmark()
        expected = {
            "all": ("all", "Portfolio", ["cto", "pea", "btc"], 0.40),
            "cto": ("cto", "CTO", ["cto"], 0.20),
            "pea": ("pea", "PEA", ["pea"], 0.30),
            "btc": ("btc", "BTC", ["btc"], 1.00),
            "cto,pea": ("cto,pea", "CTO + PEA", ["cto", "pea"], 0.25),
            "cto,btc": ("cto,btc", "CTO + BTC", ["cto", "btc"], 2200.0 / 1500.0 - 1.0),
            "pea,btc": ("pea,btc", "PEA + BTC", ["pea", "btc"], 2300.0 / 1500.0 - 1.0),
            "cto,pea,btc": ("all", "Portfolio", ["cto", "pea", "btc"], 0.40),
            "cto_pea": ("cto,pea", "CTO + PEA", ["cto", "pea"], 0.25),
        }
        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", return_value=chart):
            for scope, (scope_id, label, scopes, value) in expected.items():
                with self.subTest(scope=scope):
                    result = analytics.compare("BENCH", "ALL", scope)
                    self.assertEqual(result["scope"], scope_id)
                    self.assertEqual(result["scope_label"], label)
                    self.assertEqual(result["scopes"], scopes)
                    self.assertAlmostEqual(result["periods"]["ALL"]["portfolio"], value, places=6)
                    self.assertAlmostEqual(
                        result["series"]["portfolio"][-1] / 100.0 - 1.0, value, places=6
                    )
                    self.assertAlmostEqual(
                        result["stats"]["portfolio"]["total_return"], value, places=6
                    )

    def test_cto_pea_compare_includes_component_and_sum_lines(self) -> None:
        resolved, chart = self._stub_benchmark()
        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", return_value=chart):
            result = analytics.compare("BENCH", "ALL", "cto_pea")

        series = result["series"]
        components = {item["key"]: item for item in series["components"]}
        self.assertEqual(set(components), {"cto", "pea"})
        self.assertEqual(components["cto"]["label"], "CTO")
        self.assertEqual(components["pea"]["label"], "PEA")
        for component in components.values():
            self.assertEqual(len(component["values"]), len(series["dates"]))
        self.assertAlmostEqual(components["cto"]["values"][-1] / 100.0 - 1.0, 0.20, places=6)
        self.assertAlmostEqual(components["pea"]["values"][-1] / 100.0 - 1.0, 0.30, places=6)
        self.assertAlmostEqual(series["portfolio"][-1] / 100.0 - 1.0, 0.25, places=6)
        self.assertEqual(len(series["dates"]), len(series["portfolio"]))
        self.assertEqual(len(series["dates"]), len(series["benchmark"]))
        compounded = 1.0
        for row in result["annual_returns"]:
            if row["portfolio"] is not None:
                compounded *= 1.0 + row["portfolio"]
        self.assertAlmostEqual(compounded - 1.0, 0.25, places=6)

    def test_component_lines_cover_any_selected_composition(self) -> None:
        resolved, chart = self._stub_benchmark()
        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", return_value=chart):
            combined = analytics.compare("BENCH", "ALL", "cto,btc")
            single = analytics.compare("BENCH", "ALL", "cto")

        self.assertEqual([item["key"] for item in combined["series"]["components"]], ["cto", "btc"])
        self.assertAlmostEqual(
            combined["series"]["components"][0]["values"][-1] / 100.0 - 1.0, 0.20, places=6
        )
        self.assertAlmostEqual(
            combined["series"]["components"][1]["values"][-1] / 100.0 - 1.0, 1.00, places=6
        )
        self.assertEqual(single["series"]["components"], [])

    def test_short_benchmark_rebases_chart_and_returns_together(self):
        resolved, chart = self._stub_benchmark()
        chart["points"] = chart["points"][-20:]
        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", return_value=chart):
            result = analytics.compare("BENCH", "1Y", "cto,btc")
        series = result["series"]
        self.assertEqual(result["start"], day(19))
        for side in ("portfolio", "benchmark"):
            self.assertAlmostEqual(series[side][0], 100)
            change = series[side][-1] / 100 - 1
            self.assertAlmostEqual(result["periods"]["1Y"][side], change)
            self.assertAlmostEqual(result["stats"][side]["total_return"], change)


class CompareScopeInceptionTest(TempDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_rows([
            deposit(90, 1000),
            buy(90, "CTO", 10, 100, -1000),
            deposit(30, 1000, account="PEA"),
            buy(30, "PEA", 10, 100, -1000, account="PEA"),
        ])
        self.seed_market("CTO", [(day(90), 100.0), (day(0), 120.0)])
        self.seed_market("PEA", [(day(30), 100.0), (day(0), 110.0)])

    def _stub_benchmark(self):
        dates = [(TODAY - timedelta(days=n)).isoformat() for n in range(120, -1, -1)]
        closes = [100.0 + 10.0 * (120 - n) / 120.0 for n in range(120, -1, -1)]
        points = [{"date": d, "close": c, "adj_close": c, "raw_close": c, "currency": "EUR"}
                  for d, c in zip(dates, closes)]
        resolved = {"symbol": "BENCH.X", "name": "Benchmark", "exchange": "Test",
                    "status": "resolved", "confidence": 1.0, "alternatives": []}
        chart = {"symbol": "BENCH.X", "name": "Benchmark", "currency": "EUR",
                 "exchange": "Test", "points": points, "splits": [], "dividends": []}
        return resolved, chart

    def test_longer_period_starts_at_selected_portfolio_first_data_point(self) -> None:
        resolved, chart = self._stub_benchmark()
        with mock.patch.object(market, "resolve_ticker", return_value=resolved), \
             mock.patch.object(market, "fetch_chart", return_value=chart):
            pea = analytics.compare("BENCH", "1Y", "pea")
            cto = analytics.compare("BENCH", "1Y", "cto")
            both = analytics.compare("BENCH", "1Y", "pea,cto")

        self.assertEqual(pea["start"], day(30))
        self.assertEqual(pea["periods"]["1Y"]["start"], day(30))
        self.assertTrue(pea["periods"]["1Y"]["partial"])
        self.assertAlmostEqual(pea["periods"]["1Y"]["portfolio"], 0.10, places=6)
        self.assertAlmostEqual(pea["series"]["portfolio"][0], 100.0, places=9)

        self.assertEqual(cto["start"], day(90))
        self.assertEqual(cto["periods"]["1Y"]["start"], day(90))
        self.assertAlmostEqual(cto["periods"]["1Y"]["portfolio"], 0.20, places=6)
        self.assertAlmostEqual(cto["series"]["portfolio"][0], 100.0, places=9)

        self.assertEqual(both["start"], day(90))
        self.assertEqual(both["periods"]["1Y"]["start"], day(90))
        series = both["series"]
        pea_values = series["components"][1]["values"]
        first = series["dates"].index(day(30))
        self.assertEqual(pea_values[:first], [None] * first)
        self.assertAlmostEqual(pea_values[first], 100.0)

    def test_empty_bucket_has_no_return(self):
        result = analytics.compare("BENCH", "1Y", "btc")
        self.assertTrue(result["empty"])
        self.assertEqual(result["error"], "No BTC history.")


if __name__ == "__main__":
    unittest.main()
