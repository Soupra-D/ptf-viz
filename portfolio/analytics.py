"""Portfolio analytics: time-weighted returns, buckets, risk, benchmarks.

The core idea is to build a daily valuation series from the transaction ledger
and the cached market prices, then remove the effect of external cash flows so
that the portfolio can be compared fairly with an index or ETF.
"""

from __future__ import annotations

import bisect
import math
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable

from . import db, market
from .importer import (
    EXTERNAL_IN_TYPES, EXTERNAL_OUT_TYPES, IN_KIND_TYPES, TRADE_TYPES,
)

PERIODS = ["1D", "1W", "1M", "3M", "6M", "YTD", "1Y", "5Y", "ALL"]
COMPARE_BUCKETS = ("cto", "pea", "btc")
COMPARE_BUCKET_LABELS = {"cto": "CTO", "pea": "PEA", "btc": "BTC"}
COMPARE_SCOPES = {
    "all": "Portfolio",
    "cto": "CTO",
    "pea": "PEA",
    "btc": "BTC",
    "cto_pea": "CTO + PEA",
    "cto_btc": "CTO + BTC",
    "pea_btc": "PEA + BTC",
    "cto_pea_btc": "Portfolio",
}
INCOME_TYPES = {"DIVIDEND", "INTEREST_PAYMENT"}
# In-kind delivery rows that some Trade Republic exports emit twice for the
# same existing position (a mirrored snapshot with a new transaction id and a
# near-identical timestamp).  Adding those shares would double-count holdings.
MIRROR_RECEIPT_TYPES = {"FREE_RECEIPT", "FREE_DELIVERY"}
STANDALONE_CASH_TYPES = {
    "CARD_ORDERING_FEE", "TAX_OPTIMIZATION", "FREE_DELIVERY", "FREE_RECEIPT",
    "BENEFITS_SAVEBACK", "REFERRAL",
}

_model_cache: dict[tuple, dict] = {}


def _parse_iso(value: str) -> date:
    return date.fromisoformat(value[:10])


def _subtract_months(day: date, months: int) -> date:
    month = day.month - months
    year = day.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    # Clamp the day to the last valid day of the target month.
    for candidate in (day.day, 30, 29, 28):
        try:
            return date(year, month, candidate)
        except ValueError:
            continue
    return date(year, month, 1)


def period_start(period: str, end: date, inception: date) -> date:
    if period == "1D":
        return end - timedelta(days=1)
    if period == "1W":
        return end - timedelta(days=7)
    if period == "1M":
        return _subtract_months(end, 1)
    if period == "3M":
        return end - timedelta(days=91)
    if period == "6M":
        return end - timedelta(days=182)
    if period == "YTD":
        return date(end.year, 1, 1)
    if period == "1Y":
        return _subtract_months(end, 12)
    if period == "5Y":
        return _subtract_months(end, 60)
    return inception


def _at(dates: list[str], values: list[float], day: str, default: float | None = None) -> float | None:
    index = bisect.bisect_right(dates, day) - 1
    if index < 0:
        return values[0] if values else default
    return values[index]


class _Series:
    def __init__(self, rows: Iterable[dict], value_key: str = "raw_close"):
        pairs = []
        for row in rows:
            value = row.get(value_key)
            if value is None:
                value = row.get("close")
            if value is not None:
                pairs.append((row["date"], float(value)))
        pairs.sort(key=lambda item: item[0])
        self.dates = [p[0] for p in pairs]
        self.values = [p[1] for p in pairs]

    def at(self, day: str) -> float | None:
        return _at(self.dates, self.values, day)

    def latest(self) -> tuple[str, float] | None:
        if not self.dates:
            return None
        return self.dates[-1], self.values[-1]


class _Fx:
    def __init__(self, rows: Iterable[dict], fallback: float | None = None):
        pairs = [(r["date"], 1.0 / float(r["rate"])) for r in rows if r.get("rate")]
        pairs.sort(key=lambda item: item[0])
        self.dates = [p[0] for p in pairs]
        self.values = [p[1] for p in pairs]
        self.fallback = fallback if fallback else 1.0

    def at(self, day: str) -> float:
        value = _at(self.dates, self.values, day, self.fallback)
        return float(value) if value else self.fallback


def load_context() -> dict:
    txs = db.all_transactions()
    instruments = db.get_instruments()
    prices = db.get_prices()
    splits = db.get_splits()
    fx = db.get_fx()
    overrides = db.get_holding_overrides()
    return {
        "txs": txs,
        "instruments": instruments,
        "prices": prices,
        "splits": splits,
        "fx": fx,
        "overrides": overrides,
        "settings": {
            "include_cash": db.get_meta("include_cash", "auto"),
            "risk_free": float(db.get_meta("risk_free", "0") or 0),
            "default_benchmark": db.get_meta("default_benchmark", ""),
        },
    }


def _override_price_eur(ctx: dict, override: dict | None, day: str) -> float | None:
    if not override or override.get("price") is None:
        return None
    price = float(override.get("price") or 0.0)
    currency = (override.get("price_currency") or "EUR").upper()
    if currency == "EUR":
        return price
    fx_rows = ctx["fx"].get(currency) or []
    if fx_rows:
        return price * _Fx(fx_rows).at(day)
    for tx in reversed(ctx["txs"]):
        original = (tx.get("original_currency") or "").upper()
        current = (tx.get("currency") or "").upper()
        rate = tx.get("fx_rate")
        if rate and (original == currency or current == currency):
            return price / float(rate)
    return price


def _symbol_price_info(
    ctx: dict,
    symbol: str,
    end: date,
    fallback: dict[str, float] | None = None,
    override: dict | None = None,
) -> dict:
    if override and override.get("price") is not None:
        currency = (override.get("price_currency") or "EUR").upper()
        price_native = float(override.get("price") or 0.0)
        return {
            "price_native": price_native,
            "price_eur": _override_price_eur(ctx, override, end.isoformat()) or 0.0,
            "currency": currency,
            "price_date": None,
            "day_change": None,
            "stale": False,
        }
    inst = ctx["instruments"].get(symbol) or {}
    currency = (inst.get("currency") or "EUR").upper()
    price_native, price_date, day_change = _latest_price(ctx, symbol)
    stale = False
    if price_native is None:
        fallback = fallback if fallback is not None else _price_eur_fallback(ctx["txs"])
        price_native = fallback.get(symbol, 0.0)
        price_date = None
        day_change = None
        stale = True
    fx_factor = 1.0
    if currency != "EUR" and price_native is not None:
        fx_rows = ctx["fx"].get(currency) or []
        if fx_rows:
            fx_factor = _Fx(fx_rows).at(price_date or end.isoformat())
        else:
            for tx in reversed(ctx["txs"]):
                if ((tx.get("original_currency") or "").upper() == currency
                        and tx.get("fx_rate")):
                    fx_factor = 1.0 / float(tx["fx_rate"])
                    break
    if stale:
        price_eur = price_native
        currency = "EUR"
    else:
        price_eur = (price_native or 0.0) * fx_factor
    return {
        "price_native": price_native,
        "price_eur": price_eur,
        "currency": currency,
        "price_date": price_date,
        "day_change": day_change,
        "stale": stale,
    }


def _price_eur_fallback(txs: list[dict]) -> dict[str, float]:
    """Fallback EUR price per share from trade rows, used until prices exist.

    Trades and priced share receipts are valid price sources: dividends
    and splits also carry a symbol and sometimes a tiny per-share price, which
    must never be mistaken for the security's price.
    """
    out: dict[str, float] = {}
    for tx in txs:
        symbol = tx.get("symbol") or ""
        if not symbol or (tx.get("type") not in TRADE_TYPES and tx.get("type") != 'FREE_RECEIPT'):
            continue
        price = float(tx.get("price") or 0)
        fx_rate = tx.get("fx_rate")
        original_currency = (tx.get("original_currency") or "").upper()
        currency = (tx.get("currency") or "EUR").upper()
        if price <= 0 and tx.get("shares"):
            price = abs(float(tx.get("amount") or 0)) / abs(float(tx["shares"]))
        if price <= 0:
            continue
        if original_currency and original_currency != "EUR" and fx_rate:
            price = price / float(fx_rate)
        elif currency != "EUR" and fx_rate:
            price = price / float(fx_rate)
        out[symbol] = price
    return out


def _tx_shares(tx: dict) -> float:
    shares = abs(float(tx.get("shares") or 0))
    if shares:
        return shares
    price = float(tx.get("price") or 0)
    if price > 0:
        return abs(float(tx.get("amount") or 0)) / price
    return 0.0


def _trade_external(tx: dict) -> float:
    tx_type = tx.get("type") or ""
    if tx_type in TRADE_TYPES:
        return -float(tx.get("cash_flow") or 0)
    if tx_type in IN_KIND_TYPES or (tx_type == "GIFT" and float(tx.get("shares") or 0) > 0):
        return float(tx.get("external_flow") or 0)
    return 0.0


def _split_ratio(tx: dict, position: float) -> float:
    description = tx.get("description") or ""
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*[:/]\s*(\d+(?:[.,]\d+)?)", description)
    if match:
        try:
            numerator = float(match.group(1).replace(",", "."))
            denominator = float(match.group(2).replace(",", "."))
            if denominator and numerator / denominator > 0:
                return numerator / denominator
        except ValueError:
            pass
    shares = abs(float(tx.get("shares") or 0))
    if position > 0 and shares > 0:
        if shares > position * 1.15:
            return shares / position
        return (position + shares) / position
    return 1.0


def simulate(
    ctx: dict,
    txs: list[dict],
    inception: date,
    end: date,
    cash_mode: str,
    external_fn: Callable[[dict], float],
    market_dates: set[str] | None = None,
) -> dict:
    """Simulate a daily valuation series.

    ``cash_mode`` is ``full`` (all cash flows), ``holdings`` (only dividends /
    fees are kept as cash) or ``none`` (holdings only).
    """
    by_date: dict[str, list[dict]] = defaultdict(list)
    for tx in txs:
        by_date[tx["date"]].append(tx)

    # Pair unambiguous old/new ISIN legs before simulation: the export need
    # not list the outgoing security first. Carry its basis to the successor.
    merger_groups = defaultdict(list)
    for tx in txs:
        if tx['type'] == 'MERGER':
            merger_groups[(tx['date'], tx['account_type'], tx['name'])].append(tx)
    merger_successor = {}
    for legs in merger_groups.values():
        outgoing = [t for t in legs if t['shares'] < 0]
        incoming = [t for t in legs if t['shares'] > 0]
        if len(outgoing) == len(incoming) == 1:
            merger_successor[id(outgoing[0])] = incoming[0]['symbol']

    prices = ctx["prices"]
    instruments = ctx["instruments"]
    fallback_prices = _price_eur_fallback(txs)
    series_cache: dict[str, _Series] = {}
    currency_cache: dict[str, str] = {}
    for symbol, rows in prices.items():
        series_cache[symbol] = _Series(rows, "raw_close")

    fx_cache: dict[str, _Fx] = {}
    fallback_fx: dict[str, float] = {}
    for tx in txs:
        cur = (tx.get("original_currency") or "").upper()
        if cur and cur != "EUR" and tx.get("fx_rate"):
            fallback_fx[cur] = 1.0 / float(tx["fx_rate"])
        cur2 = (tx.get("currency") or "EUR").upper()
        if cur2 != "EUR" and tx.get("fx_rate"):
            fallback_fx.setdefault(cur2, 1.0 / float(tx["fx_rate"]))
    for currency, rows in ctx["fx"].items():
        fx_cache[currency] = _Fx(rows, fallback_fx.get(currency))

    for symbol, inst in instruments.items():
        currency_cache[symbol] = (inst.get("currency") or "").upper()
    # Instruments without market prices fall back to a EUR-converted
    # transaction price (``_price_eur_fallback``), so their currency is EUR.
    tx_currency: dict[str, str] = {}
    for tx in txs:
        symbol = tx.get("symbol") or ""
        original = (tx.get("original_currency") or "").upper()
        if symbol and original:
            tx_currency[symbol] = original
    for symbol in list(currency_cache):
        if symbol not in ctx["prices"]:
            currency_cache[symbol] = "EUR"
        elif not currency_cache[symbol]:
            currency_cache[symbol] = tx_currency.get(symbol, "EUR")

    def price_at(symbol: str, day: str) -> float:
        series = series_cache.get(symbol)
        if series and series.values:
            value = series.at(day)
            if value is not None:
                return value
        return fallback_prices.get(symbol, 0.0)

    def fx_at(symbol: str, day: str) -> float:
        currency = currency_cache.get(symbol)
        if not currency:
            currency = "EUR"
        if currency == "EUR":
            return 1.0
        lookup = fx_cache.get(currency)
        if lookup:
            return lookup.at(day)
        return fallback_fx.get(currency, 1.0)

    yahoo_splits_by_date: dict[str, list[tuple[str, float]]] = defaultdict(list)
    yahoo_split_dates: dict[str, list[date]] = defaultdict(list)
    for symbol, rows in ctx["splits"].items():
        for row in rows:
            yahoo_splits_by_date[row["date"]].append((symbol, float(row["ratio"])))
            yahoo_split_dates[symbol].append(_parse_iso(row["date"]))

    # Group repeated in-kind receipts.  When the same receipt (same date,
    # type, symbol and share count) appears more than once and already
    # matches the position held at that date, it is a mirror/duplicate of the
    # existing holding rather than new shares.
    receipt_groups: dict[tuple, list[str]] = defaultdict(list)
    for tx in txs:
        tx_type = tx.get("type") or ""
        symbol = tx.get("symbol") or ""
        if tx_type in MIRROR_RECEIPT_TYPES and symbol:
            shares = _tx_shares(tx)
            if shares > 0:
                receipt_groups[(tx["date"], tx_type, symbol, round(shares, 8))].append(tx.get("transaction_id") or "")
    mirror_receipts = {key for key, ids in receipt_groups.items() if len(ids) >= 2}

    # An IPO allocation can have a blank BUY amount because the subscription
    # already paid for it. Match the net principal to the trade within a cent.
    prepaid = defaultdict(float)
    prepaid_fees = defaultdict(float)
    for tx in txs:
        if tx['type'] == 'IPO_SUBSCRIPTION' and not tx.get('shares'):
            key = (tx['account_type'], tx['symbol'])
            prepaid[key] -= tx['amount']
            prepaid_fees[key] -= tx['fee'] + tx['tax']

    positions: dict[str, float] = defaultdict(float)
    cost: dict[str, float] = defaultdict(float)
    cash = 0.0
    realized = 0.0
    income = 0.0
    invested = 0.0

    dates: list[str] = []
    values: list[float] = []
    cashes: list[float] = []
    holdings_values: list[float] = []
    externals: list[float] = []
    investeds: list[float] = []
    daily_returns: list[float] = []
    twr_values: list[float] = []
    twr = 1.0
    previous_value = 0.0
    day = inception

    while day <= end:
        day_s = day.isoformat()

        for symbol, ratio in yahoo_splits_by_date.get(day_s, []):
            if symbol in positions:
                positions[symbol] *= ratio

        external_today = 0.0
        for tx in by_date.get(day_s, []):
            tx_type = tx.get("type") or ""
            symbol = tx.get("symbol") or ""
            shares = _tx_shares(tx)
            if (
                tx_type in MIRROR_RECEIPT_TYPES
                and symbol
                and shares > 0
                and (tx["date"], tx_type, symbol, round(shares, 8)) in mirror_receipts
            ):
                held = positions.get(symbol, 0.0)
                if held > 0 and abs(held - shares) <= max(1e-6, held * 0.01):
                    continue
            cash_flow = float(tx.get("cash_flow") or 0)
            external_today += external_fn(tx)

            if tx_type in TRADE_TYPES:
                if tx_type in {"BUY", "IPO_SUBSCRIPTION"}:
                    if symbol and shares:
                        positions[symbol] += shares
                        cost[symbol] += -cash_flow
                        key = (tx['account_type'], symbol)
                        if (cash_mode == 'full' and tx_type == 'BUY' and prepaid.get(key, 0) > 0
                                and abs(prepaid[key] + tx['amount']) < 0.005
                                and any(t['type'] == 'IPO_SUBSCRIPTION' and t['symbol'] == symbol
                                        and t['account_type'] == key[0] and t['amount'] > 0
                                        for t in by_date[day_s])):
                            cash_flow -= tx['amount']
                            cost[symbol] += prepaid_fees[key]
                            prepaid.pop(key)
                else:  # SELL
                    if symbol:
                        held = positions.get(symbol, 0.0)
                        average = (cost.get(symbol, 0.0) / held) if held > 0 else 0.0
                        positions[symbol] = held - shares
                        cost[symbol] = cost.get(symbol, 0.0) - average * shares
                        realized += cash_flow - average * shares
                if cash_mode == "full":
                    cash += cash_flow

            elif tx_type == "SPLIT":
                if symbol:
                    split_day = _parse_iso(tx["date"])
                    has_yahoo = any(
                        abs((split_day - existing).days) <= 10
                        for existing in yahoo_split_dates.get(symbol, [])
                    )
                    if not has_yahoo:
                        ratio = _split_ratio(tx, positions.get(symbol, 0.0))
                        if ratio and ratio != 1:
                            positions[symbol] *= ratio

            elif tx_type == "MERGER":
                if symbol and shares:
                    delta = tx['shares']
                    if delta < 0 and positions[symbol] > 0:
                        basis = cost[symbol] * min(-delta / positions[symbol], 1)
                        cost[symbol] -= basis
                        if id(tx) in merger_successor:
                            cost[merger_successor[id(tx)]] += basis
                    positions[symbol] += delta
                if cash_mode == "full":
                    cash += cash_flow

            elif tx_type in IN_KIND_TYPES or (tx_type == "GIFT" and shares > 0):
                if symbol and shares:
                    positions[symbol] += shares
                    value = float(tx.get("external_flow") or 0)
                    if not value:
                        value = shares * float(tx.get("price") or 0)
                        fx_rate = tx.get("fx_rate")
                        if fx_rate:
                            value = value / float(fx_rate)
                    cost[symbol] += value
                    if tx_type == 'FREE_RECEIPT' and not tx.get('external_flow'):
                        # Unpriced transferred shares are a contribution, not a trading gain.
                        external_today += shares * price_at(symbol, day_s) * fx_at(symbol, day_s)
                if cash_mode == "full":
                    cash += cash_flow
                elif cash_mode == "holdings":
                    cash += cash_flow

            else:
                if cash_mode == "full":
                    cash += cash_flow
                elif cash_mode == "holdings":
                    if tx_type in INCOME_TYPES:
                        cash += cash_flow
                        income += cash_flow
                    elif tx_type in STANDALONE_CASH_TYPES:
                        cash += cash_flow

        holdings_value = 0.0
        for symbol, shares in positions.items():
            if abs(shares) < 1e-12:
                continue
            holdings_value += shares * price_at(symbol, day_s) * fx_at(symbol, day_s)

        total = holdings_value + cash
        if previous_value > 0.01:
            denominator = previous_value + external_today
            if denominator > 0.01:
                daily_return = total / denominator - 1.0
            else:
                daily_return = 0.0
        else:
            daily_return = 0.0
        # Guard against absurd values from incomplete data.
        if not math.isfinite(daily_return) or abs(daily_return) > 5:
            daily_return = 0.0
        twr *= 1.0 + daily_return
        invested += external_today

        dates.append(day_s)
        values.append(total)
        cashes.append(cash)
        holdings_values.append(holdings_value)
        externals.append(external_today)
        investeds.append(invested)
        daily_returns.append(daily_return)
        twr_values.append(twr)
        previous_value = total
        day += timedelta(days=1)

    return {
        "dates": dates,
        "value": values,
        "cash": cashes,
        "holdings": holdings_values,
        "external": externals,
        "invested": investeds,
        "daily_return": daily_returns,
        "twr": twr_values,
        "positions": dict(positions),
        "cost": dict(cost),
        "realized": realized,
        "income": income,
    }


def _derive_bucket(total: dict, pea: dict, btc: dict) -> dict:
    dates = total["dates"]
    values, cash, holdings, externals, investeds, daily, twr = [], [], [], [], [], [], []
    twr_value = 1.0
    previous = 0.0
    for i, _ in enumerate(dates):
        value = total["value"][i] - pea["value"][i] - btc["value"][i]
        external = total["external"][i] - pea["external"][i] - btc["external"][i]
        if previous > 0.01:
            denominator = previous + external
            ret = value / denominator - 1.0 if denominator > 0.01 else 0.0
        else:
            ret = 0.0
        if not math.isfinite(ret) or abs(ret) > 5:
            ret = 0.0
        twr_value *= 1.0 + ret
        values.append(value)
        cash.append(total["cash"][i] - pea["cash"][i] - btc["cash"][i])
        holdings.append(total["holdings"][i] - pea["holdings"][i] - btc["holdings"][i])
        externals.append(external)
        investeds.append(total["invested"][i] - pea["invested"][i] - btc["invested"][i])
        daily.append(ret)
        twr.append(twr_value)
        previous = value
    return {
        "dates": dates, "value": values, "cash": cash, "holdings": holdings,
        "external": externals, "invested": investeds, "daily_return": daily,
        "twr": twr, "positions": {}, "cost": {}, "realized": 0.0, "income": 0.0,
    }


def _combine_series(series_list: list[dict]) -> dict:
    """Combine aligned daily series into one cash-flow-adjusted TWR series."""
    if not series_list:
        raise ValueError("At least one series is required.")
    dates = series_list[0]["dates"]
    values, cash, holdings, externals, investeds, daily, twr = [], [], [], [], [], [], []
    twr_value = 1.0
    previous = 0.0
    for i, _ in enumerate(dates):
        value = sum(series["value"][i] for series in series_list)
        external = sum(series["external"][i] for series in series_list)
        if previous > 0.01:
            denominator = previous + external
            ret = value / denominator - 1.0 if denominator > 0.01 else 0.0
        else:
            ret = 0.0
        if not math.isfinite(ret) or abs(ret) > 5:
            ret = 0.0
        twr_value *= 1.0 + ret
        values.append(value)
        cash.append(sum(series["cash"][i] for series in series_list))
        holdings.append(sum(series["holdings"][i] for series in series_list))
        externals.append(external)
        investeds.append(sum(series["invested"][i] for series in series_list))
        daily.append(ret)
        twr.append(twr_value)
        previous = value
    return {
        "dates": dates, "value": values, "cash": cash, "holdings": holdings,
        "external": externals, "invested": investeds, "daily_return": daily,
        "twr": twr, "positions": {}, "cost": {}, "realized": 0.0, "income": 0.0,
    }


def build_model(force: bool = False) -> dict:
    version = db.get_data_version()
    include_cash_setting = str(db.get_meta("include_cash", "auto"))
    cache_key = (str(db.current_path()), version, include_cash_setting, db.get_meta("risk_free", "0"))
    if not force and cache_key in _model_cache:
        return _model_cache[cache_key]

    ctx = load_context()
    txs = ctx["txs"]
    if not txs:
        model = {
            "empty": True, "ctx": ctx, "mode": "none", "inception": None,
            "end": date.today(), "total": None, "pea": None, "btc": None,
            "cto": None, "cto_pea": None, "market_dates": [],
        }
        _model_cache[cache_key] = model
        return model

    inception = min(_parse_iso(tx["date"]) for tx in txs)
    end = date.today()
    has_deposits = any(
        (tx.get("type") in EXTERNAL_IN_TYPES and float(tx.get("cash_flow") or 0) > 0)
        for tx in txs
    )
    if include_cash_setting in {"1", "true", "on", "yes"}:
        mode = "full"
    elif include_cash_setting in {"0", "false", "off", "no"}:
        mode = "holdings"
    else:
        mode = "full" if has_deposits else "holdings"

    total = simulate(ctx, txs, inception, end, mode, lambda tx: float(tx.get("external_flow") or 0) if mode == "full" else _trade_external(tx))
    pea_txs = [tx for tx in txs if (tx.get("account_type") or "") == "PEA"]
    btc_txs = [tx for tx in txs if (tx.get("symbol") or "").upper() == "BTC" or (tx.get("asset_class") or "") == "CRYPTO"]
    cto_txs = [
        tx for tx in txs
        if (tx.get("account_type") or "") != "PEA"
        and not ((tx.get("symbol") or "").upper() == "BTC" or (tx.get("asset_class") or "") == "CRYPTO")
    ]
    pea = simulate(ctx, pea_txs, inception, end, mode, lambda tx: float(tx.get("external_flow") or 0) if mode == "full" else _trade_external(tx))
    btc = simulate(ctx, btc_txs, inception, end, "none", _trade_external)
    cto_sim = simulate(ctx, cto_txs, inception, end, mode, lambda tx: float(tx.get("external_flow") or 0) if mode == "full" else _trade_external(tx))
    cto = _derive_bucket(total, pea, btc)
    cto_pea = _combine_series([cto, pea])

    market_dates: set[str] = set()
    for rows in ctx["prices"].values():
        for row in rows:
            if inception.isoformat() <= row["date"] <= end.isoformat():
                market_dates.add(row["date"])
    market_dates.add(end.isoformat())
    market_dates = sorted(market_dates)

    model = {
        "empty": False,
        "ctx": ctx,
        "mode": mode,
        "has_deposits": has_deposits,
        "inception": inception,
        "end": end,
        "total": total,
        "pea": pea,
        "btc": btc,
        "cto": cto,
        "cto_pea": cto_pea,
        "cto_sim": cto_sim,
        "market_dates": market_dates,
    }
    _apply_holding_overrides(model, ctx, end)
    _model_cache[cache_key] = model
    return model


def _apply_holding_overrides(model: dict, ctx: dict, end: date) -> None:
    """Apply row-level holding edits to each bucket's current snapshot."""
    overrides = ctx.get("overrides") or {}
    if not overrides:
        return
    sources = {
        "CTO": model["cto_sim"],
        "PEA": model["pea"],
        "BTC": model["btc"],
    }
    fallback = _price_eur_fallback(ctx["txs"])
    for (bucket, symbol), override in overrides.items():
        source = sources.get(bucket)
        if not source:
            continue
        current_shares = float(source["positions"].get(symbol, 0.0) or 0.0)
        current_cost = float(source["cost"].get(symbol, 0.0) or 0.0)
        shares = (
            float(override["shares"])
            if override.get("shares") is not None else current_shares
        )
        if override.get("average_cost") is not None:
            average_cost = float(override["average_cost"])
        else:
            average_cost = current_cost / current_shares if current_shares else 0.0
        target_cost = shares * average_cost

        current_info = _symbol_price_info(ctx, symbol, end, fallback)
        current_price_eur = float(current_info.get("price_eur") or 0.0)
        target_price_eur = current_price_eur
        if override.get("price") is not None:
            target_price_eur = _override_price_eur(ctx, override, end.isoformat()) or 0.0
        delta = shares * target_price_eur - current_shares * current_price_eur

        if abs(shares) < 1e-12:
            source["positions"].pop(symbol, None)
            source["cost"].pop(symbol, None)
        else:
            source["positions"][symbol] = shares
            source["cost"][symbol] = target_cost

        targets = [source, model["total"]]
        if bucket == "CTO":
            targets.append(model["cto"])
        for series in targets:
            if series.get("value"):
                series["value"][-1] += delta
            if series.get("holdings"):
                series["holdings"][-1] += delta
            if len(series['value']) > 1:
                previous = series['value'][-2]
                denominator = previous + series['external'][-1]
                ret = series['value'][-1] / denominator - 1 if min(previous, denominator) > 0.01 else 0
                series['daily_return'][-1] = ret if math.isfinite(ret) and abs(ret) <= 5 else 0
                series['twr'][-1] = series['twr'][-2] * (1 + series['daily_return'][-1])
    model["cto_pea"] = _combine_series([model["cto"], model["pea"]])


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def _series_at(dates: list[str], values: list[float], day: str) -> float | None:
    return _at(dates, values, day)


def _return_between(series: dict, start: date, end: date) -> tuple[float | None, date, date]:
    dates = series["dates"]
    if not dates:
        return None, start, end
    twr = series["twr"]
    end_s = end.isoformat()
    start_s = start.isoformat()
    end_index = bisect.bisect_right(dates, end_s) - 1
    start_index = bisect.bisect_right(dates, start_s) - 1
    if end_index < 0:
        return None, start, end
    if start_index < 0:
        start_index = 0
    if end_index <= start_index:
        return 0.0, _parse_iso(dates[start_index]), _parse_iso(dates[end_index])
    base = twr[start_index]
    if base <= 0:
        return None, _parse_iso(dates[start_index]), _parse_iso(dates[end_index])
    return twr[end_index] / base - 1.0, _parse_iso(dates[start_index]), _parse_iso(dates[end_index])


def _last_market_return(series: dict, market_dates: list[str]) -> float | None:
    dates = series["dates"]
    twr = series["twr"]
    if len(dates) < 2:
        return None
    market = [d for d in market_dates if d >= dates[0]]
    if len(market) < 2:
        market = dates
    for i in range(len(market) - 1, 0, -1):
        end_index = bisect.bisect_right(dates, market[i]) - 1
        start_index = bisect.bisect_right(dates, market[i - 1]) - 1
        if end_index > start_index >= 0 and twr[start_index] > 0:
            value = twr[end_index] / twr[start_index] - 1.0
            if abs(value) > 1e-9:
                return value
    return 0.0


def period_metrics(series: dict, market_dates: list[str], inception: date, end: date) -> dict:
    out = {}
    for period in PERIODS:
        if period == "1D":
            value = _last_market_return(series, market_dates)
            out[period] = {
                "return": value, "start": None, "end": end.isoformat(),
                "partial": False, "annualized": None,
            }
            continue
        requested_start = inception if period == "ALL" else period_start(period, end, inception)
        effective_start = max(requested_start, inception)
        partial = requested_start < inception
        value, actual_start, actual_end = _return_between(series, effective_start, end)
        days = max((actual_end - actual_start).days, 1)
        annualized = None
        if value is not None and days >= 30 and value > -1:
            annualized = (1.0 + value) ** (365.0 / days) - 1.0
        out[period] = {
            "return": value,
            "start": actual_start.isoformat(),
            "end": actual_end.isoformat(),
            "partial": partial,
            "annualized": annualized,
        }
    return out


def _market_return_series(series: dict, market_dates: list[str]) -> list[float]:
    dates = series["dates"]
    twr = series["twr"]
    returns = []
    for i in range(1, len(market_dates)):
        end_index = bisect.bisect_right(dates, market_dates[i]) - 1
        start_index = bisect.bisect_right(dates, market_dates[i - 1]) - 1
        if end_index > start_index >= 0 and twr[start_index] > 0:
            returns.append(twr[end_index] / twr[start_index] - 1.0)
    return returns


def risk_metrics(series: dict, market_dates: list[str], risk_free: float = 0.0) -> dict:
    twr = series["twr"]
    dates = series["dates"]
    if not twr or len(dates) < 2:
        return {
            "cagr": None, "volatility": None, "sharpe": None,
            "max_drawdown": None, "total_return": None,
        }
    total_return = twr[-1] - 1.0
    days = max((_parse_iso(dates[-1]) - _parse_iso(dates[0])).days, 1)
    cagr = None
    if twr[-1] > 0 and days >= 30:
        cagr = twr[-1] ** (365.0 / days) - 1.0
    returns = _market_return_series(series, market_dates)
    volatility = None
    sharpe = None
    if len(returns) > 2:
        volatility = statistics.stdev(returns) * math.sqrt(252)
        if volatility > 0 and cagr is not None:
            sharpe = (cagr - risk_free) / volatility
    peak = -math.inf
    max_dd = 0.0
    for value in twr:
        peak = max(peak, value)
        if peak > 0:
            max_dd = min(max_dd, value / peak - 1.0)
    return {
        "cagr": cagr,
        "volatility": volatility,
        "sharpe": sharpe,
        "max_drawdown": max_dd,
        "total_return": total_return,
        "days": days,
    }


def _downsample(dates: list[str], values: list[float], max_points: int = 900) -> list[dict]:
    if len(dates) <= max_points:
        return [{"date": d, "value": v} for d, v in zip(dates, values)]
    step = max(1, len(dates) // max_points)
    out = [{"date": dates[i], "value": values[i]} for i in range(0, len(dates), step)]
    if out[-1]["date"] != dates[-1]:
        out.append({"date": dates[-1], "value": values[-1]})
    return out


def _bucket_summary(series: dict, market_dates: list[str], inception: date, end: date, risk_free: float) -> dict:
    final_value = series["value"][-1] if series["value"] else 0.0
    invested = series["invested"][-1] if series["invested"] else 0.0
    pnl = final_value - invested
    return {
        "value": final_value,
        "cash": series["cash"][-1] if series["cash"] else 0.0,
        "holdings": series["holdings"][-1] if series["holdings"] else 0.0,
        "invested": invested,
        "pnl": pnl,
        "pnl_pct": (pnl / invested) if invested > 0 else None,
        "periods": period_metrics(series, market_dates, inception, end),
        "risk": risk_metrics(series, market_dates, risk_free),
        "realized": series.get("realized", 0.0),
        "income": series.get("income", 0.0),
    }


# ---------------------------------------------------------------------------
# Holdings and summary
# ---------------------------------------------------------------------------


def _latest_price(ctx: dict, symbol: str) -> tuple[float | None, str | None, float | None]:
    """Return (native price, date, day change) using the latest cached close."""
    rows = ctx["prices"].get(symbol) or []
    if not rows:
        return None, None, None
    series = _Series(rows, "raw_close")
    latest = series.latest()
    if not latest:
        return None, None, None
    day, price = latest
    change = None
    if len(series.values) > 1 and series.values[-2]:
        change = series.values[-1] / series.values[-2] - 1.0
    return price, day, change


def holdings_table(model: dict) -> list[dict]:
    ctx = model["ctx"]
    total = model["total"]
    pea = model["pea"]
    btc = model["btc"]
    cto = model["cto_sim"]
    instruments = ctx["instruments"]
    fallback = _price_eur_fallback(ctx["txs"])
    overrides = ctx.get("overrides") or {}
    total_value = total["value"][-1] if total["value"] else 0.0

    symbols = set(cto["positions"]) | set(pea["positions"]) | set(btc["positions"])
    rows: list[dict] = []
    for symbol in symbols:
        pea_shares = pea["positions"].get(symbol, 0.0)
        btc_shares = btc["positions"].get(symbol, 0.0)
        cto_shares = cto["positions"].get(symbol, 0.0)
        pea_cost = pea["cost"].get(symbol, 0.0)
        btc_cost = btc["cost"].get(symbol, 0.0)
        cto_cost = cto["cost"].get(symbol, 0.0)
        inst = instruments.get(symbol) or {}

        for bucket, shares, cost in (
            ("CTO", cto_shares, cto_cost),
            ("PEA", pea_shares, pea_cost),
            ("BTC", btc_shares, btc_cost),
        ):
            if abs(shares) < 1e-9:
                continue
            override = overrides.get((bucket, symbol))
            price_info = _symbol_price_info(ctx, symbol, model["end"], fallback, override)
            price_native = price_info["price_native"]
            price_eur = price_info["price_eur"]
            currency = price_info["currency"]
            price_date = price_info["price_date"]
            day_change = price_info["day_change"]
            stale = price_info["stale"]
            market_value = shares * price_eur
            average_cost = cost / shares if shares else 0.0
            pnl = market_value - cost
            rows.append({
                "symbol": symbol,
                "name": inst.get("resolved_name") or inst.get("name") or symbol,
                "asset_class": inst.get("asset_class") or ("CRYPTO" if bucket == "BTC" else ""),
                "bucket": bucket,
                "shares": shares,
                "average_cost": average_cost,
                "price_native": price_native,
                "price_eur": price_eur,
                "currency": currency,
                "price_date": price_date,
                "day_change": day_change,
                "market_value": market_value,
                "cost": cost,
                "pnl": pnl,
                "pnl_pct": (pnl / cost) if cost > 0 else None,
                "weight": (market_value / total_value) if total_value > 0 else None,
                "yahoo_symbol": inst.get("yahoo_symbol"),
                "status": inst.get("status") or "pending",
                "stale": stale,
                "manual": bool(override),
            })
    rows.sort(key=lambda row: row["market_value"], reverse=True)
    return rows


def _allocation(model: dict, holdings: list[dict]) -> dict:
    total = model["total"]
    by_bucket = {
        "CTO": model["cto"]["value"][-1] if model["cto"]["value"] else 0.0,
        "PEA": model["pea"]["value"][-1] if model["pea"]["value"] else 0.0,
        "BTC": model["btc"]["value"][-1] if model["btc"]["value"] else 0.0,
    }
    by_asset: dict[str, float] = {}
    for row in holdings:
        asset = row["asset_class"] or "OTHER"
        by_asset[asset] = by_asset.get(asset, 0.0) + row["market_value"]
    cash = total["cash"][-1] if total["cash"] else 0.0
    if cash > 0:
        by_asset["CASH"] = by_asset.get("CASH", 0.0) + cash
    by_symbol = {}
    for row in holdings:
        by_symbol[row["name"]] = by_symbol.get(row["name"], 0.0) + row["market_value"]
    if cash > 0:
        by_symbol["Cash"] = by_symbol.get("Cash", 0.0) + cash
    ordered = sorted(by_symbol.items(), key=lambda item: item[1], reverse=True)
    top = ordered[:12]
    if len(ordered) > 12:
        top.append(("Other", sum(value for _, value in ordered[12:])))
    return {
        "by_bucket": by_bucket,
        "by_asset": by_asset,
        "by_symbol": [{"name": name, "value": value} for name, value in top],
    }


def _warnings(model: dict, holdings: list[dict]) -> list[str]:
    warnings: list[str] = []
    ctx = model["ctx"]
    total = model["total"]
    end = model["end"]
    unresolved = []
    low_confidence = []
    stale = []
    for symbol, inst in ctx["instruments"].items():
        if not any((tx.get("symbol") or "") == symbol for tx in ctx["txs"]):
            continue
        if not inst.get("yahoo_symbol") or inst.get("status") == "unresolved":
            unresolved.append(f"{symbol} ({inst.get('name') or 'unknown'})")
        elif inst.get("status") == "low_confidence":
            low_confidence.append(f"{symbol} → {inst.get('yahoo_symbol')}")
        rows = ctx["prices"].get(symbol) or []
        if rows:
            last = rows[-1]["date"]
            if (_parse_iso(last) < end - timedelta(days=7)):
                stale.append(f"{symbol} (last {last})")
    if unresolved:
        warnings.append(
            "No market data found for " + ", ".join(unresolved[:6]) +
            ("…" if len(unresolved) > 6 else "") +
            ". Their last transaction price is used."
        )
    if low_confidence:
        warnings.append(
            "Check these low-confidence ticker mappings in Settings: " +
            ", ".join(low_confidence[:6]) + ("…" if len(low_confidence) > 6 else "")
        )
    if stale:
        warnings.append(
            "Some prices are stale: " + ", ".join(stale[:6]) +
            ("…" if len(stale) > 6 else "") + ". Use Refresh prices."
        )
    cash = total["cash"][-1] if total["cash"] else 0.0
    if cash < -1:
        warnings.append(
            "The cash balance is negative. The CSV may not include deposits/withdrawals; "
            "performance can be distorted."
        )
    if model["mode"] == "holdings":
        warnings.append(
            "No cash deposits were detected, so holdings-only performance is shown. "
            "Trades are treated as contributions/withdrawals."
        )
    if not ctx["prices"]:
        warnings.append("No market prices are cached yet. Use Refresh prices.")
    if not db.get_meta("last_refresh", ""):
        warnings.append("Market data has not been refreshed yet.")
    return warnings


def summary() -> dict:
    from . import connectors

    model = build_model()
    stats = db.get_stats()
    account_overview = connectors.overview_account_stats(model)
    if model.get("empty"):
        if not account_overview["has_accounts"]:
            return {
                "empty": True,
                "stats": stats,
                "settings": model["ctx"]["settings"],
                "refreshing": market.get_refresh_status(),
            }
        today = date.today()
        ext = account_overview["external"]
        bucket_summaries = {
            key: {
                "value": ext[key.lower()],
                "cash": 0.0,
                "holdings": ext[key.lower()],
                "invested": ext[key.lower()],
                "pnl": 0.0,
                "pnl_pct": None,
                "periods": {},
                "risk": {},
                "realized": 0.0,
                "unrealized": 0.0,
                "income": 0.0,
                "active": abs(ext[key.lower()]) > 1e-9,
            }
            for key in ("CTO", "PEA", "BTC")
        }
        by_asset: dict[str, float] = {}
        if abs(ext["cash"]) > 1e-9:
            by_asset["CASH"] = ext["cash"]
        for key in ("cto", "pea", "btc"):
            if abs(ext[key]) > 1e-9:
                by_asset["CONNECTED_" + key.upper()] = ext[key]
        during_today = date.today().isoformat()
        return {
            "empty": False,
            "total_value": account_overview["total"],
            "cash": account_overview["cash"],
            "holdings_value": ext["cto"] + ext["pea"] + ext["btc"],
            "invested": account_overview["total"],
            "pnl": 0.0,
            "pnl_pct": None,
            "periods": {},
            "risk": {},
            "buckets": bucket_summaries,
            "allocation": {
                "by_bucket": {
                    "CTO": ext["cto"], "PEA": ext["pea"], "BTC": ext["btc"],
                },
                "by_asset": by_asset,
                "by_symbol": (
                    [{"name": "Connected bank cash", "value": ext["cash"]}]
                    if abs(ext["cash"]) > 1e-9 else []
                ),
            },
            "holdings": [],
            "annual_returns": [],
            "october_returns": [],
            "income": {
                "dividends": 0.0, "interest": 0.0, "fees": 0.0, "taxes": 0.0,
                "deposits": 0.0, "withdrawals": 0.0, "realized": 0.0,
                "unrealized": 0.0, "income": 0.0,
            },
            "mode": "full",
            "inception": during_today,
            "end": during_today,
            "stats": stats,
            "settings": model["ctx"]["settings"],
            "warnings": [
                "No transactions are imported yet. Connected bank balances are shown; "
                "import transactions for performance analytics."
            ],
            "refreshing": market.get_refresh_status(),
            "accounts": account_overview,
        }
    ctx = model["ctx"]
    total = model["total"]
    end = model["end"]
    inception = model["inception"]
    risk_free = float(ctx["settings"].get("risk_free") or 0)
    holdings = holdings_table(model)
    total_value = total["value"][-1] if total["value"] else 0.0
    invested = total["invested"][-1] if total["invested"] else 0.0
    pnl = total_value - invested

    buckets = {
        "CTO": _bucket_summary(model["cto"], model["market_dates"], inception, end, risk_free),
        "PEA": _bucket_summary(model["pea"], model["market_dates"], inception, end, risk_free),
        "BTC": _bucket_summary(model["btc"], model["market_dates"], inception, end, risk_free),
    }
    txs = ctx["txs"]
    bucket_activity = {
        "CTO": any(
            (tx.get("account_type") or "") != "PEA"
            and (tx.get("symbol") or "").upper() != "BTC"
            and (tx.get("asset_class") or "") != "CRYPTO"
            for tx in txs
        ),
        "PEA": any((tx.get("account_type") or "") == "PEA" for tx in txs),
        "BTC": any(
            (tx.get("symbol") or "").upper() == "BTC"
            or (tx.get("asset_class") or "") == "CRYPTO"
            for tx in txs
        ),
    }
    for key, active in bucket_activity.items():
        buckets[key]["active"] = active

    dividends = sum(float(tx.get("cash_flow") or 0) for tx in ctx["txs"] if tx.get("type") == "DIVIDEND")
    for key, series in (("CTO", model["cto_sim"]), ("PEA", model["pea"]), ("BTC", model["btc"])):
        buckets[key]["realized"] = series["realized"]
        buckets[key]["unrealized"] = sum(row["pnl"] for row in holdings if row["bucket"] == key)
    interest = sum(float(tx.get("cash_flow") or 0) for tx in ctx["txs"] if tx.get("type") == "INTEREST_PAYMENT")
    fees = sum(float(tx.get("fee") or 0) for tx in ctx["txs"])
    taxes = sum(float(tx.get("tax") or 0) for tx in ctx["txs"])
    deposits = sum(
        float(tx.get("external_flow") or 0) for tx in ctx["txs"]
        if tx.get("type") in EXTERNAL_IN_TYPES | EXTERNAL_OUT_TYPES and float(tx.get("external_flow") or 0) > 0
    )
    withdrawals = sum(
        float(tx.get("external_flow") or 0) for tx in ctx["txs"]
        if tx.get("type") in EXTERNAL_OUT_TYPES and float(tx.get("external_flow") or 0) < 0
    )

    cash_value = total["cash"][-1] if total["cash"] else 0.0
    holdings_value = total["holdings"][-1] if total["holdings"] else 0.0
    allocation = _allocation(model, holdings)
    external = account_overview["external"]
    if model["mode"] == "full" and external["total"]:
        total_value += external["total"]
        cash_value += external["cash"]
        holdings_value += external["cto"] + external["pea"] + external["btc"]
        invested += external["total"]
        buckets["CTO"]["value"] += external["cto"]
        buckets["CTO"]["holdings"] += external["cto"]
        buckets["PEA"]["value"] += external["pea"]
        buckets["PEA"]["holdings"] += external["pea"]
        buckets["BTC"]["value"] += external["btc"]
        buckets["BTC"]["holdings"] += external["btc"]
        for key, ext_key in (("CTO", "cto"), ("PEA", "pea"), ("BTC", "btc")):
            if abs(external[ext_key]) > 1e-9:
                buckets[key]["active"] = True
                allocation["by_bucket"][key] = allocation["by_bucket"].get(key, 0.0) + external[ext_key]
        if abs(external["cash"]) > 1e-9:
            allocation["by_asset"]["CASH"] = allocation["by_asset"].get("CASH", 0.0) + external["cash"]
        connected_other = external["cto"] + external["pea"] + external["btc"]
        if abs(connected_other) > 1e-9:
            allocation["by_asset"]["CONNECTED_ACCOUNTS"] = connected_other

    return {
        "empty": False,
        "total_value": total_value,
        "cash": cash_value,
        "holdings_value": holdings_value,
        "invested": invested,
        "pnl": pnl,
        "pnl_pct": (pnl / invested) if invested > 0 else None,
        "periods": period_metrics(total, model["market_dates"], inception, end),
        "risk": risk_metrics(total, model["market_dates"], risk_free),
        "buckets": buckets,
        "allocation": allocation,
        "holdings": holdings[:100],
        "annual_returns": annual_returns(model),
        "october_returns": annual_returns(model, start_month=10),
        "income": {
            "dividends": dividends,
            "interest": interest,
            "fees": fees,
            "taxes": taxes,
            "deposits": deposits,
            "withdrawals": withdrawals,
            "realized": sum(bucket["realized"] for bucket in buckets.values()),
            "unrealized": sum(bucket["unrealized"] for bucket in buckets.values()),
            "income": dividends + interest,
        },
        "mode": model["mode"],
        "inception": inception.isoformat(),
        "end": end.isoformat(),
        "stats": stats,
        "settings": ctx["settings"],
        "warnings": _warnings(model, holdings),
        "refreshing": market.get_refresh_status(),
        "accounts": account_overview,
    }


# ---------------------------------------------------------------------------
# Performance series and annual returns
# ---------------------------------------------------------------------------


def performance(period: str = "ALL") -> dict:
    model = build_model()
    if model.get("empty"):
        return {"empty": True}
    total = model["total"]
    inception = model["inception"]
    end = model["end"]
    start = inception if period == "ALL" else max(period_start(period, end, inception), inception)
    partial = period != "ALL" and period_start(period, end, inception) < inception
    dates = total["dates"]
    # Base the series on the last observation at or before the window start.
    # This is the same base that ``period_metrics`` uses, so the chart's
    # final point matches the period return shown in the KPI cards.
    first = max(bisect.bisect_right(dates, start.isoformat()) - 1, 0)
    twr = total["twr"]
    base = twr[first] if first < len(twr) else 1.0
    subset_dates = dates[first:]
    portfolio = [100.0 * value / base for value in twr[first:]] if base else []
    return {
        "period": period,
        "start": subset_dates[0] if subset_dates else start.isoformat(),
        "end": end.isoformat(),
        "partial": partial,
        "series": _downsample(subset_dates, portfolio),
        "value_series": _downsample(subset_dates, total["value"][first:]),
    }


def annual_returns(model: dict, benchmark: dict | None = None, end: date | None = None,
                   start_month: int = 1, series: dict | None = None,
                   inception: date | None = None) -> list[dict]:
    if model.get("empty"):
        return []
    total = series or model["total"]
    inception = inception or model["inception"]
    end = end or model["end"]
    rows = []
    first_year = inception.year - (inception.month < start_month)
    for year in range(first_year, end.year + 1):
        window_start = date(year, start_month, 1)
        window_end = date(year + 1, start_month, 1) - timedelta(days=1)
        year_start = max(inception, window_start)
        year_end = min(end, window_end)
        if year_start > year_end:
            continue
        # Include the first day's return using the prior closing value.
        base = max(inception, year_start - timedelta(days=1))
        portfolio_return, _, _ = _return_between(total, base, year_end)
        row = {
            "year": year,
            "portfolio": portfolio_return,
            "start": year_start.isoformat(),
            "end": year_end.isoformat(),
            "partial": year_start != window_start or year_end != window_end,
            "benchmark": None,
        }
        if benchmark:
            bench_return = _benchmark_return(benchmark, base, year_end)
            row["benchmark"] = bench_return
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Benchmark comparison
# ---------------------------------------------------------------------------

_benchmark_cache: dict[tuple, dict] = {}


def _benchmark_return(bench: dict, start: date, end: date) -> float | None:
    dates = bench["dates"]
    values = bench["values"]
    if not dates:
        return None
    end_s = end.isoformat()
    start_s = max(start, _parse_iso(dates[0])).isoformat()
    end_index = bisect.bisect_right(dates, end_s) - 1
    start_index = bisect.bisect_right(dates, start_s) - 1
    if end_index < 0 or start_index < 0:
        return None
    if start_index == end_index:
        return 0.0
    if values[start_index] <= 0:
        return None
    return values[end_index] / values[start_index] - 1.0


def _benchmark_series(ticker: str, start: date, end: date) -> dict:
    from . import market

    version = db.get_data_version()
    key = (str(db.current_path()), ticker, start.isoformat(), end.isoformat(), version)
    if key in _benchmark_cache:
        return _benchmark_cache[key]
    resolved = market.resolve_ticker(ticker)
    if not resolved.get("symbol"):
        raise ValueError(f"Could not resolve ticker {ticker!r}")
    chart = market.fetch_chart(resolved["symbol"], start - timedelta(days=10), end)
    currency = (chart.get("currency") or "EUR").upper()
    ctx_fx = db.get_fx()
    fx_rows = ctx_fx.get(currency) or []
    if currency != "EUR" and not fx_rows:
        fx_rows = market.fetch_fx(start, end, {currency})
        if fx_rows:
            db.upsert_fx(fx_rows)
    fx = _Fx(fx_rows) if currency != "EUR" else None
    dates, values = [], []
    for point in chart["points"]:
        value = point.get("adj_close") or point.get("close")
        if value is None:
            continue
        factor = fx.at(point["date"]) if fx else 1.0
        dates.append(point["date"])
        values.append(float(value) * factor)
    result = {
        "symbol": resolved["symbol"],
        "requested": ticker,
        "name": chart.get("name") or resolved.get("name") or ticker,
        "currency": currency,
        "exchange": chart.get("exchange") or resolved.get("exchange"),
        "dates": dates,
        "values": values,
        "latest": values[-1] if values else None,
        "latest_date": dates[-1] if dates else None,
        "status": resolved.get("status"),
        "confidence": resolved.get("confidence"),
        "alternatives": resolved.get("alternatives") or [],
    }
    _benchmark_cache[key] = result
    return result


def _align_benchmark(bench: dict, portfolio_dates: list[str]) -> tuple[list[str], list[float]]:
    dates, values = [], []
    for day in portfolio_dates:
        if not bench["dates"] or day < bench["dates"][0] or day > bench["dates"][-1]:
            continue
        value = _at(bench["dates"], bench["values"], day)
        if value is not None:
            dates.append(day)
            values.append(value)
    return dates, values


def _window_risk(series: dict, market_dates: list[str], start: date, end: date, risk_free: float) -> dict:
    dates = series["dates"]
    twr = series["twr"]
    start_s = start.isoformat()
    end_s = end.isoformat()
    start_index = max(bisect.bisect_right(dates, start_s) - 1, 0)
    end_index = bisect.bisect_right(dates, end_s) - 1
    if end_index <= start_index:
        return {
            "total_return": None, "cagr": None, "volatility": None,
            "sharpe": None, "max_drawdown": None, "days": 0,
        }
    base = twr[start_index]
    total_return = (twr[end_index] / base - 1.0) if base else None
    days = max((_parse_iso(dates[end_index]) - _parse_iso(dates[start_index])).days, 1)
    cagr = None
    if total_return is not None and total_return > -1 and days >= 30:
        cagr = (1.0 + total_return) ** (365.0 / days) - 1.0
    window_dates = [d for d in market_dates if start_s <= d <= end_s]
    returns = _market_return_series(series, window_dates)
    volatility = statistics.stdev(returns) * math.sqrt(252) if len(returns) > 2 else None
    sharpe = (cagr - risk_free) / volatility if volatility and cagr is not None else None
    peak = -math.inf
    max_dd = 0.0
    for value in twr[start_index:end_index + 1]:
        peak = max(peak, value)
        if peak > 0:
            max_dd = min(max_dd, value / peak - 1.0)
    return {
        "total_return": total_return, "cagr": cagr, "volatility": volatility,
        "sharpe": sharpe, "max_drawdown": max_dd, "days": days,
    }


def _benchmark_window_risk(bench: dict, start: date, end: date, risk_free: float) -> dict:
    dates = bench["dates"]
    values = bench["values"]
    if not dates:
        return {
            "total_return": None, "cagr": None, "volatility": None,
            "sharpe": None, "max_drawdown": None, "days": 0,
        }
    start_s = max(start, _parse_iso(dates[0])).isoformat()
    end_s = min(end, _parse_iso(dates[-1])).isoformat()
    start_index = bisect.bisect_right(dates, start_s) - 1
    end_index = bisect.bisect_right(dates, end_s) - 1
    if start_index < 0 or end_index <= start_index:
        return {
            "total_return": None, "cagr": None, "volatility": None,
            "sharpe": None, "max_drawdown": None, "days": 0,
        }
    total_return = values[end_index] / values[start_index] - 1.0
    days = max((_parse_iso(dates[end_index]) - _parse_iso(dates[start_index])).days, 1)
    cagr = (1.0 + total_return) ** (365.0 / days) - 1.0 if days >= 30 and total_return > -1 else None
    returns = []
    for i in range(start_index + 1, end_index + 1):
        if values[i - 1]:
            returns.append(values[i] / values[i - 1] - 1.0)
    volatility = statistics.stdev(returns) * math.sqrt(252) if len(returns) > 2 else None
    sharpe = (cagr - risk_free) / volatility if volatility and cagr is not None else None
    peak = -math.inf
    max_dd = 0.0
    for value in values[start_index:end_index + 1]:
        peak = max(peak, value)
        if peak > 0:
            max_dd = min(max_dd, value / peak - 1.0)
    return {
        "total_return": total_return, "cagr": cagr, "volatility": volatility,
        "sharpe": sharpe, "max_drawdown": max_dd, "days": days,
    }


def _normalize_compare_scope(scope: str | None) -> list[str]:
    raw = str(scope or "all").strip().lower()
    if not raw or raw in {"all", "portfolio", "total"}:
        return list(COMPARE_BUCKETS)
    key = raw.replace(" ", "")
    legacy = {
        "cto_pea": ["cto", "pea"],
        "cto+pea": ["cto", "pea"],
        "cto-pea": ["cto", "pea"],
        "cto_btc": ["cto", "btc"],
        "cto+btc": ["cto", "btc"],
        "cto-btc": ["cto", "btc"],
        "pea_btc": ["pea", "btc"],
        "pea+btc": ["pea", "btc"],
        "pea-btc": ["pea", "btc"],
        "cto_pea_btc": ["cto", "pea", "btc"],
    }
    if key in legacy:
        return legacy[key]
    parts = [part for part in re.split(r"[,+_\-\s]+", raw) if part]
    if not parts or any(part not in COMPARE_BUCKETS for part in parts):
        raise ValueError(f"Unknown portfolio scope {scope!r}")
    return [bucket for bucket in COMPARE_BUCKETS if bucket in parts]


def _compare_scope_id(scopes: list[str]) -> str:
    if len(scopes) == len(COMPARE_BUCKETS):
        return "all"
    return ",".join(scopes)


def _compare_scope_label(scopes: list[str]) -> str:
    if len(scopes) == len(COMPARE_BUCKETS):
        return COMPARE_SCOPES["all"]
    return " + ".join(COMPARE_BUCKET_LABELS[bucket] for bucket in scopes)


def _series_inception(series: dict) -> date | None:
    for i, day in enumerate(series["dates"]):
        if any(abs(series[key][i]) > 1e-9 for key in ("cash", "holdings", "external")):
            return _parse_iso(day)
    return None


def _compare_series(model: dict, scopes: list[str]) -> dict:
    if len(scopes) == len(COMPARE_BUCKETS):
        return model["total"]
    if len(scopes) == 1:
        return model[scopes[0]]
    return _combine_series([model[bucket] for bucket in scopes])


def compare(ticker: str, period: str = "1Y", scope: str = "all") -> dict:
    scopes = _normalize_compare_scope(scope)
    scope_id = _compare_scope_id(scopes)
    scope_label = _compare_scope_label(scopes)
    model = build_model()
    if model.get("empty"):
        return {"empty": True, "error": "Import transactions first."}
    inception = model["inception"]
    end = model["end"]
    selected = _compare_series(model, scopes)
    starts = {key: _series_inception(model[key]) for key in scopes}
    active = [day for day in starts.values() if day is not None]
    if not active:
        return {"empty": True, "error": f"No {scope_label} history."}
    selected_inception = min(active)
    risk_free = float(model["ctx"]["settings"].get("risk_free") or 0)
    bench = _benchmark_series(ticker, inception, end)
    if not bench["dates"]:
        raise ValueError(f"No price history found for {ticker!r}")

    # Compare both series through the last date where the benchmark has data.
    # Otherwise a US-listed benchmark (closed on a European holiday, say) would
    # be compared over a different window than the portfolio.  Every period
    # (1D, 1W, 1M, ...) is anchored on this common end date.
    bench_first = _parse_iso(bench["dates"][0])
    bench_last = min(end, _parse_iso(bench["dates"][-1]))
    compare_end = min(end, bench_last)
    if compare_end < max(selected_inception, bench_first):
        raise ValueError("The benchmark has no overlapping history with the portfolio.")

    shared_start = max(selected_inception, bench_first)
    end_s = compare_end.isoformat()
    market_dates = [d for d in model["market_dates"] if shared_start.isoformat() <= d <= end_s]
    period_rows = {}
    for key in PERIODS:
        requested = period_start(key, compare_end, selected_inception)
        start = max(requested, shared_start)
        portfolio_return, _, _ = _return_between(selected, start, compare_end)
        benchmark_return = _benchmark_return(bench, start, compare_end)
        period_rows[key] = {
            "portfolio": portfolio_return,
            "benchmark": benchmark_return,
            "diff": portfolio_return - benchmark_return if None not in (portfolio_return, benchmark_return) else None,
            "partial": requested < shared_start,
            "start": start.isoformat(),
            "end": end_s,
        }

    start = _parse_iso(period_rows[period]["start"])
    partial = period_rows[period]["partial"]
    dates = selected["dates"]
    # Base both sides on the last observation at or before the window start.
    first = max(bisect.bisect_right(dates, start.isoformat()) - 1, 0)
    last = bisect.bisect_right(dates, end_s) - 1
    if last < first:
        raise ValueError("The benchmark has no overlapping history with the portfolio.")
    subset_dates = dates[first:last + 1]
    base = selected["twr"][first] if first < len(selected["twr"]) else 1.0
    portfolio_values = [100.0 * selected["twr"][i] / base for i in range(first, last + 1)] if base else []
    bench_dates, bench_values = _align_benchmark(bench, subset_dates)
    if not bench_dates:
        raise ValueError("The benchmark has no overlapping history with the portfolio.")
    bench_base = bench_values[0]
    bench_index = [100.0 * v / bench_base for v in bench_values] if bench_base else []
    # Align the portfolio to the benchmark's first common date.
    first_common = bench_dates[0]
    p_index = max(bisect.bisect_left(subset_dates, first_common), 0)
    common_dates = subset_dates[p_index:]
    common_portfolio = portfolio_values[p_index:] if p_index < len(portfolio_values) else []
    length = min(len(common_dates), len(common_portfolio), len(bench_index))
    common_dates = common_dates[:length]
    common_portfolio = common_portfolio[:length]
    bench_index = bench_index[:length]
    series = _downsample(common_dates, common_portfolio)
    bench_series = _downsample(common_dates, bench_index)

    components = []
    if len(scopes) > 1:
        for key in scopes:
            label = COMPARE_BUCKET_LABELS[key]
            component = model[key]
            component_values = [None] * length
            if starts[key] is not None:
                base_index = max(first, bisect.bisect_left(dates, starts[key].isoformat()))
                base = component["twr"][base_index]
                if base:
                    for i in range(base_index, first + length):
                        component_values[i - first] = 100.0 * component["twr"][i] / base
            component_series = _downsample(common_dates, component_values)
            components.append({
                "key": key,
                "label": label,
                "values": [point["value"] for point in component_series],
            })

    # Correlation / beta / tracking error on aligned market dates.
    common_start = _parse_iso(common_dates[0]) if common_dates else start
    window_market_dates = [d for d in market_dates if common_start.isoformat() <= d <= end_s]
    port_returns = []
    bench_returns = []
    for i in range(1, len(window_market_dates)):
        d0, d1 = window_market_dates[i - 1], window_market_dates[i]
        if d0 < bench["dates"][0] or d1 > bench["dates"][-1]:
            continue
        b0 = _at(bench["dates"], bench["values"], d0)
        b1 = _at(bench["dates"], bench["values"], d1)
        p0 = _at(selected["dates"], selected["twr"], d0)
        p1 = _at(selected["dates"], selected["twr"], d1)
        if b0 and b1 and p0 and p1:
            port_returns.append(p1 / p0 - 1.0)
            bench_returns.append(b1 / b0 - 1.0)

    correlation = None
    beta = None
    tracking_error = None
    information_ratio = None
    if len(port_returns) > 2 and len(bench_returns) == len(port_returns):
        try:
            variance = statistics.variance(bench_returns)
            port_variance = statistics.variance(port_returns)
            if variance > 0 and port_variance > 0:
                correlation = statistics.correlation(port_returns, bench_returns)
            if variance:
                mean_p = statistics.mean(port_returns)
                mean_b = statistics.mean(bench_returns)
                covariance = sum((p - mean_p) * (b - mean_b) for p, b in zip(port_returns, bench_returns)) / (len(port_returns) - 1)
                beta = covariance / variance
            diffs = [p - b for p, b in zip(port_returns, bench_returns)]
            tracking_error = statistics.stdev(diffs) * math.sqrt(252) if len(diffs) > 2 else None
        except statistics.StatisticsError:
            pass

    portfolio_window = _window_risk(selected, market_dates, common_start, compare_end, risk_free)
    benchmark_window = _benchmark_window_risk(bench, common_start, compare_end, risk_free)
    if tracking_error and portfolio_window.get("cagr") is not None and benchmark_window.get("cagr") is not None:
        information_ratio = (portfolio_window["cagr"] - benchmark_window["cagr"]) / tracking_error

    return {
        "empty": False,
        "period": period,
        "scope": scope_id,
        "scopes": scopes,
        "scope_label": scope_label,
        "start": common_dates[0] if common_dates else start.isoformat(),
        "end": end_s,
        "portfolio_end": end.isoformat(),
        "benchmark_end": bench["latest_date"],
        "partial": partial,
        "benchmark": {
            "symbol": bench["symbol"],
            "name": bench["name"],
            "currency": bench["currency"],
            "exchange": bench["exchange"],
            "latest": bench["latest"],
            "latest_date": bench["latest_date"],
            "status": bench["status"],
            "confidence": bench["confidence"],
        },
        "series": {
            "dates": [point["date"] for point in series],
            "portfolio": [point["value"] for point in series],
            "benchmark": [point["value"] for point in bench_series],
            "components": components,
        },
        "periods": period_rows,
        "stats": {
            "portfolio": portfolio_window,
            "benchmark": benchmark_window,
            "correlation": correlation,
            "beta": beta,
            "tracking_error": tracking_error,
            "information_ratio": information_ratio,
        },
        "annual_returns": annual_returns(
            model, bench, compare_end, series=selected, inception=shared_start
        ),
        "warnings": _warnings(model, holdings_table(model)),
    }


# ---------------------------------------------------------------------------
# Friend portfolio comparison
# ---------------------------------------------------------------------------


def _friend_selection(model: dict, scopes: list[str]) -> tuple[dict, date]:
    series = _compare_series(model, scopes)
    starts = {key: _series_inception(model[key]) for key in scopes}
    active = [day for day in starts.values() if day is not None]
    if not active:
        label = _compare_scope_label(scopes)
        raise ValueError(f"No {label} history.")
    return series, min(active)


def compare_friend_models(
    own_model: dict,
    friend_model: dict,
    period: str = "1Y",
    scope: str = "all",
    friend_scope: str | None = None,
) -> dict[str, Any]:
    """Compare two users' portfolios (or bucket combinations) by TWR.

    Both users are bound to their own portfolio models by the caller.  The
    comparison window starts at the latest inception of the two selections so
    neither side is given an artificial head start.
    """
    period = (period or "1Y").upper()
    if period not in PERIODS:
        raise ValueError(f"Unknown period {period!r}")
    own_scopes = _normalize_compare_scope(scope)
    friend_scopes = _normalize_compare_scope(
        friend_scope if friend_scope not in (None, "") else scope
    )
    if own_model.get("empty"):
        return {"empty": True, "error": "Your portfolio has no transactions yet."}
    if friend_model.get("empty"):
        return {"empty": True, "error": "This friend has no transactions yet."}
    try:
        own_series, own_start = _friend_selection(own_model, own_scopes)
        friend_series, friend_start = _friend_selection(friend_model, friend_scopes)
    except ValueError as exc:
        return {"empty": True, "error": str(exc)}

    shared_start = max(own_start, friend_start)
    end = min(own_model["end"], friend_model["end"])
    end_s = end.isoformat()
    if shared_start > end:
        raise ValueError("The selected portfolios have no overlapping history.")

    own_label = _compare_scope_label(own_scopes)
    friend_label = _compare_scope_label(friend_scopes)
    own_rf = float(own_model["ctx"]["settings"].get("risk_free") or 0)
    friend_rf = float(friend_model["ctx"]["settings"].get("risk_free") or 0)

    period_rows: dict[str, dict[str, Any]] = {}
    for key in PERIODS:
        requested = period_start(key, end, shared_start)
        start = max(requested, shared_start)
        own_return, _, _ = _return_between(own_series, start, end)
        friend_return, _, _ = _return_between(friend_series, start, end)
        period_rows[key] = {
            "own": own_return,
            "friend": friend_return,
            "diff": own_return - friend_return if None not in (own_return, friend_return) else None,
            "partial": requested < shared_start,
            "start": start.isoformat(),
            "end": end_s,
        }

    selected_start = _parse_iso(period_rows[period]["start"])
    partial = period_rows[period]["partial"]

    # Build indexed series over the selected window, aligned on the first
    # user's daily dates.  The second series is sampled at the closest
    # observation on or before each date.
    dates = own_series["dates"]
    first = max(bisect.bisect_right(dates, selected_start.isoformat()) - 1, 0)
    last = bisect.bisect_right(dates, end_s) - 1
    if last < first:
        raise ValueError("The selected portfolios have no overlapping history.")
    subset_dates = dates[first:last + 1]
    own_base = own_series["twr"][first]
    friend_base = _at(friend_series["dates"], friend_series["twr"], subset_dates[0])
    if not own_base or not friend_base:
        raise ValueError("Not enough history to compare portfolios.")
    own_values = [100.0 * own_series["twr"][i] / own_base for i in range(first, last + 1)]
    friend_values = []
    for day in subset_dates:
        value = _at(friend_series["dates"], friend_series["twr"], day)
        friend_values.append(100.0 * value / friend_base if value else None)
    series_own = _downsample(subset_dates, own_values)
    series_friend = _downsample(subset_dates, friend_values)

    # Daily return correlation / beta / tracking error.
    own_returns: list[float] = []
    friend_returns: list[float] = []
    for i in range(1, len(subset_dates)):
        d0, d1 = subset_dates[i - 1], subset_dates[i]
        o0 = _at(own_series["dates"], own_series["twr"], d0)
        o1 = _at(own_series["dates"], own_series["twr"], d1)
        f0 = _at(friend_series["dates"], friend_series["twr"], d0)
        f1 = _at(friend_series["dates"], friend_series["twr"], d1)
        if o0 and o1 and f0 and f1:
            own_returns.append(o1 / o0 - 1.0)
            friend_returns.append(f1 / f0 - 1.0)

    correlation = None
    beta = None
    tracking_error = None
    information_ratio = None
    if len(own_returns) > 2 and len(friend_returns) == len(own_returns):
        try:
            friend_variance = statistics.variance(friend_returns)
            own_variance = statistics.variance(own_returns)
            if friend_variance > 0 and own_variance > 0:
                correlation = statistics.correlation(own_returns, friend_returns)
            if friend_variance:
                mean_o = statistics.mean(own_returns)
                mean_f = statistics.mean(friend_returns)
                covariance = sum(
                    (o - mean_o) * (f - mean_f)
                    for o, f in zip(own_returns, friend_returns)
                ) / (len(own_returns) - 1)
                beta = covariance / friend_variance
            diffs = [o - f for o, f in zip(own_returns, friend_returns)]
            tracking_error = statistics.stdev(diffs) * math.sqrt(252) if len(diffs) > 2 else None
        except statistics.StatisticsError:
            pass

    own_window_dates = [d for d in own_model["market_dates"]
                        if selected_start.isoformat() <= d <= end_s]
    friend_window_dates = [d for d in friend_model["market_dates"]
                           if selected_start.isoformat() <= d <= end_s]
    own_window = _window_risk(own_series, own_window_dates, selected_start, end, own_rf)
    friend_window = _window_risk(friend_series, friend_window_dates, selected_start, end, friend_rf)
    if tracking_error and own_window.get("cagr") is not None and friend_window.get("cagr") is not None:
        information_ratio = (own_window["cagr"] - friend_window["cagr"]) / tracking_error

    annual: list[dict[str, Any]] = []
    for year in range(shared_start.year, end.year + 1):
        year_start = date(year, 1, 1)
        year_end = min(date(year, 12, 31), end)
        effective_start = max(shared_start, year_start)
        if effective_start > year_end:
            continue
        base = max(shared_start, year_start - timedelta(days=1))
        own_return, _, _ = _return_between(own_series, base, year_end)
        friend_return, _, _ = _return_between(friend_series, base, year_end)
        annual.append({
            "year": year,
            "own": own_return,
            "friend": friend_return,
            "start": effective_start.isoformat(),
            "end": year_end.isoformat(),
            "partial": effective_start != year_start or year_end != date(year, 12, 31),
        })

    return {
        "empty": False,
        "period": period,
        "scope": _compare_scope_id(own_scopes),
        "scopes": own_scopes,
        "scope_label": own_label,
        "friend_scope": _compare_scope_id(friend_scopes),
        "friend_scopes": friend_scopes,
        "friend_scope_label": friend_label,
        "start": subset_dates[0],
        "end": end_s,
        "partial": partial,
        "series": {
            "dates": [point["date"] for point in series_own],
            "own": [point["value"] for point in series_own],
            "friend": [point["value"] for point in series_friend],
        },
        "periods": period_rows,
        "stats": {
            "own": own_window,
            "friend": friend_window,
            "correlation": correlation,
            "beta": beta,
            "tracking_error": tracking_error,
            "information_ratio": information_ratio,
        },
        "annual_returns": annual,
        "warnings": _warnings(own_model, holdings_table(own_model)),
    }
