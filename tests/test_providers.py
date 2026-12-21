import os
import unittest
import urllib.parse
from unittest.mock import patch

from portfolio import fundamentals


def years(count=6, start=2018):
    return list(range(start, start + count))


def make_build_rows(count=6):
    rows = []
    for i, year in enumerate(years(count)):
        revenue = 100 * 1.1 ** i
        fcf = 20 * 1.1 ** i
        rows.append({
            "end": f"{year}-12-31",
            "revenue": revenue,
            "gross_profit": 60 * 1.1 ** i,
            "sbc": 2,
            "cfo": 30 * 1.1 ** i,
            "capex": 10 * 1.1 ** i,
            "fcf": fcf,
            "ebit": 20,
            "pretax": 10,
            "tax": 2,
            "equity": 60,
            "net_debt": 40,
            "capital": 100,
            "shares": 100 - i,
            "sbc": 2,
        })
    return rows


class ProviderAdapterTests(unittest.TestCase):
    def tearDown(self):
        fundamentals._alpha_company.cache_clear()
        fundamentals._fmp_company.cache_clear()
        fundamentals._eodhd_company.cache_clear()
        fundamentals._yahoo_company.cache_clear()

    def assert_sample_summary(self, summary, count=6):
        self.assertAlmostEqual(summary["revenue_growth"], 10)
        self.assertAlmostEqual(summary["fcf_growth"], 10)
        self.assertAlmostEqual(summary["roic"], 16)
        self.assertAlmostEqual(summary["margin"], 20)
        self.assertAlmostEqual(summary["net_debt_fcf"], 40 / (20 * 1.1 ** (count - 1)))
        self.assertAlmostEqual(summary["share_change"], 100 * ((100 - (count - 1)) / 100 - 1))

    def test_build_analysis_handles_short_history_and_warns(self):
        result = fundamentals.build_analysis(
            make_build_rows(4), name="Short", ticker="SHORT", source="test", currency="USD"
        )
        self.assertEqual(result["summary_years"]["revenue_growth"], 3)
        self.assertAlmostEqual(result["summary"]["revenue_growth"], 10)
        self.assertEqual(result["summary_years"]["margin"], 4)
        self.assertEqual(result["summary_years"]["roic"], 3)
        self.assertIsNone(result["cagrs"]["revenue"]["5"])
        self.assertTrue(any("fewer than five" in message for message in result["warnings"]))

    def test_alpha_vantage_adapter(self):
        income, balance, cash = [], [], []
        for i, year in enumerate(years()):
            end = f"{year}-12-31"
            income.append({
                "fiscalDateEnding": end,
                "reportedCurrency": "USD",
                "totalRevenue": str(100 * 1.1 ** i),
                "grossProfit": str(60 * 1.1 ** i),
                "ebit": "20",
                "incomeBeforeTax": "10",
                "incomeTaxExpense": "2",
                "netIncome": "10",
                "reportedEPS": "1",
            })
            balance.append({
                "fiscalDateEnding": end,
                "reportedCurrency": "USD",
                "totalStockholderEquity": "60",
                "cashAndCashEquivalentsAtCarryingValue": "5",
                "currentDebt": "15",
                "longTermDebt": "30",
                "commonStockSharesOutstanding": str(100 - i),
            })
            cash.append({
                "fiscalDateEnding": end,
                "reportedCurrency": "USD",
                "operatingCashflow": str(30 * 1.1 ** i),
                "capitalExpenditures": str(-10 * 1.1 ** i),
                "stockBasedCompensation": "2",
            })
        fixtures = {
            "INCOME_STATEMENT": {"annualReports": list(reversed(income))},
            "BALANCE_SHEET": {"annualReports": list(reversed(balance))},
            "CASH_FLOW": {"annualReports": list(reversed(cash))},
            "OVERVIEW": {"Name": "Sample Corp", "Currency": "USD"},
        }

        def fake_get(url):
            function = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["function"][0]
            return fixtures[function]

        with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": "test-key"}), \
                patch.object(fundamentals, "_get_json", side_effect=fake_get), \
                patch.object(fundamentals.time, "sleep", lambda _: None):
            result = fundamentals.lookup("TEST", "alphavantage")
        self.assertEqual(result["source"], "alphavantage")
        self.assertEqual(result["name"], "Sample Corp")
        self.assertEqual(result["currency"], "USD")
        self.assertEqual(len(result["years"]), 5)
        self.assert_sample_summary(result["summary"])

    def test_alpha_vantage_paces_requests_and_handles_rate_limit(self):
        burst = {
            "Information": (
                "Thank you for using Alpha Vantage! Please consider spreading out "
                "your free API requests more sparingly (1 request per second)."
            )
        }
        income = {"annualReports": [
            {"fiscalDateEnding": "2024-12-31", "reportedCurrency": "USD",
             "totalRevenue": "100", "reportedEPS": "1"},
            {"fiscalDateEnding": "2023-12-31", "reportedCurrency": "USD",
             "totalRevenue": "90", "reportedEPS": "0.9"},
        ]}
        balance = {"annualReports": [
            {"fiscalDateEnding": "2024-12-31", "reportedCurrency": "USD",
             "totalStockholderEquity": "50", "commonStockSharesOutstanding": "10"},
            {"fiscalDateEnding": "2023-12-31", "reportedCurrency": "USD",
             "totalStockholderEquity": "45", "commonStockSharesOutstanding": "11"},
        ]}
        cash = {"annualReports": [
            {"fiscalDateEnding": "2024-12-31", "reportedCurrency": "USD",
             "operatingCashflow": "20", "capitalExpenditures": "5"},
            {"fiscalDateEnding": "2023-12-31", "reportedCurrency": "USD",
             "operatingCashflow": "18", "capitalExpenditures": "5"},
        ]}
        overview = {"Name": "Paced Corp", "Currency": "USD"}
        sleeps = []
        with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": "test-key"}), \
                patch.object(fundamentals, "_get_json",
                             side_effect=[burst, income, balance, cash, overview]) as get_json, \
                patch.object(fundamentals.time, "sleep", sleeps.append):
            result = fundamentals.lookup("TEST", "alphavantage")
        self.assertEqual(result["name"], "Paced Corp")
        self.assertEqual(get_json.call_count, 5)
        self.assertEqual(len(sleeps), 4)
        self.assertTrue(all(delay >= 1.2 for delay in sleeps))

        daily = {
            "Information": (
                "Thank you for using Alpha Vantage! Free key limit is 25 requests per day."
            )
        }
        with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": "test-key"}), \
                patch.object(fundamentals, "_get_json", return_value=daily) as get_json, \
                patch.object(fundamentals.time, "sleep", lambda _: None):
            with self.assertRaises(fundamentals.ProviderError) as caught:
                fundamentals.lookup("TEST", "alphavantage", force=True)
        self.assertEqual(get_json.call_count, 1)
        self.assertIn("rate limit", str(caught.exception).lower())

    def test_fmp_adapter(self):
        income, balance, cash = [], [], []
        for i, year in enumerate(years()):
            end = f"{year}-12-31"
            income.append({
                "date": end,
                "reportedCurrency": "USD",
                "revenue": 100 * 1.1 ** i,
                "grossProfit": 60 * 1.1 ** i,
                "ebit": 20,
                "incomeBeforeTax": 10,
                "incomeTaxExpense": 2,
                "netIncome": 10,
                "weightedAverageShsOutDil": 100 - i,
                "epsDiluted": 1,
            })
            balance.append({
                "date": end,
                "reportedCurrency": "USD",
                "totalStockholdersEquity": 60,
                "netDebt": 40,
                "totalDebt": 45,
                "cashAndCashEquivalents": 5,
            })
            cash.append({
                "date": end,
                "reportedCurrency": "USD",
                "operatingCashFlow": 30 * 1.1 ** i,
                "capitalExpenditure": -10 * 1.1 ** i,
                "freeCashFlow": 20 * 1.1 ** i,
                "stockBasedCompensation": 2,
            })

        def fake_get(url):
            path = urllib.parse.urlparse(url).path
            if path.endswith("/income-statement"):
                return list(reversed(income))
            if path.endswith("/balance-sheet-statement"):
                return list(reversed(balance))
            if path.endswith("/cash-flow-statement"):
                return list(reversed(cash))
            if path.endswith("/profile"):
                return [{"companyName": "FMP Sample", "currency": "USD"}]
            raise AssertionError(url)

        with patch.dict(os.environ, {"FMP_API_KEY": "test-key"}), \
                patch.object(fundamentals, "_get_json", side_effect=fake_get):
            result = fundamentals.lookup("TEST", "fmp")
        self.assertEqual(result["source"], "fmp")
        self.assertEqual(result["name"], "FMP Sample")
        self.assert_sample_summary(result["summary"])

    def test_eodhd_adapter(self):
        income, balance, cash = {}, {}, {}
        for i, year in enumerate(years()):
            end = f"{year}-12-31"
            income[end] = {
                "totalRevenue": str(100 * 1.1 ** i),
                "grossProfit": str(60 * 1.1 ** i),
                "ebit": "20",
                "incomeBeforeTax": "10",
                "incomeTaxExpense": "2",
                "netIncome": "10",
                "dilutedEPS": "1",
                "currency_symbol": "USD",
            }
            balance[end] = {
                "totalStockholderEquity": "60",
                "netDebt": "40",
                "netInvestedCapital": "100",
                "commonStockSharesOutstanding": str(100 - i),
                "currency_symbol": "USD",
            }
            cash[end] = {
                "totalCashFromOperatingActivities": str(30 * 1.1 ** i),
                "capitalExpenditures": str(10 * 1.1 ** i),
                "stockBasedCompensation": "2",
                "currency_symbol": "USD",
            }
        payload = {
            "General": {"Name": "EODHD Sample", "CurrencyCode": "USD"},
            "Financials": {
                "Income_Statement": {"yearly": income},
                "Balance_Sheet": {"yearly": balance},
                "Cash_Flow": {"yearly": cash},
            },
        }

        with patch.dict(os.environ, {"EODHD_API_KEY": "test-key"}), \
                patch.object(fundamentals, "_get_json", return_value=payload):
            result = fundamentals.lookup("TEST", "eodhd")
        self.assertEqual(result["source"], "eodhd")
        self.assertEqual(result["name"], "EODHD Sample")
        self.assert_sample_summary(result["summary"])

    def test_yahoo_adapter_uses_four_year_window(self):
        series = {}
        for i, year in enumerate(years(4, start=2020)):
            end = f"{year}-12-31"
            values = {
                "annualOperatingRevenue": 100 * 1.1 ** i,
                "annualGrossProfit": 60 * 1.1 ** i,
                "annualEBIT": 20,
                "annualPretaxIncome": 10,
                "annualTaxProvision": 2,
                "annualOperatingCashFlow": 30 * 1.1 ** i,
                "annualCapitalExpenditure": -10 * 1.1 ** i,
                "annualFreeCashFlow": 20 * 1.1 ** i,
                "annualStockholdersEquity": 60,
                "annualNetDebt": 40,
                "annualInvestedCapital": 100,
                "annualOrdinarySharesNumber": 100 - i,
                "annualShareBasedCompensation": 2,
            }
            for type_name, value in values.items():
                series.setdefault(type_name, []).append({
                    "asOfDate": end,
                    "currencyCode": "USD",
                    "reportedValue": {"raw": value},
                })
        result_payload = {
            "timeseries": {"result": [
                {"meta": {"type": [type_name]}, type_name: values}
                for type_name, values in series.items()
            ]}
        }
        with patch.object(fundamentals, "_get_json", return_value=result_payload), \
                patch.object(fundamentals.market, "latest_quote",
                             return_value={"name": "Yahoo Sample", "currency": "USD"}):
            result = fundamentals.lookup("TEST", "yahoo")
        self.assertEqual(result["source"], "yahoo")
        self.assertEqual(result["name"], "Yahoo Sample")
        self.assertEqual(len(result["history"]), 4)
        self.assertEqual(result["summary_years"]["revenue_growth"], 3)
        self.assertIsNone(result["cagrs"]["revenue"]["5"])
        self.assertTrue(any("Yahoo Finance" in message for message in result["warnings"]))
        self.assertTrue(any("fewer than five" in message for message in result["warnings"]))

    def test_force_refresh_bypasses_in_memory_cache(self):
        def snapshot(name):
            return {
                "General": {"Name": name, "CurrencyCode": "USD"},
                "Financials": {
                    "Income_Statement": {"yearly": {"2024-12-31": {"totalRevenue": "100", "currency_symbol": "USD"}}},
                    "Balance_Sheet": {"yearly": {"2024-12-31": {"totalStockholderEquity": "50", "currency_symbol": "USD"}}},
                    "Cash_Flow": {"yearly": {"2024-12-31": {"totalCashFromOperatingActivities": "20", "capitalExpenditures": "5", "currency_symbol": "USD"}}},
                },
            }

        with patch.dict(os.environ, {"EODHD_API_KEY": "test-key"}), \
                patch.object(fundamentals, "_get_json", side_effect=[snapshot("Old"), snapshot("New")]) as get_json:
            first = fundamentals.lookup("TEST", "eodhd")
            cached = fundamentals.lookup("TEST", "eodhd")
            refreshed = fundamentals.lookup("TEST", "eodhd", force=True)
        self.assertEqual(first["name"], "Old")
        self.assertEqual(cached["name"], "Old")
        self.assertEqual(refreshed["name"], "New")
        self.assertEqual(get_json.call_count, 2)

    def test_cache_key_normalises_tickers(self):
        self.assertEqual(fundamentals.cache_key("msft", "sec"), "MSFT")
        self.assertEqual(fundamentals.cache_key("brk.b", "sec"), "BRK-B")
        self.assertEqual(fundamentals.cache_key("cw8:epa", "alphavantage"), "CW8.PA")
        self.assertEqual(fundamentals.cache_key("aapl", "eodhd"), "AAPL.US")
        self.assertEqual(fundamentals.cache_key("aapl.us", "eodhd"), "AAPL.US")

    def test_provider_list_and_error_messages(self):
        with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": ""}):
            providers = {item["id"]: item for item in fundamentals.list_providers()}
        self.assertTrue(providers["sec"]["configured"])
        self.assertTrue(providers["yahoo"]["configured"])
        self.assertFalse(providers["alphavantage"]["configured"])
        with self.assertRaises(ValueError):
            fundamentals.lookup("MSFT", "nope")
        with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": ""}):
            with self.assertRaises(fundamentals.ProviderError):
                fundamentals.lookup("MSFT", "alphavantage")
