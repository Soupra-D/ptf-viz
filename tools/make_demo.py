#!/usr/bin/env python3
"""Regenerate ``demo/sample_transactions.csv`` from real market history.

The demo file is committed, so this script only needs to be run when you want
to refresh it against current Yahoo Finance prices and ECB FX rates.

It builds a plausible Trade Republic-style history for three sub-portfolios:

* CTO  – Apple, Microsoft, NVIDIA, LVMH and an equal-weight S&P 500 ETF
* PEA  – iShares Core S&P 500 and TotalEnergies (EUR)
* BTC  – Bitcoin bought with cash deposited on the DEFAULT account

Usage::

    python3 tools/make_demo.py
"""

from __future__ import annotations

import bisect
import csv
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from portfolio import market  # noqa: E402

OUTPUT = BASE_DIR / "demo" / "sample_transactions.csv"
TODAY = date.today()
HISTORY_START = date(2022, 12, 1)

COLUMNS = [
    "datetime", "date", "account_type", "category", "type", "asset_class",
    "name", "symbol", "shares", "price", "amount", "fee", "tax", "currency",
    "original_amount", "original_currency", "fx_rate", "description",
    "transaction_id", "counterparty_name", "counterparty_iban",
    "payment_reference", "mcc_code",
]

INSTRUMENTS = {
    "US0378331005": {"yahoo": "AAPL", "name": "Apple Inc.", "asset_class": "STOCK"},
    "US5949181045": {"yahoo": "MSFT", "name": "Microsoft Corporation", "asset_class": "STOCK"},
    "US67066G1040": {"yahoo": "NVDA", "name": "NVIDIA Corporation", "asset_class": "STOCK"},
    "FR0000121014": {"yahoo": "MC.PA", "name": "LVMH Moët Hennessy Louis Vuitton SE", "asset_class": "STOCK"},
    "IE00BLNMYC90": {"yahoo": "XDEW.L", "name": "Xtrackers S&P 500 Equal Weight UCITS ETF 1C", "asset_class": "FUND"},
    "IE00B5BMR087": {"yahoo": "CSSPX.MI", "name": "iShares Core S&P 500 UCITS ETF USD (Acc)", "asset_class": "FUND"},
    "FR0000120271": {"yahoo": "TTE.PA", "name": "TotalEnergies SE", "asset_class": "STOCK"},
    "BTC": {"yahoo": "BTC-EUR", "name": "Bitcoin", "asset_class": "CRYPTO"},
}

# Cash deposits: (date, account, amount in EUR)
DEPOSITS = [
    (date(2023, 1, 6), "PEA", 9000.00, "Initial PEA deposit"),
    (date(2023, 1, 10), "DEFAULT", 15000.00, "Initial deposit"),
    (date(2023, 1, 20), "DEFAULT", 4000.00, "Deposit for crypto allocation"),
    (date(2024, 2, 5), "PEA", 2000.00, "PEA top-up"),
    (date(2024, 10, 1), "DEFAULT", 3000.00, "Monthly savings deposit"),
    (date(2025, 2, 10), "PEA", 1500.00, "PEA top-up"),
    (date(2025, 3, 12), "DEFAULT", 1500.00, "Crypto top-up"),
    (date(2025, 9, 15), "DEFAULT", 2500.00, "Savings deposit"),
]

# Trades: (date, account, side, ISIN, shares, fee in EUR)
TRADES = [
    (date(2023, 1, 12), "DEFAULT", "BUY", "US0378331005", 30, 1.00),
    (date(2023, 1, 17), "PEA", "BUY", "IE00B5BMR087", 14, 1.00),
    (date(2023, 1, 24), "DEFAULT", "BUY", "BTC", 0.09, 1.00),
    (date(2023, 2, 9), "DEFAULT", "BUY", "US5949181045", 12, 1.00),
    (date(2023, 3, 9), "PEA", "BUY", "FR0000120271", 40, 1.00),
    (date(2023, 5, 11), "DEFAULT", "BUY", "FR0000121014", 4, 1.00),
    (date(2023, 9, 14), "DEFAULT", "BUY", "IE00BLNMYC90", 35, 1.00),
    (date(2024, 2, 15), "DEFAULT", "BUY", "BTC", 0.02, 1.00),
    (date(2024, 3, 7), "DEFAULT", "BUY", "US67066G1040", 1, 1.00),
    (date(2024, 5, 16), "DEFAULT", "SELL", "US0378331005", 10, 1.00),
    (date(2024, 8, 13), "PEA", "BUY", "FR0000120271", 15, 1.00),
    (date(2024, 11, 7), "DEFAULT", "BUY", "US0378331005", 12, 1.00),
    (date(2025, 2, 13), "DEFAULT", "BUY", "US5949181045", 6, 1.00),
    (date(2025, 3, 13), "DEFAULT", "BUY", "BTC", 0.012, 1.00),
    (date(2025, 4, 15), "PEA", "BUY", "IE00B5BMR087", 4, 1.00),
    (date(2025, 6, 12), "DEFAULT", "BUY", "IE00BLNMYC90", 20, 1.00),
    (date(2025, 11, 6), "DEFAULT", "BUY", "US0378331005", 9, 1.00),
    (date(2026, 3, 5), "DEFAULT", "SELL", "IE00BLNMYC90", 15, 1.00),
    (date(2026, 6, 11), "PEA", "BUY", "FR0000120271", 10, 1.00),
    (date(2026, 9, 17), "DEFAULT", "BUY", "FR0000121014", 4, 1.00),
    (date(2026, 10, 8), "PEA", "BUY", "IE00B5BMR087", 2, 1.00),
]

# Account that receives each instrument's dividends, and the withholding rate.
DIVIDEND_ACCOUNT = {
    "US0378331005": ("DEFAULT", 0.15),
    "US5949181045": ("DEFAULT", 0.15),
    "US67066G1040": ("DEFAULT", 0.15),
    "FR0000121014": ("DEFAULT", 0.30),
    "FR0000120271": ("PEA", 0.00),
    "IE00BLNMYC90": ("DEFAULT", 0.15),
    "IE00B5BMR087": ("PEA", 0.00),
}

# Stock splits that should be recorded as corporate-action rows.
SPLITS = [
    (date(2024, 6, 10), "DEFAULT", "US67066G1040", 10.0),
]


def r2(value: float) -> float:
    return round(value + 0.0, 2)


def r4(value: float) -> float:
    return round(value + 0.0, 4)


def r6(value: float) -> float:
    return round(value + 0.0, 6)


def build() -> list[dict]:
    print("Fetching Yahoo Finance history…")
    charts: dict[str, dict] = {}
    for isin, meta in INSTRUMENTS.items():
        chart = market.fetch_chart(meta["yahoo"], HISTORY_START, TODAY)
        charts[isin] = chart
        print(f"  {meta['yahoo']:<9} {len(chart['points'])} prices · {chart['currency']} · {len(chart['dividends'])} dividends")
        meta["currency"] = chart["currency"]
        meta["dates"] = [p["date"] for p in chart["points"]]
        meta["raw"] = [p["raw_close"] for p in chart["points"]]

    print("Fetching ECB FX rates…")
    fx_rows = market.fetch_fx(date(2023, 1, 1), TODAY, {"USD", "JPY", "HKD", "CHF", "DKK"})
    fx_by_ccy: dict[str, tuple[list[str], list[float]]] = {}
    for row in fx_rows:
        dates, rates = fx_by_ccy.setdefault(row["currency"], ([], []))
        dates.append(row["date"])
        rates.append(float(row["rate"]))
    for dates, rates in fx_by_ccy.values():
        order = sorted(range(len(dates)), key=lambda i: dates[i])
        dates[:] = [dates[i] for i in order]
        rates[:] = [rates[i] for i in order]

    def fx_rate(currency: str, day: date) -> float:
        if currency == "EUR":
            return 1.0
        dates, rates = fx_by_ccy.get(currency, ([], []))
        if not dates:
            raise RuntimeError(f"No FX rates available for {currency}")
        index = bisect.bisect_right(dates, day.isoformat()) - 1
        return rates[max(index, 0)]

    def price_on(isin: str, day: date) -> float:
        meta = INSTRUMENTS[isin]
        index = bisect.bisect_right(meta["dates"], day.isoformat()) - 1
        if index < 0:
            raise RuntimeError(f"No price for {isin} on {day}")
        return float(meta["raw"][index])

    # Collect dividend events from Yahoo, using positions tracked below.
    events: list[tuple[date, int, dict]] = []

    def add_event(day: date, priority: int, payload: dict) -> None:
        events.append((day, priority, payload))

    for day, account, amount, label in DEPOSITS:
        add_event(day, 0, {"kind": "deposit", "account": account, "amount": amount, "label": label})

    for day, account, side, isin, shares, fee in TRADES:
        add_event(day, 1, {
            "kind": "trade", "account": account, "side": side,
            "isin": isin, "shares": shares, "fee": fee,
        })

    for day, account, isin, ratio in SPLITS:
        add_event(day, 3, {"kind": "split", "account": account, "isin": isin, "ratio": ratio})

    # Dividend events: only after the instrument's first purchase and while
    # the portfolio still holds it.  Entitlement is checked when processing.
    first_buy: dict[str, date] = {}
    for day, account, side, isin, shares, fee in TRADES:
        if side == "BUY":
            first_buy[isin] = min(first_buy.get(isin, day), day)
    for isin, meta in INSTRUMENTS.items():
        if isin not in DIVIDEND_ACCOUNT or isin not in first_buy:
            continue
        for item in charts[isin]["dividends"]:
            day = date.fromisoformat(item["date"])
            if day < first_buy[isin] or day > TODAY:
                continue
            add_event(day, 0, {
                "kind": "dividend", "isin": isin, "gross_ps": float(item["amount"]),
                "ex_date": day,
            })

    events.sort(key=lambda item: (item[0], item[1]))

    positions: dict[str, float] = {}
    cash = {"DEFAULT": 0.0, "PEA": 0.0}
    rows: list[dict] = []
    counter = 0
    warnings: list[str] = []

    def base_row(day: date, account: str, category: str, tx_type: str) -> dict:
        nonlocal counter
        counter += 1
        row = {column: "" for column in COLUMNS}
        row.update({
            "datetime": f"{day.isoformat()}T10:00:00.000Z",
            "date": day.isoformat(),
            "account_type": account,
            "category": category,
            "type": tx_type,
            "currency": "EUR",
            "transaction_id": f"DEMO-{counter:04d}",
        })
        return row

    for day, _priority, event in events:
        kind = event["kind"]
        if kind == "deposit":
            account = event["account"]
            amount = r2(event["amount"])
            cash[account] += amount
            row = base_row(day, account, "CASH", "CUSTOMER_INPAYMENT")
            row.update({
                "name": "Deposit", "shares": 0, "price": 0,
                "amount": f"{amount:.2f}", "fee": "0.00", "tax": "0.00",
                "description": event["label"], "counterparty_name": "SOUPRAYENMESTRY",
            })
            rows.append(row)

        elif kind == "trade":
            isin = event["isin"]
            meta = INSTRUMENTS[isin]
            account = event["account"]
            shares = float(event["shares"])
            currency = meta["currency"]
            native_price = price_on(isin, day)
            original_amount = shares * native_price
            rate = fx_rate(currency, day) if currency != "EUR" else None
            eur_amount = original_amount / rate if rate else original_amount
            eur_amount = r2(eur_amount)
            side = event["side"]
            signed_eur = eur_amount if side == "SELL" else -eur_amount
            signed_original = original_amount if side == "SELL" else -original_amount
            fee = r2(event["fee"])
            cash[account] += signed_eur - fee
            if side == "BUY":
                positions[isin] = positions.get(isin, 0.0) + shares
            else:
                positions[isin] = positions.get(isin, 0.0) - shares
            if cash[account] < -0.01:
                warnings.append(f"Negative cash on {day} {side} {isin}: {cash[account]:.2f} EUR")
            row = base_row(day, account, "TRADING", side)
            row.update({
                "type": side,
                "asset_class": meta["asset_class"],
                "name": meta["name"],
                "symbol": isin,
                "shares": f"{shares:.6f}".rstrip("0").rstrip("."),
                "price": f"{r4(native_price):.4f}",
                "amount": f"{signed_eur:.2f}",
                "fee": f"{fee:.2f}",
                "tax": "0.00",
                "original_amount": f"{r2(signed_original):.2f}" if currency != "EUR" else "",
                "original_currency": currency if currency != "EUR" else "",
                "fx_rate": f"{rate:.6f}" if rate else "",
                "description": f"{'Bought' if side == 'BUY' else 'Sold'} {shares:g} × {meta['name']}",
            })
            rows.append(row)

        elif kind == "dividend":
            isin = event["isin"]
            if isin not in DIVIDEND_ACCOUNT:
                continue
            held = positions.get(isin, 0.0)
            if held <= 1e-9:
                continue
            meta = INSTRUMENTS[isin]
            account, tax_rate = DIVIDEND_ACCOUNT[isin]
            currency = meta["currency"]
            gross_native = r2(held * event["gross_ps"])
            if gross_native <= 0:
                continue
            rate = fx_rate(currency, day) if currency != "EUR" else None
            gross_eur = r2(gross_native / rate if rate else gross_native)
            tax = -r2(gross_eur * tax_rate) if tax_rate else 0.0
            cash[account] += gross_eur + tax
            shares_text = f"{held:.6f}".rstrip("0").rstrip(".")
            row = base_row(day, account, "CASH", "DIVIDEND")
            row.update({
                "asset_class": meta["asset_class"],
                "name": meta["name"],
                "symbol": isin,
                "shares": shares_text,
                "price": f"{event['gross_ps']:.4f}",
                "amount": f"{gross_eur:.2f}",
                "fee": "0.00",
                "tax": f"{tax:.2f}" if tax else "0.00",
                "original_amount": f"{gross_native:.2f}" if currency != "EUR" else "",
                "original_currency": currency if currency != "EUR" else "",
                "fx_rate": f"{rate:.6f}" if rate else "",
                "description": f"Dividend {meta['name']}",
            })
            rows.append(row)

        elif kind == "split":
            isin = event["isin"]
            meta = INSTRUMENTS[isin]
            ratio = float(event["ratio"])
            positions[isin] = positions.get(isin, 0.0) * ratio
            shares_text = f"{positions[isin]:.6f}".rstrip("0").rstrip(".")
            row = base_row(day, event["account"], "CORPORATE_ACTION", "SPLIT")
            row.update({
                "asset_class": meta["asset_class"],
                "name": meta["name"],
                "symbol": isin,
                "shares": shares_text,
                "price": "0.0000",
                "amount": "0.00", "fee": "0.00", "tax": "0.00",
                "description": f"Stock split {ratio:g}:1 — {meta['name']} (new share count {shares_text})",
            })
            rows.append(row)

    for warning in warnings:
        print("WARNING:", warning)
    print("\nEnd positions:")
    for isin, shares in sorted(positions.items()):
        if shares > 1e-9:
            print(f"  {INSTRUMENTS[isin]['yahoo']:<9} {shares:g}")
    print("Remaining cash:", {k: round(v, 2) for k, v in cash.items()})
    print(f"Rows: {len(rows)}")
    return rows


def transfer_receipts() -> list[dict]:
    """Broker-style PEA receipts with no price and delayed booking timestamps."""
    receipts = [
        ("2026-05-27T00:53:23.385Z", "STOCK", "LVMH Moët Hennessy", "FR0000121014", "6.0000000000"),
        ("2026-05-27T00:53:23.408Z", "STOCK", "AXA", "FR0000120628", "64.0000000000"),
        ("2026-05-27T00:58:17.700Z", "STOCK", "Alstom", "FR0010220475", "55.0000000000"),
        ("2026-06-18T20:46:25.333Z", "MUTUAL_FUND", "Amundi Asset Management - Pea Profile Dynamique C", "FR001400AEJ2", "123.3246200000"),
    ]
    return [
        {"datetime": stamp, "date": "2026-05-26", "account_type": "PEA", "category": "DELIVERY",
         "type": "FREE_RECEIPT", "asset_class": asset, "name": name, "symbol": symbol,
         "shares": shares, "description": f"FREE_RECEIPT {symbol}", "transaction_id": f"DEMO-RECEIPT-{symbol}"}
        for stamp, asset, name, symbol, shares in receipts
    ]


def main() -> None:
    rows = build()
    rows.extend(transfer_receipts())
    rows.sort(key=lambda row: row['date'])
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    print(f"Wrote {OUTPUT} ({OUTPUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
