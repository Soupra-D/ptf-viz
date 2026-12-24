"""CSV import, validation and duplicate detection.

The input is the Trade Republic transaction-history export described by
``schema.txt``.  The parser is deliberately tolerant: it detects the delimiter,
skips optional preamble lines, accepts several date/number formats and keeps
unknown columns out of the way.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import uuid
from datetime import date, datetime, timezone
from typing import Any

from . import db


# Types whose amount is always a cash outflow / inflow.  The CSV normally
# carries a sign, but some exporters are inconsistent, so we normalise the
# direction for these.  ``IPO_SUBSCRIPTION`` deliberately keeps the CSV sign:
# Trade Republic writes the initial prepayment as a negative amount and a
# partial reimbursement as a positive amount.
OUTFLOW_TYPES = {
    "BUY",
    "CARD_ORDERING_FEE", "TRANSFER_OUT", "TRANSFER_INSTANT_OUTBOUND",
    # Despite the name, these are Sepa direct debits paid out of the cash
    # account (e.g. taxes and insurance) and are negative in the export.
    "TRANSFER_DIRECT_DEBIT_INBOUND",
}
INFLOW_TYPES = {
    "SELL", "INTEREST_PAYMENT", "CUSTOMER_INPAYMENT",
    "CUSTOMER_INBOUND", "REFERRAL", "BENEFITS_SAVEBACK",
    "TRANSFER_IN", "TRANSFER_INSTANT_INBOUND", "TRANSFER_INBOUND",
    "TAX_OPTIMIZATION",
}
# External money entering/leaving the portfolio (as opposed to trades).
EXTERNAL_IN_TYPES = {
    "CUSTOMER_INPAYMENT", "CUSTOMER_INBOUND", "TRANSFER_IN",
    "TRANSFER_INSTANT_INBOUND", "TRANSFER_INBOUND",
    "REFERRAL", "BENEFITS_SAVEBACK",
}
EXTERNAL_OUT_TYPES = {
    "TRANSFER_OUT", "TRANSFER_INSTANT_OUTBOUND",
    "TRANSFER_DIRECT_DEBIT_INBOUND",
    "CARD_TRANSACTION", "CARD_TRANSACTION_INTERNATIONAL",
}
IN_KIND_TYPES = {"STOCKPERK", "FREE_RECEIPT", "FREE_DELIVERY"}
TRADE_TYPES = {"BUY", "SELL", "IPO_SUBSCRIPTION"}
HOLDING_HISTORY_TYPES = TRADE_TYPES | {"FREE_RECEIPT"}
CORPORATE_TYPES = {"SPLIT", "MERGER"}

# Row types that contribute to investment performance and cash funding.
# Card spending and bank direct debits are account activity, not portfolio
# events, so the optional essentials-only import drops them.
ESSENTIAL_TYPES = {
    "BUY", "SELL", "DIVIDEND", "INTEREST_PAYMENT", "IPO_SUBSCRIPTION",
    "CUSTOMER_INPAYMENT", "CUSTOMER_INBOUND", "TRANSFER_IN",
    "TRANSFER_INSTANT_INBOUND", "TRANSFER_INBOUND", "TRANSFER_OUT",
    "TRANSFER_INSTANT_OUTBOUND", "REFERRAL", "BENEFITS_SAVEBACK",
    "STOCKPERK", "FREE_RECEIPT", "FREE_DELIVERY", "SPLIT", "MERGER",
    "GIFT", "TAX_OPTIMIZATION",
}
ESSENTIAL_STRIP_FIELDS = (
    "category", "original_amount", "counterparty_name", "counterparty_iban",
    "payment_reference", "mcc_code",
)

MANUAL_TYPE_ALIASES = {
    "BUY": "BUY",
    "SELL": "SELL",
    "DIVIDEND": "DIVIDEND",
    "INTEREST": "INTEREST_PAYMENT",
    "INTEREST_PAYMENT": "INTEREST_PAYMENT",
    "DEPOSIT": "CUSTOMER_INPAYMENT",
    "INPAYMENT": "CUSTOMER_INPAYMENT",
    "CUSTOMER_INPAYMENT": "CUSTOMER_INPAYMENT",
    "WITHDRAWAL": "TRANSFER_OUT",
    "WITHDRAW": "TRANSFER_OUT",
    "TRANSFER_OUT": "TRANSFER_OUT",
}
MANUAL_ACCOUNT_ALIASES = {
    "CTO": "DEFAULT",
    "DEFAULT": "DEFAULT",
    "PEA": "PEA",
}
MANUAL_ASSET_ALIASES = {
    "STOCK": "STOCK",
    "EQUITY": "STOCK",
    "SHARE": "STOCK",
    "SHARES": "STOCK",
    "FUND": "FUND",
    "ETF": "FUND",
    "CRYPTO": "CRYPTO",
    "CRYPTOCURRENCY": "CRYPTO",
}
OVERRIDE_BUCKET_ALIASES = {
    "CTO": "CTO",
    "DEFAULT": "CTO",
    "PEA": "PEA",
    "BTC": "BTC",
}
OVERRIDE_CURRENCY_ALIASES = {
    "EUR": "EUR",
    "EURO": "EUR",
    "EUROS": "EUR",
    "€": "EUR",
    "USD": "USD",
    "US$": "USD",
    "$": "USD",
    "JPY": "JPY",
    "YEN": "JPY",
    "¥": "JPY",
}

HEADER_ALIASES = {
    "transaction_type": "type",
    "fees": "fee",
    "taxes": "tax",
    "isin": "symbol",
    "ticker": "symbol",
    "security": "name",
    "account": "account_type",
    "value": "amount",
    "net_amount": "amount",
    "gross_amount": "amount",
    "trade_date": "date",
    "timestamp": "datetime",
    "time": "datetime",
}


def norm_header(value: str) -> str:
    value = (value or "").strip().lower().lstrip("\ufeff")
    value = re.sub(r"[^a-z0-9]+", "_", value).strip("_")
    return HEADER_ALIASES.get(value, value)


def parse_number(value: Any) -> float | None:
    """Parse a number written as ``1,234.56``, ``1.234,56``, ``(12.5)``..."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s or s.lower() in {"nan", "none", "null", "-", "--"}:
        return None
    negative = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    s = re.sub(r"[^\d,.\-+]", "", s)
    if s in {"", "-", "+"}:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3:
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    try:
        number = float(s)
    except ValueError:
        return None
    return -number if negative else number


def parse_date_value(date_value: Any, datetime_value: Any = None) -> tuple[str, str]:
    candidates = []
    if datetime_value:
        candidates.append(str(datetime_value).strip())
    if date_value:
        candidates.append(str(date_value).strip())
    dt: datetime | None = None
    for raw in candidates:
        if not raw:
            continue
        iso = raw.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(iso)
            break
        except ValueError:
            pass
        for fmt in (
            "%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d",
            "%d-%m-%Y", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S",
            "%d.%m.%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S",
        ):
            try:
                dt = datetime.strptime(raw[:19], fmt)
                break
            except ValueError:
                continue
        if dt:
            break
    if dt is None:
        raise ValueError(f"unrecognised date: {date_value!r} / {datetime_value!r}")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.date().isoformat(), dt.replace(tzinfo=None).isoformat(sep=" ")


def _upper(value: Any) -> str:
    return str(value or "").strip().upper().replace(" ", "_").replace("-", "_")


def _price_eur(price: float, original_currency: str, fx_rate: float | None, currency: str) -> float:
    if original_currency and original_currency != "EUR" and fx_rate:
        return price / fx_rate
    if currency and currency != "EUR" and fx_rate:
        return price / fx_rate
    return price


def _canonical_row(row: dict) -> str:
    keys = [
        "datetime", "date", "account_type", "category", "type", "asset_class",
        "name", "symbol", "shares", "price", "amount", "fee", "tax", "currency",
        "original_amount", "original_currency", "fx_rate", "description",
        "transaction_id", "counterparty_name", "counterparty_iban",
        "payment_reference", "mcc_code",
    ]
    payload = {k: row.get(k) for k in keys}
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)


def _find_header(text: str) -> tuple[int, str]:
    lines = text.splitlines()
    for index, line in enumerate(lines[:60]):
        low = line.lower()
        if ("date" in low or "datetime" in low) and ("type" in low or "amount" in low):
            counts = {d: line.count(d) for d in (",", ";", "\t", "|")}
            delimiter = max(counts, key=counts.get)
            if counts[delimiter] > 0:
                return index, delimiter
    raise ValueError(
        "Could not find the CSV header. Expected columns such as date, type, "
        "symbol, shares, amount."
    )


def parse_csv(text: str, essentials_only: bool = False) -> tuple[list[dict], list[dict], dict]:
    """Parse a CSV export into normalised transaction rows.

    Returns ``(rows, errors, meta)``.  Errors are per-line and do not stop the
    import; valid rows are still usable.  With ``essentials_only`` only
    portfolio-relevant row types are kept and private metadata is stripped.
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    header_index, delimiter = _find_header(text)
    lines = text.splitlines()[header_index:]
    reader = csv.reader(lines, delimiter=delimiter)
    try:
        raw_header = next(reader)
    except StopIteration as exc:  # pragma: no cover - guarded by _find_header
        raise ValueError("Empty CSV") from exc
    headers = [norm_header(h) for h in raw_header]

    rows: list[dict] = []
    errors: list[dict] = []
    filtered_rows = 0
    for line_no, values in enumerate(reader, start=header_index + 2):
        if not values or not any(str(v).strip() for v in values):
            continue
        raw = {headers[i]: values[i] for i in range(min(len(headers), len(values))) if headers[i]}
        if essentials_only and _upper(raw.get("type")) not in ESSENTIAL_TYPES:
            filtered_rows += 1
            continue
        try:
            row = normalise_row(raw)
        except Exception as exc:  # noqa: BLE001 - report per-row errors
            errors.append({"row": line_no, "error": str(exc), "raw": raw})
            continue
        if essentials_only:
            row = _essentialize_row(row)
        rows.append(row)

    meta = {
        "delimiter": delimiter,
        "header_row": header_index + 1,
        "headers": headers,
        "essentials_only": essentials_only,
        "filtered_rows": filtered_rows,
    }
    return rows, errors, meta


def normalise_row(raw: dict) -> dict:
    tx_type = _upper(raw.get("type"))
    if not tx_type:
        raise ValueError("missing type")
    account_type = _upper(raw.get("account_type")) or "DEFAULT"
    category = _upper(raw.get("category"))
    asset_class = _upper(raw.get("asset_class"))
    name = str(raw.get("name") or "").strip()
    symbol = str(raw.get("symbol") or "").strip().upper()
    currency = _upper(raw.get("currency")) or "EUR"
    original_currency = _upper(raw.get("original_currency"))
    description = str(raw.get("description") or "").strip()
    transaction_id = str(raw.get("transaction_id") or "").strip()

    date, dt = parse_date_value(raw.get("date"), raw.get("datetime"))
    if tx_type == "FREE_RECEIPT" and raw.get("date"):
        # A broker can book a delivery days after its effective transfer date.
        date, _ = parse_date_value(raw["date"])

    shares = parse_number(raw.get("shares")) or 0.0
    if tx_type != "MERGER":
        shares = abs(shares)
    price = parse_number(raw.get("price")) or 0.0
    amount = parse_number(raw.get("amount")) or 0.0
    fee = parse_number(raw.get("fee")) or 0.0
    tax = parse_number(raw.get("tax")) or 0.0
    original_amount = parse_number(raw.get("original_amount")) or 0.0
    fx_rate = parse_number(raw.get("fx_rate"))
    mcc_code = parse_number(raw.get("mcc_code"))

    price_eur = _price_eur(price, original_currency, fx_rate, currency)

    # Derive the cash amount when an exporter leaves it empty.
    if amount == 0 and shares and price:
        gross = shares * price_eur
        if tx_type in OUTFLOW_TYPES or tx_type == "IPO_SUBSCRIPTION":
            amount = -gross
        elif tx_type in INFLOW_TYPES:
            amount = gross

    # Normalise the direction of cash amounts.  IPO subscriptions keep their
    # signed amount so reimbursements remain inflows.
    if tx_type in OUTFLOW_TYPES:
        amount = -abs(amount)
    elif tx_type in INFLOW_TYPES:
        amount = abs(amount)

    # Fees are costs; taxes on trades/dividends are withholding.
    fee = -abs(fee)
    if tx_type == "DIVIDEND" and amount < 0:
        tax = abs(tax)  # reversal also returns withholding
    elif tx_type in {"BUY", "SELL", "DIVIDEND", "INTEREST_PAYMENT", "IPO_SUBSCRIPTION"}:
        tax = -abs(tax)

    if tx_type in CORPORATE_TYPES:
        amount, fee, tax = 0.0, 0.0, 0.0

    cash_flow = amount + fee + tax

    # External flows: deposits, withdrawals, transfers and in-kind deliveries.
    external_flow = 0.0
    if tx_type in EXTERNAL_IN_TYPES or tx_type in EXTERNAL_OUT_TYPES:
        external_flow = cash_flow
    elif tx_type == "GIFT":
        if shares > 0:
            external_flow = abs(amount) if amount else shares * price_eur
        else:
            external_flow = cash_flow
    elif tx_type in IN_KIND_TYPES and shares > 0:
        external_flow = abs(amount) if amount else shares * price_eur

    row = {
        "datetime": dt,
        "date": date,
        "account_type": account_type,
        "category": category,
        "type": tx_type,
        "asset_class": asset_class,
        "name": name,
        "symbol": symbol,
        "shares": shares,
        "price": price,
        "amount": amount,
        "fee": fee,
        "tax": tax,
        "currency": currency,
        "original_amount": original_amount,
        "original_currency": original_currency,
        "fx_rate": fx_rate,
        "description": description,
        "transaction_id": transaction_id,
        "counterparty_name": str(raw.get("counterparty_name") or "").strip(),
        "counterparty_iban": str(raw.get("counterparty_iban") or "").strip(),
        "payment_reference": str(raw.get("payment_reference") or "").strip(),
        "mcc_code": mcc_code,
        "cash_flow": cash_flow,
        "external_flow": external_flow,
    }
    row["connection_id"] = raw.get("connection_id")
    row["source"] = str(raw.get("source") or "csv").strip().lower() or "csv"
    row_hash = hashlib.sha256(_canonical_row(row).encode("utf-8")).hexdigest()
    row["row_hash"] = row_hash
    row["dedup_key"] = f"tid:{transaction_id}" if transaction_id else f"row:{row_hash}"
    return row


def _report_shell(rows: list[dict], errors: list[dict], meta: dict) -> dict:
    accounts: dict[str, int] = {}
    types: dict[str, int] = {}
    instruments: dict[str, dict] = {}
    dates = []
    for row in rows:
        accounts[row["account_type"]] = accounts.get(row["account_type"], 0) + 1
        types[row["type"]] = types.get(row["type"], 0) + 1
        if row["symbol"]:
            instruments.setdefault(
                row["symbol"],
                {"symbol": row["symbol"], "name": row["name"], "asset_class": row["asset_class"]},
            )
        dates.append(row["date"])
    filtered = int(meta.get("filtered_rows") or 0)
    return {
        "rows_total": len(rows) + len(errors) + filtered,
        "parsed": len(rows),
        "imported": 0,
        "duplicates": 0,
        "errors": [],
        "warnings": [],
        "duplicate_samples": [],
        "error_samples": [],
        "date_min": min(dates) if dates else None,
        "date_max": max(dates) if dates else None,
        "accounts": accounts,
        "types": types,
        "instruments": sorted(instruments.values(), key=lambda x: x["symbol"]),
        "meta": meta,
        "error_count": len(errors),
        "essentials_only": bool(meta.get("essentials_only")),
        "filtered_out": filtered,
    }


def _dedupe(
    rows: list[dict],
    errors: list[dict],
    meta: dict,
    existing_keys: set[str],
    existing_hashes: set[str],
) -> tuple[list[dict], dict]:
    report = _report_shell(rows, errors, meta)
    report["errors"] = [
        {"row": e["row"], "error": e["error"]} for e in errors[:25]
    ]
    report["error_count"] = len(errors)
    new_rows: list[dict] = []
    seen_keys: set[str] = set()
    seen_hashes: set[str] = set()
    seen_fingerprints: dict[tuple, dict] = {}
    duplicate_samples = []
    warnings = []

    for row in rows:
        key = row["dedup_key"]
        row_hash = row["row_hash"]
        is_duplicate = False
        if key in existing_keys or key in seen_keys:
            is_duplicate = True
        elif row_hash in existing_hashes or row_hash in seen_hashes:
            is_duplicate = True
        if is_duplicate:
            report["duplicates"] += 1
            if len(duplicate_samples) < 12:
                duplicate_samples.append({
                    "date": row["date"], "type": row["type"],
                    "name": row["name"], "symbol": row["symbol"],
                    "amount": row["amount"], "transaction_id": row["transaction_id"],
                })
            continue

        # A lightweight in-file near-duplicate warning (same economic row but
        # a different transaction id).  We still import it because savings
        # plans can legitimately produce identical rows.
        fp = (
            row["date"], row["type"], row["symbol"],
            round(row["shares"], 8), round(row["amount"], 2),
        )
        if fp in seen_fingerprints:
            warnings.append({
                "row": row["date"], "type": row["type"], "symbol": row["symbol"],
                "message": "Possible duplicate row in the same file",
            })
        seen_fingerprints[fp] = row

        new_rows.append(row)
        seen_keys.add(key)
        seen_hashes.add(row_hash)

    report["imported"] = len(new_rows)
    report["duplicate_samples"] = duplicate_samples
    report["warnings"] = warnings[:20]
    return new_rows, report


def _essentialize_row(row: dict) -> dict:
    for field in ESSENTIAL_STRIP_FIELDS:
        row[field] = None if field == "mcc_code" else (0.0 if field == "original_amount" else "")
    row["row_hash"] = hashlib.sha256(_canonical_row(row).encode("utf-8")).hexdigest()
    row["dedup_key"] = (
        f"tid:{row['transaction_id']}" if row["transaction_id"] else f"row:{row['row_hash']}"
    )
    return row


def _prepare_rows(text: str, essentials_only: bool = False) -> tuple[list[dict], list[dict], dict]:
    return parse_csv(text, essentials_only=essentials_only)


def _scope_rows(
    rows: list[dict],
    connection_id: int | None = None,
    source: str = "csv",
) -> list[dict]:
    connection = int(connection_id) if connection_id is not None else None
    normalized_source = str(source or "csv").strip().lower() or "csv"
    for row in rows:
        row["connection_id"] = connection
        row["source"] = normalized_source
        if connection is not None:
            key = row["dedup_key"]
            if not key.startswith(f"conn:{connection}:"):
                row["dedup_key"] = f"conn:{connection}:{key}"
            prefix = f"conn:{connection}:".encode("utf-8")
            row["row_hash"] = hashlib.sha256(
                prefix + str(row.get("row_hash") or "").encode("utf-8")
            ).hexdigest()
    return rows


def preview_import(text: str, replace: bool = False, essentials_only: bool = False) -> dict:
    rows, errors, meta = _prepare_rows(text, essentials_only=essentials_only)
    existing_keys = set() if replace else db.existing_dedup_keys()
    existing_hashes = set() if replace else db.existing_row_hashes()
    _, report = _dedupe(rows, errors, meta, existing_keys, existing_hashes)
    return report


def import_text(
    text: str,
    filename: str = "upload.csv",
    replace: bool = False,
    essentials_only: bool = False,
    connection_id: int | None = None,
    source: str = "csv",
) -> dict:
    rows, errors, meta = _prepare_rows(text, essentials_only=essentials_only)
    rows = _scope_rows(rows, connection_id=connection_id, source=source)
    if replace:
        db.delete_all_data()
    existing_keys = set() if replace else db.existing_dedup_keys()
    existing_hashes = set() if replace else db.existing_row_hashes()
    new_rows, report = _dedupe(rows, errors, meta, existing_keys, existing_hashes)

    for row in new_rows:
        if row["symbol"]:
            db.ensure_instrument(row["symbol"], row["name"], row["asset_class"])

    batch_id = db.create_batch(filename, report)
    imported = db.insert_transactions(new_rows, batch_id)
    report["imported"] = imported
    report["filename"] = filename
    db.set_meta("last_import", db.utcnow())
    db.bump_version()
    return report


def _manual_text(payload: dict, *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _manual_number(value: Any, label: str) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    parsed = parse_number(value)
    if parsed is None or not math.isfinite(parsed):
        raise ValueError(f"{label} must be a number.")
    if parsed < 0:
        raise ValueError(f"{label} cannot be negative.")
    return parsed


def create_manual_transaction(payload: dict) -> dict:
    """Validate and store one manually entered transaction."""
    if not isinstance(payload, dict):
        raise ValueError("Transaction body must be an object.")
    raw_type = _manual_text(payload, "type", "transaction_type")
    if not raw_type:
        raise ValueError("Transaction type is required.")
    tx_type = MANUAL_TYPE_ALIASES.get(_upper(raw_type))
    if not tx_type:
        raise ValueError(f"Unsupported transaction type: {raw_type!r}")

    raw_account = _manual_text(payload, "account_type", "account") or "DEFAULT"
    account_type = MANUAL_ACCOUNT_ALIASES.get(_upper(raw_account))
    if not account_type:
        raise ValueError("account_type must be CTO/DEFAULT or PEA.")

    symbol = _manual_text(payload, "symbol", "ticker").upper()
    if tx_type in {"BUY", "SELL", "DIVIDEND"} and not symbol:
        raise ValueError("Ticker is required for this transaction type.")

    raw_asset = _manual_text(payload, "asset_class", "asset")
    if raw_asset:
        asset_class = MANUAL_ASSET_ALIASES.get(_upper(raw_asset))
        if not asset_class:
            raise ValueError("asset_class must be Stock, Fund or Crypto.")
    elif symbol == "BTC":
        asset_class = "CRYPTO"
    else:
        asset_class = "STOCK" if symbol else ""
    if not symbol and tx_type in {"INTEREST_PAYMENT", "CUSTOMER_INPAYMENT", "TRANSFER_OUT"}:
        asset_class = ""

    raw_date = _manual_text(payload, "date")
    raw_datetime = _manual_text(payload, "datetime")
    if not raw_date and not raw_datetime:
        raw_date = date.today().isoformat()

    shares = _manual_number(payload.get("shares"), "Shares")
    price = _manual_number(payload.get("price"), "Price")
    amount = _manual_number(payload.get("amount"), "Amount")
    fee = _manual_number(payload.get("fee"), "Fee") or 0.0
    tax = _manual_number(payload.get("tax"), "Tax") or 0.0

    if tx_type in {"BUY", "SELL"}:
        if amount is None:
            if shares is None or price is None:
                raise ValueError("Enter shares and price, or a total amount with shares or price.")
            amount = shares * price
        if shares is None:
            if price and amount:
                shares = amount / price
            else:
                raise ValueError("Enter shares or a total amount and price.")
        if price is None:
            if shares and amount:
                price = amount / shares
            else:
                raise ValueError("Enter price or a total amount and shares.")
        if shares <= 0:
            raise ValueError("Shares must be greater than zero for a trade.")
        if amount <= 0:
            raise ValueError("Amount must be greater than zero for a trade.")
    elif tx_type in {"DIVIDEND", "INTEREST_PAYMENT", "CUSTOMER_INPAYMENT", "TRANSFER_OUT"}:
        if amount is None or amount <= 0:
            raise ValueError("Enter a positive amount.")
        shares = shares or 0.0
        price = price or 0.0

    description = _manual_text(payload, "description")
    if not description:
        if tx_type == "BUY":
            description = f"Bought {shares:g} × {symbol}"
        elif tx_type == "SELL":
            description = f"Sold {shares:g} × {symbol}"
        elif tx_type == "DIVIDEND":
            description = f"Dividend {symbol}"
        elif tx_type == "INTEREST_PAYMENT":
            description = "Interest"
        elif tx_type == "CUSTOMER_INPAYMENT":
            description = "Deposit"
        else:
            description = "Withdrawal"

    transaction_id = _manual_text(payload, "transaction_id") or f"MANUAL-{uuid.uuid4().hex[:16].upper()}"
    row = normalise_row({
        "datetime": raw_datetime,
        "date": raw_date,
        "account_type": account_type,
        "category": _manual_text(payload, "category") or (
            "TRADING" if tx_type in {"BUY", "SELL"} else "CASH"
        ),
        "type": tx_type,
        "asset_class": asset_class,
        "name": _manual_text(payload, "name") or symbol or description,
        "symbol": symbol,
        "shares": shares if shares is not None else 0.0,
        "price": price if price is not None else 0.0,
        "amount": amount if amount is not None else 0.0,
        "fee": fee,
        "tax": tax,
        "currency": _upper(payload.get("currency")) or "EUR",
        "description": description,
        "transaction_id": transaction_id,
        "source": "manual",
    })
    if row["symbol"]:
        db.ensure_instrument(row["symbol"], row["name"], row["asset_class"])
    imported = db.insert_transactions([row])
    if imported:
        db.set_meta("last_import", db.utcnow())
        db.bump_version()
    return {"ok": True, "imported": imported, "transaction": row}


def save_holding_override(payload: dict) -> dict:
    """Validate and store one row-level holding edit as a Web entry."""
    if not isinstance(payload, dict):
        raise ValueError("Holding edit body must be an object.")
    raw_bucket = _manual_text(payload, "bucket", "account_type", "account", "scope")
    bucket = OVERRIDE_BUCKET_ALIASES.get(_upper(raw_bucket))
    if not bucket:
        raise ValueError("bucket must be CTO/DEFAULT, PEA or BTC.")
    symbol = _manual_text(payload, "symbol", "ticker").upper()
    if not symbol:
        raise ValueError("symbol is required.")

    shares = _manual_number(payload.get("shares"), "Shares")
    average_cost = _manual_number(
        payload.get("average_cost", payload.get("avg_cost")), "Avg cost"
    )
    price = _manual_number(payload.get("price"), "Price")
    if shares is None:
        raise ValueError("Shares is required.")
    if average_cost is None:
        raise ValueError("Avg cost is required.")
    if price is None:
        raise ValueError("Price is required.")

    raw_currency = _manual_text(payload, "price_currency") or "EUR"
    currency = OVERRIDE_CURRENCY_ALIASES.get(_upper(raw_currency))
    if not currency:
        raise ValueError("price_currency must be EUR, USD or JPY.")

    return db.upsert_holding_override(
        bucket, symbol, shares, average_cost, price, currency,
    )


def _transaction_bucket(tx: dict) -> str:
    """Match the analytics bucket split for a stored transaction."""
    symbol = (tx.get("symbol") or "").upper()
    asset_class = _upper(tx.get("asset_class"))
    account_type = _upper(tx.get("account_type") or "DEFAULT")
    if symbol == "BTC" or asset_class == "CRYPTO":
        return "BTC"
    if account_type == "PEA":
        return "PEA"
    return "CTO"


def _trade_price_currency(tx: dict | None) -> str:
    if not tx:
        return "EUR"
    return _upper(tx.get("original_currency") or tx.get("currency") or "EUR") or "EUR"


def _advanced_trade_payload(tx: dict) -> dict:
    return {
        "id": tx["id"],
        "date": tx["date"],
        "type": tx["type"],
        "shares": tx["shares"],
        "price": tx["price"],
        "price_currency": _trade_price_currency(tx),
        "amount": tx["amount"],
        "fee": tx["fee"],
        "tax": tx["tax"],
        "description": tx.get("description") or "",
        "transaction_id": tx.get("transaction_id") or "",
        "account_type": tx.get("account_type") or "DEFAULT",
        "asset_class": tx.get("asset_class") or "",
        "name": tx.get("name") or "",
        "symbol": tx.get("symbol") or "",
    }


def _advanced_trade_date(payload: dict, existing: dict | None) -> str:
    raw = _manual_text(payload, "date", "trade_date")
    if not raw:
        if existing:
            return existing["date"]
        raise ValueError("date is required (YYYY-MM-DD).")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise ValueError("date must use YYYY-MM-DD format.")
    try:
        date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("date must use YYYY-MM-DD format.") from exc
    return raw


def _advanced_trade_fx_rate(
    currency: str, trade_day: str, existing: dict | None,
) -> float | None:
    if currency == "EUR":
        return None
    if existing and _trade_price_currency(existing) == currency and existing.get("fx_rate"):
        return float(existing["fx_rate"])
    rows = sorted(db.get_fx().get(currency) or [], key=lambda row: row["date"])
    if not rows:
        raise ValueError(f"No {currency}/EUR exchange rate available.")
    chosen = None
    for row in rows:
        if row["date"] <= trade_day:
            chosen = row
    chosen = chosen or rows[0]
    rate = float(chosen.get("rate") or 0)
    if rate <= 0:
        raise ValueError(f"No {currency}/EUR exchange rate available.")
    return rate


def _optional_manual_number(
    payload: dict, key: str, label: str, fallback: float,
) -> float:
    if key in payload and str(payload.get(key)).strip() != "":
        value = _manual_number(payload.get(key), label)
        return float(value) if value is not None else fallback
    return fallback


def list_holding_transactions(bucket_raw: Any, symbol_raw: Any) -> dict:
    """Return dated trade rows for one holding (bucket + symbol)."""
    bucket = OVERRIDE_BUCKET_ALIASES.get(_upper(bucket_raw))
    if not bucket:
        raise ValueError("bucket must be CTO/DEFAULT, PEA or BTC.")
    symbol = str(symbol_raw or "").strip().upper()
    if not symbol:
        raise ValueError("symbol is required.")
    rows = [
        tx for tx in db.all_transactions()
        if (tx.get("symbol") or "").upper() == symbol
        and _transaction_bucket(tx) == bucket
        and (tx.get("type") or "") in HOLDING_HISTORY_TYPES
    ]
    rows.sort(key=lambda tx: (tx["date"] or "", tx.get("datetime") or "", tx["id"]))
    return {
        "bucket": bucket,
        "symbol": symbol,
        "transactions": [_advanced_trade_payload(tx) for tx in rows],
    }


def save_holding_transaction(payload: dict, batch_id: int | None = None) -> dict:
    """Create or update one dated buy/sell trade for an existing holding."""
    if not isinstance(payload, dict):
        raise ValueError("Trade edit body must be an object.")
    raw_bucket = _manual_text(payload, "bucket", "account_type", "account", "scope")
    bucket = OVERRIDE_BUCKET_ALIASES.get(_upper(raw_bucket))
    if not bucket:
        raise ValueError("bucket must be CTO/DEFAULT, PEA or BTC.")
    symbol = _manual_text(payload, "symbol", "ticker").upper()
    if not symbol:
        raise ValueError("symbol is required.")

    existing: dict | None = None
    raw_id = payload.get("id", payload.get("tx_id"))
    if raw_id is not None and not isinstance(raw_id, bool) and str(raw_id).strip() != "":
        try:
            tx_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid transaction id.") from exc
        existing = db.get_transaction(tx_id)
        if not existing:
            raise ValueError("Transaction not found.")
        if (
            (existing.get("symbol") or "").upper() != symbol
            or _transaction_bucket(existing) != bucket
        ):
            raise ValueError("Transaction does not belong to this holding.")
        if existing['type'] not in HOLDING_HISTORY_TYPES:
            raise ValueError("This transaction cannot be edited from Holdings.")

    raw_type = _manual_text(payload, "type") or ((existing or {}).get("type") or "")
    tx_type = MANUAL_TYPE_ALIASES.get(_upper(raw_type))
    receipt = existing is not None and existing['type'] == 'FREE_RECEIPT'
    if receipt:
        if _upper(raw_type) != 'FREE_RECEIPT':
            raise ValueError('A share transfer must remain a FREE_RECEIPT.')
        tx_type = 'FREE_RECEIPT'
    elif tx_type not in {"BUY", "SELL"}:
        raise ValueError("Trade type must be BUY or SELL.")

    shares = _optional_manual_number(
        payload, "shares", "Shares", float((existing or {}).get("shares") or 0.0)
    )
    price = _optional_manual_number(
        payload, "price", "Price", float((existing or {}).get("price") or 0.0)
    )
    if shares <= 0:
        raise ValueError("Shares must be greater than zero for a trade.")
    if price <= 0 and not receipt:
        raise ValueError("Price must be greater than zero for a trade.")
    fee = _optional_manual_number(
        payload, "fee", "Fee", abs(float((existing or {}).get("fee") or 0.0))
    )
    tax = _optional_manual_number(
        payload, "tax", "Tax", abs(float((existing or {}).get("tax") or 0.0))
    )
    date_s = _advanced_trade_date(payload, existing)

    raw_currency = _manual_text(payload, "price_currency", "currency")
    if raw_currency:
        currency = OVERRIDE_CURRENCY_ALIASES.get(_upper(raw_currency))
        if not currency:
            raise ValueError("price_currency must be EUR, USD or JPY.")
    else:
        currency = _trade_price_currency(existing) if existing else "EUR"
    raw_fx = payload.get("fx_rate")
    if currency != "EUR" and raw_fx is not None and str(raw_fx).strip() != "":
        parsed_fx = parse_number(raw_fx)
        if parsed_fx is None or not math.isfinite(parsed_fx) or parsed_fx <= 0:
            raise ValueError("fx_rate must be a positive number.")
        fx_rate: float | None = parsed_fx
    else:
        fx_rate = _advanced_trade_fx_rate(currency, date_s, existing)

    inst = db.get_instrument(symbol) or {}
    asset_class = (existing or {}).get("asset_class") or inst.get("asset_class") or ""
    if bucket == "BTC":
        asset_class = "CRYPTO"
    elif not asset_class:
        asset_class = "STOCK"
    name = (existing or {}).get("name") or inst.get("resolved_name") or inst.get("name") or symbol
    description = _manual_text(payload, "description")
    if not description:
        description = (existing or {}).get("description") or (
            f"Bought {shares:g} × {symbol}" if tx_type == "BUY"
            else f"Sold {shares:g} × {symbol}"
        )
    transaction_id = (existing or {}).get("transaction_id") or f"MANUAL-{uuid.uuid4().hex[:16].upper()}"
    existing_time = "00:00:00"
    if existing and existing.get("datetime") and "T" in existing["datetime"]:
        existing_time = existing["datetime"].split("T", 1)[1] or existing_time

    row = normalise_row({
        "datetime": existing['datetime'] if receipt else f"{date_s}T{existing_time}",
        "date": date_s,
        "account_type": "PEA" if bucket == "PEA" else "DEFAULT",
        "category": "DELIVERY" if receipt else "TRADING",
        "type": tx_type,
        "asset_class": asset_class,
        "name": name,
        "symbol": symbol,
        "shares": shares,
        "price": price,
        "amount": 0,
        "fee": fee,
        "tax": tax,
        "currency": "EUR",
        "original_amount": shares * price if currency != "EUR" else 0,
        "original_currency": currency if currency != "EUR" else "",
        "fx_rate": fx_rate,
        "description": description,
        "transaction_id": transaction_id,
    })
    if existing:
        for field in (
            "counterparty_name", "counterparty_iban", "payment_reference", "mcc_code",
        ):
            row[field] = existing.get(field)
    if symbol:
        db.ensure_instrument(symbol, name, asset_class)

    action = "updated" if existing else "added"
    report = {
        "rows_total": 1,
        "imported": 1,
        "action": action,
        "advanced_edit": {"action": action, "transaction": row},
    }
    if existing:
        _scope_rows(
            [row],
            connection_id=existing.get("connection_id"),
            source=existing.get("source") or "csv",
        )
        saved = db.update_transaction(existing["id"], row)
        if not saved:
            raise ValueError("Transaction not found.")
    else:
        if batch_id is None:
            batch_id = db.create_batch("Advanced edit", report)
        report["batch_id"] = batch_id
        imported = db.insert_transactions([row], batch_id)
        if not imported:
            raise ValueError("Could not save transaction.")
        saved = db.get_transaction_by_dedup_key(row["dedup_key"])
        if not saved:
            raise ValueError("Could not save transaction.")
    if existing and batch_id is None:
        batch_id = db.create_batch("Advanced edit", report)
    db.delete_holding_override(bucket, symbol)
    db.set_meta("last_import", db.utcnow())
    db.bump_version()
    return {
        "ok": True,
        "imported": 1,
        "filename": "Advanced edit",
        "batch_id": batch_id,
        "action": action,
        "transaction": saved,
    }


def delete_holding_transaction(payload: dict, batch_id: int | None = None) -> dict:
    """Delete one dated buy/sell trade from a holding."""
    if not isinstance(payload, dict):
        raise ValueError("Trade delete body must be an object.")
    raw_bucket = _manual_text(payload, "bucket", "account_type", "account", "scope")
    bucket = OVERRIDE_BUCKET_ALIASES.get(_upper(raw_bucket))
    if not bucket:
        raise ValueError("bucket must be CTO/DEFAULT, PEA or BTC.")
    symbol = _manual_text(payload, "symbol", "ticker").upper()
    if not symbol:
        raise ValueError("symbol is required.")
    raw_id = payload.get("id", payload.get("tx_id"))
    if raw_id is None or isinstance(raw_id, bool) or str(raw_id).strip() == "":
        raise ValueError("Transaction id is required.")
    try:
        tx_id = int(raw_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid transaction id.") from exc
    existing = db.get_transaction(tx_id)
    if not existing:
        raise ValueError("Transaction not found.")
    if (
        (existing.get("symbol") or "").upper() != symbol
        or _transaction_bucket(existing) != bucket
    ):
        raise ValueError("Transaction does not belong to this holding.")
    if existing['type'] not in HOLDING_HISTORY_TYPES:
        raise ValueError("This transaction cannot be deleted from Holdings.")
    if not db.delete_transaction(tx_id):
        raise ValueError("Transaction not found.")
    report = {
        "rows_total": 1,
        "imported": 1,
        "action": "deleted",
        "advanced_edit": {"action": "deleted", "transaction": existing},
    }
    if batch_id is None:
        batch_id = db.create_batch("Advanced edit", report)
    db.delete_holding_override(bucket, symbol)
    db.set_meta("last_import", db.utcnow())
    db.bump_version()
    return {
        "ok": True,
        "deleted": 1,
        "filename": "Advanced edit",
        "batch_id": batch_id,
        "action": "deleted",
        "transaction": existing,
    }
