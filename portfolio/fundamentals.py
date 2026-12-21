"""Free fundamentals providers and the six quality indicators.

Providers
---------
- ``sec``: SEC EDGAR Company Facts (official, no key, US-listed tickers).
- ``eodhd``: EODHD Fundamentals (free key via ``EODHD_API_KEY``).
- ``alphavantage``: Alpha Vantage statements (free key via ``ALPHAVANTAGE_API_KEY``).
- ``fmp``: Financial Modeling Prep statements (free key via ``FMP_API_KEY``).
- ``yahoo``: Yahoo Finance fundamentals timeseries (no key, free 4-year window).

Every provider is normalised into the same annual row shape, then the six
quality indicators from the Graham-style quality screen are calculated:

1. Revenue growth (5-year CAGR, target > 10%)
2. Free cash flow growth (5-year CAGR, target > 10%)
3. Return on invested capital (5-year average, target > 15%)
4. Net debt / free cash flow (latest fiscal year, target < 3x)
5. Share count change (5-year total, target <= 0%)
6. Free cash flow margin (5-year average, target > 10%)
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.parse
from datetime import date, timedelta
from functools import lru_cache
from math import prod
from threading import Lock
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import market


class ProviderError(RuntimeError):
    pass


_lock = Lock()

PROVIDERS = [
    {
        "id": "sec",
        "label": "SEC EDGAR",
        "requires_key": False,
        "env": None,
        "coverage": "US-listed companies (10-K XBRL filings)",
        "history": "Full annual history",
        "note": "Official free SEC data. No API key needed. US GAAP filers only.",
    },
    {
        "id": "eodhd",
        "label": "EODHD",
        "requires_key": True,
        "env": "EODHD_API_KEY",
        "coverage": "Global stocks",
        "history": "8+ fiscal years",
        "note": "Free API key at eodhd.com. One request returns all statements.",
    },
    {
        "id": "alphavantage",
        "label": "Alpha Vantage",
        "requires_key": True,
        "env": "ALPHAVANTAGE_API_KEY",
        "coverage": "Global stocks",
        "history": "Up to 5 fiscal years on free tier",
        "note": "Free API key at alphavantage.co. Free tier is rate limited (25 requests/day).",
    },
    {
        "id": "fmp",
        "label": "Financial Modeling Prep",
        "requires_key": True,
        "env": "FMP_API_KEY",
        "coverage": "Global stocks",
        "history": "5 fiscal years on free tier",
        "note": "Free API key at financialmodelingprep.com. Free tier has a daily request cap.",
    },
    {
        "id": "yahoo",
        "label": "Yahoo Finance",
        "requires_key": False,
        "env": None,
        "coverage": "Global stocks (unofficial endpoint)",
        "history": "4 fiscal years (free endpoint limit)",
        "note": "No API key needed. Free annual endpoint only returns 4 years, so 5-year metrics are shortened.",
    },
]
DEFAULT_PROVIDER = "sec"
_PROVIDER_IDS = {item["id"] for item in PROVIDERS}


def provider_meta(provider: str) -> dict:
    for item in PROVIDERS:
        if item["id"] == provider:
            return item
    raise ValueError(f"Unknown data source {provider!r}.")


def _env_key(env_name: str) -> str:
    if not env_name:
        return ""
    aliases = {
        "ALPHAVANTAGE_API_KEY": ("ALPHAVANTAGE_API_KEY", "ALPHA_VANTAGE_API_KEY"),
        "FMP_API_KEY": ("FMP_API_KEY", "FINANCIAL_MODELING_PREP_API_KEY"),
        "EODHD_API_KEY": ("EODHD_API_KEY",),
    }
    for name in aliases.get(env_name, (env_name,)):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def list_providers() -> list[dict]:
    """Return selectable data sources and whether their API key is configured."""
    items = []
    for item in PROVIDERS:
        entry = dict(item)
        entry["configured"] = not item["requires_key"] or bool(_env_key(item["env"]))
        items.append(entry)
    return items


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _get_json(url: str, headers: dict | None = None, timeout: int = 20, retries: int = 2) -> Any:
    request_headers = {
        "User-Agent": market.UA,
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        request_headers.update(headers)
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = Request(url, headers=request_headers)
            with urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            last_error = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise ProviderError(f"Data provider returned HTTP {exc.code}.") from exc
        except (URLError, OSError, ValueError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(0.7 * (attempt + 1))
                continue
    raise ProviderError(f"Could not reach data provider: {last_error}")


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if text in ("", "None", "null", "--", "-", "N/A"):
            return None
        value = text
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _first(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _google_to_suffix(ticker: str) -> str:
    raw = ticker.strip().upper()
    if ":" in raw:
        symbol, exchange = raw.split(":", 1)
        suffix = market.GOOGLE_SUFFIX.get(exchange)
        if suffix is None:
            suffix = ""
        return symbol + suffix
    return raw


# ---------------------------------------------------------------------------
# Normalised analysis
# ---------------------------------------------------------------------------

def _days_between(start: str, end: str) -> int:
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


def _contiguous(previous: dict, current: dict) -> bool:
    return 335 <= _days_between(previous["end"], current["end"]) <= 395


def _cagr(start: float | None, end: float | None, periods: float) -> float | None:
    if start is None or end is None or start <= 0 or end <= 0 or periods <= 0:
        return None
    return 100 * ((end / start) ** (1 / periods) - 1)


def _history_cagr(rows: list[dict], key: str, years: int) -> float | None:
    if len(rows) <= years:
        return None
    first, last = rows[-years - 1], rows[-1]
    days = _days_between(first["end"], last["end"])
    if not (365 * years - 45 <= days <= 365 * years + 45):
        return None
    return _cagr(first.get(key), last.get(key), days / 365.25)


def _window(rows: list[dict], max_periods: int) -> tuple[int, int]:
    end = len(rows) - 1
    start = end
    while start > 0 and end - start < max_periods and _contiguous(rows[start - 1], rows[start]):
        start -= 1
    return start, end


def growth(now, before):
    if now is not None and before is not None and before > 0:
        return 100 * (now / before - 1)


def build_analysis(
    raw_rows: list[dict],
    *,
    name: str,
    ticker: str = "",
    source: str = "",
    currency: str = "USD",
    share_changes: dict[str, float] | None = None,
    earnings: dict | None = None,
    warnings: list[str] | None = None,
) -> dict:
    """Turn provider annual rows into indicator history, summary and charts data."""
    deduped: dict[str, dict] = {}
    for raw in raw_rows:
        end = raw.get("end")
        if end:
            deduped[str(end)[:10]] = dict(raw)
    rows = [deduped[end] for end in sorted(deduped)]
    if not rows:
        raise ValueError("No annual financial statements were found for this ticker.")

    explicit_share_changes = share_changes is not None
    share_changes = share_changes or {}
    for index, row in enumerate(rows):
        previous = rows[index - 1] if index and _contiguous(rows[index - 1], row) else None

        capex = _num(row.get("capex"))
        if capex is not None:
            capex = abs(capex)
        row["capex"] = capex
        cfo = _num(row.get("cfo"))
        fcf = _num(row.get("fcf"))
        if fcf is None and cfo is not None and capex is not None:
            fcf = cfo - capex
        row["fcf"] = fcf

        net_debt = _num(row.get("net_debt"))
        if net_debt is None and row.get("debt") is not None and row.get("cash") is not None:
            net_debt = _num(row["debt"]) - _num(row["cash"])
        row["net_debt"] = net_debt
        capital = _num(row.get("capital"))
        if capital is None and net_debt is not None and row.get("equity") is not None:
            capital = net_debt + _num(row["equity"])
        row["capital"] = capital

        revenue = _num(row.get("revenue"))
        row["revenue"] = revenue
        row["gross_profit"] = _num(row.get("gross_profit"))
        row["sbc"] = _num(row.get("sbc"))
        row["shares"] = _num(row.get("shares"))
        row["ebit"] = _num(row.get("ebit"))
        row["tax"] = _num(row.get("tax"))
        row["pretax"] = _num(row.get("pretax"))
        row["equity"] = _num(row.get("equity"))

        eps = _num(row.get("eps"))
        if eps is None and row.get("net_income") is not None and row["shares"]:
            eps = _num(row["net_income"]) / row["shares"]
        row["eps"] = eps

        row["fcf_per_share"] = (
            fcf / row["shares"] if fcf is not None and row["shares"] not in (None, 0) else None
        )
        row["margin"] = 100 * fcf / revenue if fcf is not None and revenue not in (None, 0) else None
        row["gross_margin"] = (
            100 * row["gross_profit"] / revenue
            if row["gross_profit"] is not None and revenue not in (None, 0) else None
        )
        row["net_debt_fcf"] = (
            net_debt / fcf if net_debt is not None and fcf is not None and fcf > 0 else None
        )
        row["revenue_growth"] = growth(revenue, previous.get("revenue") if previous else None)
        row["fcf_growth"] = growth(fcf, previous.get("fcf") if previous else None)
        if explicit_share_changes:
            row["share_change"] = share_changes.get(row["end"])
        else:
            row["share_change"] = growth(
                row["shares"], previous.get("shares") if previous else None
            )
        row["roic"] = None
        if (
            previous
            and row["ebit"] is not None
            and row["tax"] is not None
            and row["pretax"] not in (None, 0)
            and row["capital"] is not None
            and previous.get("capital") is not None
        ):
            average_capital = (row["capital"] + previous["capital"]) / 2
            if average_capital > 0:
                row["roic"] = 100 * row["ebit"] * (1 - row["tax"] / row["pretax"]) / average_capital

    # Summary windows: up to five years, shortened when a provider has less history.
    start, end = _window(rows, 5)
    periods = end - start
    summary_years: dict[str, int | None] = {
        "revenue_growth": periods if periods >= 1 else None,
        "fcf_growth": periods if periods >= 1 else None,
        "share_change": periods if periods >= 1 else None,
        "roic": None,
        "margin": None,
        "net_debt_fcf": None,
    }
    summary = {
        "revenue_growth": _cagr(rows[start].get("revenue"), rows[end].get("revenue"), periods)
        if periods >= 1 else None,
        "fcf_growth": _cagr(rows[start].get("fcf"), rows[end].get("fcf"), periods)
        if periods >= 1 else None,
    }
    if periods < 1:
        summary["revenue_growth"] = None
        summary["fcf_growth"] = None
    # Average metrics need a contiguous stretch of up to five annual observations.
    avg_start = end
    while avg_start > 0 and end - avg_start < 4 and _contiguous(rows[avg_start - 1], rows[avg_start]):
        avg_start -= 1
    avg_rows = rows[avg_start:end + 1]
    for key in ("roic", "margin"):
        window_rows = avg_rows
        if key == "roic" and len(window_rows) > 1 and window_rows[0].get("roic") is None:
            # The oldest row has no prior capital to average against.
            window_rows = window_rows[1:]
        values = [row[key] for row in window_rows]
        if values and all(value is not None for value in values):
            summary[key] = sum(values) / len(values)
            summary_years[key] = len(values)
        else:
            summary[key] = None
    summary["net_debt_fcf"] = rows[-1].get("net_debt_fcf")
    summary_years["net_debt_fcf"] = 1 if summary["net_debt_fcf"] is not None else None

    summary["share_change"] = None
    if periods >= 1:
        changes = [rows[index].get("share_change") for index in range(start + 1, end + 1)]
        if changes and all(value is not None for value in changes):
            summary["share_change"] = 100 * (prod(1 + value / 100 for value in changes) - 1)
        else:
            summary_years["share_change"] = None

    if earnings is None:
        earnings = {
            row["end"]: {"filed": row.get("filed"), "eps": row["eps"]}
            for row in rows if row.get("eps") is not None
        }

    messages = list(warnings or [])
    if summary_years["revenue_growth"] is not None and summary_years["revenue_growth"] < 5:
        messages.append(
            f"Only {len(rows)} fiscal years are available from this source. "
            f"Growth indicators use a {summary_years['revenue_growth']}-year window instead of 5 years."
        )
    short_averages = [
        f"{label} ({summary_years[key]}y)"
        for label, key in (("ROIC", "roic"), ("FCF margin", "margin"))
        if summary_years.get(key) is not None and summary_years[key] < 5
    ]
    if short_averages:
        messages.append(
            "Averages use fewer than five fiscal years from this source: "
            + ", ".join(short_averages) + "."
        )

    return {
        "name": name or ticker or "Unknown",
        "ticker": ticker,
        "source": source,
        "currency": currency or "USD",
        "summary": summary,
        "summary_years": summary_years,
        "years": rows[-5:],
        "history": rows,
        "cagrs": {
            key: {str(years): _history_cagr(rows, key, years) for years in (5, 10, 20)}
            for key in ("revenue", "fcf", "fcf_per_share")
        },
        "earnings": earnings or {},
        "warnings": messages,
    }


# ---------------------------------------------------------------------------
# SEC EDGAR provider
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _tickers(day):
    data = _fetch("https://www.sec.gov/files/company_tickers.json")
    return {entry["ticker"]: entry["cik_str"] for entry in data.values()}


def _fetch(url):
    agent = os.environ.get("SEC_USER_AGENT") or "Folio local portfolio dashboard contact@example.com"
    try:
        with _lock:
            time.sleep(0.15)
            with urlopen(Request(url, headers={"User-Agent": agent, "Accept": "application/json"}), timeout=20) as response:
                return json.load(response)
    except HTTPError as exc:
        raise ProviderError(f"SEC returned HTTP {exc.code}. Check SEC_USER_AGENT and try again later.") from exc
    except (URLError, OSError, ValueError) as exc:
        raise ProviderError("Could not read SEC financial data. Try again later.") from exc


def _sec_symbol(ticker: str) -> str:
    raw = ticker.strip().upper()
    if ":" in raw:
        symbol, exchange = raw.split(":", 1)
        suffix = market.GOOGLE_SUFFIX.get(exchange)
        if suffix:
            raise ValueError("SEC EDGAR covers US-listed companies only. Choose another data source.")
        raw = symbol
    symbol = raw.replace(".", "-")
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{0,14}", symbol):
        raise ValueError("Enter a valid US stock ticker.")
    return symbol


def lookup_sec(ticker: str, force: bool = False) -> dict:
    symbol = _sec_symbol(ticker)
    day = date.today()
    tickers = _tickers.__wrapped__(day) if force else _tickers(day)
    cik = tickers.get(symbol)
    if cik is None:
        raise ValueError(f"No SEC ticker match for {symbol}. SEC EDGAR only covers US-listed companies.")
    company = _company.__wrapped__(cik, day) if force else _company(cik, day)
    result = dict(company)
    result["ticker"] = symbol
    return result


@lru_cache(maxsize=128)
def _company(cik, day):
    return analyze(_fetch(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"))


TAGS = {
    "revenue": ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"),
    "gross_profit": ("GrossProfit",),
    "sbc": ("ShareBasedCompensation",),
    "cfo": ("NetCashProvidedByUsedInOperatingActivities",),
    "capex": ("PaymentsToAcquirePropertyPlantAndEquipment",),
    "ebit": ("OperatingIncomeLoss",),
    "tax": ("IncomeTaxExpenseBenefit",),
    "pretax": ("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest", "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"),
    "equity": ("StockholdersEquity",),
    "cash": ("CashAndCashEquivalentsAtCarryingValue",),
    "current": ("DebtCurrent", "ShortTermBorrowingsAndCurrentMaturitiesOfLongTermDebt"),
    "maturities": ("LongTermDebtAndCapitalLeaseObligationsCurrent", "LongTermDebtCurrent"),
    "short": ("ShortTermBorrowings",),
    "paper": ("CommercialPaper",),
    "long": ("LongTermDebtAndCapitalLeaseObligations", "LongTermDebtNoncurrent"),
    "shares": ("CommonStockSharesOutstanding",),
}
FLOWS = {"revenue", "gross_profit", "sbc", "cfo", "capex", "ebit", "tax", "pretax"}
CORE_FLOWS = {"revenue", "cfo", "capex", "ebit", "tax", "pretax"}


def _series(facts, key):
    values = {}
    for tag in TAGS[key]:
        unit = "shares" if key == "shares" else "USD"
        for item in facts.get(tag, {}).get("units", {}).get(unit, []):
            if item.get("form") not in ("10-K", "10-K/A"):
                continue
            end = date.fromisoformat(item["end"])
            if key in FLOWS:
                if "start" not in item or not 335 <= (end - date.fromisoformat(item["start"])).days <= 395:
                    continue
            elif "start" in item:
                continue
            if end not in values or item["filed"] > values[end][0]:
                values[end] = (item["filed"], item["val"])
    return {end: pair[1] for end, pair in values.items()}


def _share_changes(facts, dates):
    """Use comparative counts from one filing so each ratio uses one share basis."""
    filings = {}
    for item in facts.get("CommonStockSharesOutstanding", {}).get("units", {}).get("shares", []):
        if item.get("form") not in ("10-K", "10-K/A") or "start" in item or not item.get("accn"):
            continue
        counts = filings.setdefault((item["filed"], item["accn"]), {})
        counts.setdefault(item["end"], set()).add(item["val"])
    changes = {}
    for filed in sorted(filings, reverse=True):
        counts = filings[filed]
        for before, end in zip(dates, dates[1:]):
            if end in changes or not 335 <= (end - before).days <= 395:
                continue
            old = counts.get(before.isoformat(), set())
            new = counts.get(end.isoformat(), set())
            if len(old) == len(new) == 1:
                opening, closing = next(iter(old)), next(iter(new))
                if opening > 0 and closing > 0:
                    changes[end.isoformat()] = growth(closing, opening)
    return changes


def _earnings(facts, annual_ends):
    earnings = {end.isoformat(): None for end in annual_ends}
    for item in facts.get("EarningsPerShareDiluted", {}).get("units", {}).get("USD/shares", []):
        end = item["end"]
        if end not in earnings or item.get("form") != "10-K" or not item.get("start"):
            continue
        duration = (date.fromisoformat(end) - date.fromisoformat(item["start"])).days
        filing_lag = (date.fromisoformat(item["filed"]) - date.fromisoformat(end)).days
        if 335 <= duration <= 395 and 0 <= filing_lag < 365:
            if earnings[end] is None or item["filed"] < earnings[end]["filed"]:
                earnings[end] = {"filed": item["filed"], "eps": item["val"]}
    return earnings


def analyze(payload):
    facts = payload["facts"].get("us-gaap", {})
    data = {key: _series(facts, key) for key in TAGS}
    annual_ends = sorted(set().union(*(data[key] for key in CORE_FLOWS)))
    if not annual_ends:
        raise ValueError("No supported USD US-GAAP annual statements found.")
    share_changes = _share_changes(facts, annual_ends)
    raw_rows = []
    for end in annual_ends:
        row = {key: series.get(end) for key, series in data.items()}
        row["end"] = end.isoformat()
        current = row["current"]
        short = row["short"] if row["short"] is not None else row["paper"]
        if current is None and row["maturities"] is not None:
            current = row["maturities"] + (short or 0)
        net = None if None in (current, row["long"], row["cash"]) else current + row["long"] - row["cash"]
        row["net_debt"] = net
        row["capital"] = None if None in (net, row["equity"]) else net + row["equity"]
        raw_rows.append(row)
    result = build_analysis(
        raw_rows,
        name=payload["entityName"],
        source="sec",
        currency="USD",
        share_changes=share_changes,
        earnings=_earnings(facts, annual_ends),
    )
    return result


# ---------------------------------------------------------------------------
# Yahoo Finance provider
# ---------------------------------------------------------------------------

YAHOO_TYPES = [
    "annualOperatingRevenue",
    "annualTotalRevenue",
    "annualGrossProfit",
    "annualOperatingIncome",
    "annualEBIT",
    "annualPretaxIncome",
    "annualTaxProvision",
    "annualOperatingCashFlow",
    "annualCapitalExpenditure",
    "annualFreeCashFlow",
    "annualStockholdersEquity",
    "annualNetDebt",
    "annualInvestedCapital",
    "annualOrdinarySharesNumber",
    "annualShareIssued",
    "annualShareBasedCompensation",
    "annualNetIncome",
]


@lru_cache(maxsize=64)
def _yahoo_company(symbol: str, day: str) -> dict:
    query = urllib.parse.urlencode({
        "symbol": symbol,
        "type": ",".join(YAHOO_TYPES),
        "period1": 0,
        "period2": 2145916800,
        "merge": "false",
    })
    last_error: Exception | None = None
    payload = None
    for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            payload = _get_json(
                f"{host}/ws/fundamentals-timeseries/v1/finance/timeseries/"
                f"{urllib.parse.quote(symbol, safe='^=.-')}?{query}",
                headers={"User-Agent": market.UA},
                retries=1,
            )
            break
        except ProviderError as exc:
            last_error = exc
    if payload is None:
        raise ProviderError(str(last_error or "Yahoo Finance fundamentals unavailable."))
    result = (payload.get("timeseries") or {}).get("result") or []
    if not result:
        error = (payload.get("finance") or {}).get("error") or (payload.get("timeseries") or {}).get("error")
        raise ValueError(error.get("description") if isinstance(error, dict) and error.get("description") else f"No Yahoo Finance fundamentals for {symbol}.")
    series: dict[str, dict[str, float]] = {}
    currency = None
    for item in result:
        meta = item.get("meta") or {}
        types = meta.get("type") or []
        if not types:
            continue
        type_name = types[0]
        for value in item.get(type_name) or []:
            if not isinstance(value, dict) or not value.get("asOfDate"):
                continue
            raw = (value.get("reportedValue") or {}).get("raw")
            number = _num(raw)
            if number is not None:
                series.setdefault(type_name, {})[value["asOfDate"]] = number
                currency = currency or value.get("currencyCode")
    dates = sorted(set().union(*(values.keys() for values in series.values()))) if series else []
    rows = []
    for end in dates:
        def pick(*types):
            for type_name in types:
                value = series.get(type_name, {}).get(end)
                if value is not None:
                    return value
            return None
        rows.append({
            "end": end,
            "revenue": pick("annualOperatingRevenue", "annualTotalRevenue"),
            "gross_profit": pick("annualGrossProfit"),
            "ebit": pick("annualEBIT", "annualOperatingIncome"),
            "pretax": pick("annualPretaxIncome"),
            "tax": pick("annualTaxProvision"),
            "cfo": pick("annualOperatingCashFlow"),
            "capex": pick("annualCapitalExpenditure"),
            "fcf": pick("annualFreeCashFlow"),
            "equity": pick("annualStockholdersEquity"),
            "net_debt": pick("annualNetDebt"),
            "capital": pick("annualInvestedCapital"),
            "shares": pick("annualOrdinarySharesNumber", "annualShareIssued"),
            "sbc": pick("annualShareBasedCompensation"),
            "net_income": pick("annualNetIncome"),
        })
    name = symbol
    try:
        quote = market.latest_quote(symbol)
        name = quote.get("name") or symbol
        currency = currency or quote.get("currency")
    except Exception:  # noqa: BLE001 - name is optional
        pass
    rows = [row for row in rows if row.get("revenue") is not None or row.get("cfo") is not None]
    return build_analysis(
        rows,
        name=name,
        ticker=symbol,
        source="yahoo",
        currency=currency or "USD",
        warnings=["Yahoo Finance free annual data is limited to 4 fiscal years."],
    )


def lookup_yahoo(ticker: str, force: bool = False) -> dict:
    symbol = _google_to_suffix(ticker)
    day = date.today().isoformat()
    if force:
        return _yahoo_company.__wrapped__(symbol, day)
    return _yahoo_company(symbol, day)


# ---------------------------------------------------------------------------
# Alpha Vantage provider
# ---------------------------------------------------------------------------

@lru_cache(maxsize=64)
def _alpha_company(symbol: str, day: str, key: str) -> dict:
    base = "https://www.alphavantage.co/query"
    calls = 0

    def fetch(function: str):
        nonlocal calls
        url = f"{base}?{urllib.parse.urlencode({'function': function, 'symbol': symbol, 'apikey': key})}"
        retried = False
        while True:
            # Free keys allow 1 request/second; pace every statement call.
            if calls:
                time.sleep(1.2)
            calls += 1
            data = _get_json(url)
            if isinstance(data, dict):
                error = data.get("Error Message")
                if error:
                    raise ProviderError(str(error))
                message = data.get("Note") or data.get("Information")
                if message:
                    text = str(message)
                    lowered = text.lower()
                    daily = (
                        "per day" in lowered
                        or "daily" in lowered
                        or "25 requests" in lowered
                    )
                    rate_limited = (
                        daily
                        or "spreading out" in lowered
                        or "request per second" in lowered
                        or "rate limit" in lowered
                        or "api call frequency" in lowered
                        or "free key limit" in lowered
                    )
                    if rate_limited and not daily and not retried:
                        retried = True
                        continue
                    if rate_limited:
                        raise ProviderError(
                            "Alpha Vantage rate limit reached (free key: 1 request/second, "
                            "25 requests/day). Use cached data or try again later. "
                            + text
                        )
                    raise ProviderError(text)
            return data

    income_data = fetch("INCOME_STATEMENT")
    balance_data = fetch("BALANCE_SHEET")
    cash_data = fetch("CASH_FLOW")
    overview = {}
    try:
        overview = fetch("OVERVIEW") or {}
    except ProviderError:
        overview = {}
    income = {item["fiscalDateEnding"]: item for item in income_data.get("annualReports", [])}
    balance = {item["fiscalDateEnding"]: item for item in balance_data.get("annualReports", [])}
    cash = {item["fiscalDateEnding"]: item for item in cash_data.get("annualReports", [])}
    dates = sorted(set(income) | set(balance) | set(cash))
    rows = []
    for end in dates:
        inc, bal, cf = income.get(end, {}), balance.get(end, {}), cash.get(end, {})
        current_debt = _num(_first(bal.get("currentDebt"), bal.get("currentLongTermDebt")))
        long_debt = _num(_first(bal.get("longTermDebt"), bal.get("longTermDebtNoncurrent")))
        debt_total = _num(bal.get("shortLongTermDebtTotal"))
        if debt_total is None and (current_debt is not None or long_debt is not None):
            debt_total = (current_debt or 0) + (long_debt or 0)
        cash_value = _num(_first(
            bal.get("cashAndShortTermInvestments"),
            bal.get("cashAndCashEquivalentsAtCarryingValue"),
        ))
        rows.append({
            "end": end,
            "revenue": _first(_num(inc.get("totalRevenue")), _num(inc.get("revenue"))),
            "gross_profit": _num(inc.get("grossProfit")),
            "ebit": _first(_num(inc.get("ebit")), _num(inc.get("operatingIncome"))),
            "pretax": _num(inc.get("incomeBeforeTax")),
            "tax": _num(inc.get("incomeTaxExpense")),
            "cfo": _num(cf.get("operatingCashflow")),
            "capex": _num(cf.get("capitalExpenditures")),
            "sbc": _num(cf.get("stockBasedCompensation")),
            "equity": _num(bal.get("totalStockholderEquity")),
            "debt": debt_total,
            "cash": cash_value,
            "shares": _num(bal.get("commonStockSharesOutstanding")),
            "eps": _num(inc.get("reportedEPS")),
            "net_income": _num(inc.get("netIncome")),
            "filed": None,
            "currency": inc.get("reportedCurrency") or bal.get("reportedCurrency") or cf.get("reportedCurrency"),
        })
    currency = next((row.get("currency") for row in rows if row.get("currency")), None) or overview.get("Currency") or "USD"
    return build_analysis(
        rows,
        name=overview.get("Name") or symbol,
        ticker=symbol,
        source="alphavantage",
        currency=currency,
    )


def lookup_alphavantage(ticker: str, force: bool = False) -> dict:
    key = _env_key("ALPHAVANTAGE_API_KEY")
    if not key:
        raise ProviderError("Set ALPHAVANTAGE_API_KEY to use Alpha Vantage, then restart Folio.")
    symbol = _google_to_suffix(ticker)
    day = date.today().isoformat()
    if force:
        return _alpha_company.__wrapped__(symbol, day, key)
    return _alpha_company(symbol, day, key)


# ---------------------------------------------------------------------------
# Financial Modeling Prep provider
# ---------------------------------------------------------------------------

@lru_cache(maxsize=64)
def _fmp_company(symbol: str, day: str, key: str) -> dict:
    base = "https://financialmodelingprep.com/stable"

    def fetch(endpoint: str, params: dict | None = None):
        query = {"symbol": symbol, "apikey": key}
        if params:
            query.update(params)
        data = _get_json(f"{base}/{endpoint}?{urllib.parse.urlencode(query)}")
        if isinstance(data, dict):
            message = data.get("Error Message") or data.get("message")
            if message:
                raise ProviderError(str(message))
        return data

    income_data = fetch("income-statement", {"limit": 10})
    balance_data = fetch("balance-sheet-statement", {"limit": 10})
    cash_data = fetch("cash-flow-statement", {"limit": 10})
    profile_data = []
    try:
        profile_data = fetch("profile") or []
    except ProviderError:
        profile_data = []
    if not isinstance(income_data, list) or not income_data:
        raise ProviderError("Financial Modeling Prep returned no income statements. Check FMP_API_KEY.")
    if not isinstance(balance_data, list):
        balance_data = []
    if not isinstance(cash_data, list):
        cash_data = []
    income = {(item.get("date") or "")[:10]: item for item in income_data if item.get("date")}
    balance = {(item.get("date") or "")[:10]: item for item in balance_data if item.get("date")}
    cash = {(item.get("date") or "")[:10]: item for item in cash_data if item.get("date")}
    rows = []
    for end in sorted(set(income) | set(balance) | set(cash)):
        inc, bal, cf = income.get(end, {}), balance.get(end, {}), cash.get(end, {})
        rows.append({
            "end": end,
            "revenue": _num(inc.get("revenue")),
            "gross_profit": _num(inc.get("grossProfit")),
            "ebit": _first(_num(inc.get("ebit")), _num(inc.get("operatingIncome"))),
            "pretax": _first(_num(inc.get("incomeBeforeTax")), _num(inc.get("incomeBeforeTaxes"))),
            "tax": _num(inc.get("incomeTaxExpense")),
            "cfo": _num(cf.get("operatingCashFlow")),
            "capex": _num(cf.get("capitalExpenditure")),
            "fcf": _num(cf.get("freeCashFlow")),
            "sbc": _num(cf.get("stockBasedCompensation")),
            "equity": _first(_num(bal.get("totalStockholdersEquity")), _num(bal.get("totalEquity"))),
            "net_debt": _num(bal.get("netDebt")),
            "debt": _num(bal.get("totalDebt")),
            "cash": _first(_num(bal.get("cashAndCashEquivalents")), _num(bal.get("cashAndShortTermInvestments"))),
            "shares": _first(
                _num(inc.get("weightedAverageShsOutDil")),
                _num(inc.get("weightedAverageShsOut")),
                _num(bal.get("commonStockSharesOutstanding")),
            ),
            "eps": _first(_num(inc.get("epsDiluted")), _num(inc.get("eps"))),
            "net_income": _num(inc.get("netIncome")),
            "filed": None,
            "currency": inc.get("reportedCurrency") or bal.get("reportedCurrency") or cf.get("reportedCurrency"),
        })
    profile = profile_data[0] if isinstance(profile_data, list) and profile_data and isinstance(profile_data[0], dict) else {}
    currency = profile.get("currency") or next((row.get("currency") for row in rows if row.get("currency")), None) or "USD"
    return build_analysis(
        rows,
        name=profile.get("companyName") or profile.get("name") or symbol,
        ticker=symbol,
        source="fmp",
        currency=currency,
    )


def lookup_fmp(ticker: str, force: bool = False) -> dict:
    key = _env_key("FMP_API_KEY")
    if not key:
        raise ProviderError("Set FMP_API_KEY to use Financial Modeling Prep, then restart Folio.")
    symbol = _google_to_suffix(ticker)
    day = date.today().isoformat()
    if force:
        return _fmp_company.__wrapped__(symbol, day, key)
    return _fmp_company(symbol, day, key)


# ---------------------------------------------------------------------------
# EODHD provider
# ---------------------------------------------------------------------------

@lru_cache(maxsize=64)
def _eodhd_company(symbol: str, day: str, key: str) -> dict:
    url = f"https://eodhd.com/api/fundamentals/{urllib.parse.quote(symbol)}?{urllib.parse.urlencode({'api_token': key, 'fmt': 'json'})}"
    data = _get_json(url)
    if not isinstance(data, dict) or not data.get("Financials"):
        message = data.get("message") if isinstance(data, dict) else None
        raise ProviderError(message or f"EODHD returned no fundamentals for {symbol}.")
    general = data.get("General") or {}
    financials = data.get("Financials") or {}
    income = (financials.get("Income_Statement") or {}).get("yearly") or {}
    balance = (financials.get("Balance_Sheet") or {}).get("yearly") or {}
    cash = (financials.get("Cash_Flow") or {}).get("yearly") or {}
    rows = []
    for end in sorted(set(income) | set(balance) | set(cash)):
        inc, bal, cf = income.get(end, {}), balance.get(end, {}), cash.get(end, {})
        rows.append({
            "end": end[:10],
            "revenue": _num(inc.get("totalRevenue")),
            "gross_profit": _num(inc.get("grossProfit")),
            "ebit": _first(_num(inc.get("ebit")), _num(inc.get("operatingIncome"))),
            "pretax": _first(_num(inc.get("incomeBeforeTax")), _num(inc.get("pretaxIncome"))),
            "tax": _first(_num(inc.get("incomeTaxExpense")), _num(inc.get("taxProvision"))),
            "cfo": _num(cf.get("totalCashFromOperatingActivities")),
            "capex": _num(cf.get("capitalExpenditures")),
            "fcf": _num(cf.get("freeCashFlow")),
            "sbc": _num(cf.get("stockBasedCompensation")),
            "equity": _num(bal.get("totalStockholderEquity")),
            "net_debt": _num(bal.get("netDebt")),
            "capital": _num(bal.get("netInvestedCapital")),
            "debt": _num(bal.get("shortLongTermDebtTotal")),
            "cash": _num(_first(bal.get("cashAndShortTermInvestments"), bal.get("cash"))),
            "shares": _first(
                _num(bal.get("commonStockSharesOutstanding")),
                _num(inc.get("dilutedAverageShares")),
                _num(inc.get("basicAverageShares")),
            ),
            "eps": _first(_num(inc.get("dilutedEPS")), _num(inc.get("basicEPS"))),
            "net_income": _num(inc.get("netIncome")),
            "filed": (inc.get("filing_date") or bal.get("filing_date") or None),
            "currency": inc.get("currency_symbol") or bal.get("currency_symbol") or cf.get("currency_symbol"),
        })
    rows = [row for row in rows if row.get("revenue") is not None or row.get("cfo") is not None]
    currency = general.get("CurrencyCode") or next((row.get("currency") for row in rows if row.get("currency")), None) or "USD"
    return build_analysis(
        rows,
        name=general.get("Name") or symbol,
        ticker=symbol,
        source="eodhd",
        currency=currency,
    )


def lookup_eodhd(ticker: str, force: bool = False) -> dict:
    key = _env_key("EODHD_API_KEY")
    if not key:
        raise ProviderError("Set EODHD_API_KEY to use EODHD, then restart Folio.")
    symbol = _google_to_suffix(ticker)
    if "." not in symbol:
        symbol += ".US"
    day = date.today().isoformat()
    if force:
        return _eodhd_company.__wrapped__(symbol, day, key)
    return _eodhd_company(symbol, day, key)


# ---------------------------------------------------------------------------
# Public dispatch and P/E history
# ---------------------------------------------------------------------------

def cache_key(ticker: str, provider: str = DEFAULT_PROVIDER) -> str:
    """Canonical ticker key used for the persistent fundamentals cache."""
    raw = str(ticker or "").strip().upper()
    if provider == "sec":
        try:
            return _sec_symbol(raw)
        except ValueError:
            return raw
    symbol = _google_to_suffix(raw)
    if provider == "eodhd" and "." not in symbol:
        symbol += ".US"
    return symbol


def lookup(ticker: str, provider: str = DEFAULT_PROVIDER, force: bool = False) -> dict:
    if not ticker or not str(ticker).strip():
        raise ValueError("Enter a stock ticker.")
    if provider not in _PROVIDER_IDS:
        raise ValueError(f"Unknown data source {provider!r}.")
    if provider == "sec":
        return lookup_sec(ticker, force=True) if force else lookup_sec(ticker)
    if provider == "yahoo":
        return lookup_yahoo(ticker, force=True) if force else lookup_yahoo(ticker)
    if provider == "alphavantage":
        return lookup_alphavantage(ticker, force=True) if force else lookup_alphavantage(ticker)
    if provider == "fmp":
        return lookup_fmp(ticker, force=True) if force else lookup_fmp(ticker)
    if provider == "eodhd":
        return lookup_eodhd(ticker, force=True) if force else lookup_eodhd(ticker)
    raise ValueError(f"Unknown data source {provider!r}.")


def pe_history(ticker: str, provider: str = DEFAULT_PROVIDER, analysis: dict | None = None):
    if analysis is None:
        analysis = lookup(ticker) if provider == DEFAULT_PROVIDER else lookup(ticker, provider)
    earnings = analysis.get("earnings") or {}
    years = [{"end": end, "pe": None} for end in earnings]
    filings = [
        entry["filed"] for entry in earnings.values()
        if entry and entry.get("filed") and entry.get("eps") is not None and entry["eps"] > 0
    ]
    if not filings:
        return years
    start = date.fromisoformat(min(filings)) - timedelta(days=7)
    symbol = analysis.get("ticker") or ticker.strip().upper().replace(".", "-")
    try:
        chart = market.fetch_chart(symbol, start, date.today())
    except (ValueError, RuntimeError) as exc:
        raise ProviderError("Price history unavailable from Yahoo Finance.") from exc
    if chart["currency"] != analysis.get("currency", "USD"):
        return years
    prices = {point["date"]: point["raw_close"] for point in chart["points"]}
    for year in years:
        entry = earnings[year["end"]]
        if entry and entry.get("filed") and entry.get("eps") is not None and entry["eps"] > 0:
            filed = date.fromisoformat(entry["filed"])
            for offset in range(7):
                price = prices.get((filed - timedelta(days=offset)).isoformat())
                if price is not None and price > 0:
                    year["pe"] = price / entry["eps"]
                    break
    return years
