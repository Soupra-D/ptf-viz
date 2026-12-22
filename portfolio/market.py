"""Market data: Yahoo Finance chart/search + ECB FX via Frankfurter.

No API key is required.  Yahoo's public endpoints are unofficial and can be
rate-limited; results are cached in SQLite and requests are retried politely.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from . import db

log = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)
YAHOO_HOSTS = ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com")
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")

GOOGLE_SUFFIX = {
    "NASDAQ": "", "NYSE": "", "NYSEARCA": "", "AMEX": "", "BATS": "",
    "EPA": ".PA", "ETR": ".DE", "FRA": ".F", "LON": ".L", "TYO": ".T",
    "HKG": ".HK", "SWX": ".SW", "CPH": ".CO", "STO": ".ST", "OSL": ".OL",
    "HEL": ".HE", "BIT": ".MI", "MCE": ".MC", "AMS": ".AS", "BRU": ".BR",
    "LIS": ".LS", "VIE": ".VI", "WSE": ".WA", "KRX": ".KS", "SHA": ".SS",
    "SHE": ".SZ", "TSE": ".T", "TOR": ".TO", "ASX": ".AX", "INDEXSP": "",
    "INDEXEPA": "", "INDEXNASDAQ": "", "INDEXDJX": "", "INDEXEURO": "",
}
GOOGLE_SPECIAL = {
    ".INX": "^GSPC", ".FCHI": "^FCHI", ".NDX": "^NDX", ".STOXX50E": "^STOXX50E",
    ".DJI": "^DJI", ".IXIC": "^IXIC", ".GDAXI": "^GDAXI", ".SSMI": "^SSMI",
    ".FTSE": "^FTSE", ".HSI": "^HSI", ".N225": "^N225", ".VIX": "^VIX",
}
CRYPTO_ALIASES = {
    "BTC": "BTC-EUR", "BITCOIN": "BTC-EUR", "BTCUSD": "BTC-USD",
    "ETH": "ETH-EUR", "ETHEREUM": "ETH-EUR", "SOL": "SOL-EUR",
}
MINOR_EXCHANGES = {"STU", "SG", "BER", "MUN", "DU", "HM", "FRA"}

_search_cache: dict[str, tuple[float, list[dict]]] = {}
_chart_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()
_CACHE_TTL = 3600


def _cached(cache: dict, key: str) -> Any | None:
    with _cache_lock:
        item = cache.get(key)
        if item and time.time() - item[0] < _CACHE_TTL:
            return item[1]
    return None


def _store(cache: dict, key: str, value: Any) -> None:
    with _cache_lock:
        cache[key] = (time.time(), value)


def _http_json(url: str, timeout: int = 20, retries: int = 3) -> Any:
    last_error: Exception | None = None
    for attempt in range(retries):
        target = url
        if attempt:
            # Alternate between Yahoo's two query hosts on failures.
            if "query2.finance.yahoo.com" in target:
                target = target.replace("query2.finance.yahoo.com", "query1.finance.yahoo.com")
            elif "query1.finance.yahoo.com" in target:
                target = target.replace("query1.finance.yahoo.com", "query2.finance.yahoo.com")
        request = urllib.request.Request(
            target,
            headers={
                "User-Agent": UA,
                "Accept": "application/json,text/plain,*/*",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read()
            return json.loads(payload.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (429, 500, 502, 503, 504):
                time.sleep(1.2 * (attempt + 1))
                continue
            # Yahoo reports unknown symbols as an HTTP 404 whose body is still
            # a regular JSON chart payload with a descriptive ``chart.error``.
            # Return it so callers can turn it into a clean ValueError.
            try:
                parsed = json.loads(exc.read().decode("utf-8"))
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
            raise RuntimeError(f"Yahoo Finance returned HTTP {exc.code}") from exc
        except Exception as exc:  # noqa: BLE001 - network layer
            last_error = exc
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"network request failed: {last_error}")


def _norm_name(value: str) -> str:
    value = (value or "").lower()
    value = re.sub(r"[^a-z0-9 ]+", " ", value)
    stop = {
        "the", "inc", "corp", "corporation", "company", "plc", "ltd", "limited",
        "sa", "se", "ag", "nv", "etf", "ucits", "acc", "dist", "class", "a",
        "b", "c", "fund", "index", "trust", "holdings", "group",
    }
    return " ".join(w for w in value.split() if w not in stop)


def _name_score(a: str, b: str) -> float:
    na, nb = _norm_name(a), _norm_name(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def _quote_score(quote: dict, query: str, name: str = "", isin: str = "") -> float:
    symbol = str(quote.get("symbol") or "")
    short = str(quote.get("shortname") or "")
    long = str(quote.get("longname") or "")
    score = 0.0
    if symbol.upper() == query.upper():
        score += 120
    if isin and isin.upper() in symbol.upper():
        score += 50
    if name:
        # Yahoo's shortname may be an abbreviation (e.g. "LVMH") while the
        # longname carries the full company name, so compare against both.
        best_name = max(_name_score(name, short), _name_score(name, long))
        score += 70 * best_name
    else:
        best_name = max(_name_score(query, short), _name_score(query, long))
        score += 25 * best_name
    quote_type = str(quote.get("quoteType") or "").upper()
    score += {
        "ETF": 10, "EQUITY": 8, "MUTUALFUND": 7,
        "CRYPTOCURRENCY": 10, "INDEX": 6,
    }.get(quote_type, 0)
    exchange = str(quote.get("exchange") or "").upper()
    if exchange in MINOR_EXCHANGES:
        score -= 8
    if symbol.endswith((".SG", ".BE", ".MU", ".DU", ".HM")):
        score -= 5
    return score


def search_yahoo(query: str, count: int = 10) -> list[dict]:
    key = f"{query}|{count}"
    cached = _cached(_search_cache, key)
    if cached is not None:
        return cached
    url = (
        f"{YAHOO_HOSTS[0]}/v1/finance/search?q={urllib.parse.quote(query)}"
        f"&quotesCount={count}&newsCount=0&listsCount=0"
    )
    try:
        data = _http_json(url)
    except Exception as exc:  # noqa: BLE001
        log.warning("Yahoo search failed for %s: %s", query, exc)
        return []
    quotes = [
        q for q in data.get("quotes", [])
        if q.get("symbol") and q.get("quoteType") not in {"OPTION", "FUTURE"}
    ]
    _store(_search_cache, key, quotes)
    return quotes


def _google_to_yahoo(query: str) -> str | None:
    query = query.strip()
    if "google.com/finance/quote/" in query:
        query = query.split("/quote/")[-1].split("?")[0].split("#")[0]
    query = urllib.parse.unquote(query)
    if not query:
        return None
    upper = query.upper()

    # Google Finance special index tickers such as ".INX:INDEXSP".
    for special, yahoo in GOOGLE_SPECIAL.items():
        if upper.startswith(special + ":") or upper.endswith(":" + special):
            return yahoo

    if ":" in upper:
        parts = upper.split(":")
        if len(parts) == 2:
            first, second = parts
            if first in GOOGLE_SUFFIX:
                ticker, exchange = second, first
            elif second in GOOGLE_SUFFIX:
                ticker, exchange = first, second
            else:
                return None
            if ticker.startswith(".") and ticker in GOOGLE_SPECIAL:
                return GOOGLE_SPECIAL[ticker]
            suffix = GOOGLE_SUFFIX[exchange]
            if suffix and not ticker.endswith(suffix):
                ticker += suffix
            return ticker
    return None


def resolve_ticker(query: str, name: str = "") -> dict:
    """Resolve a Google/Yahoo ticker or ISIN to a Yahoo symbol."""
    original = (query or "").strip()
    if not original:
        raise ValueError("Empty ticker")
    upper = original.upper()

    if upper in CRYPTO_ALIASES:
        symbol = CRYPTO_ALIASES[upper]
        return {
            "symbol": symbol, "name": symbol, "query": original,
            "status": "resolved", "confidence": 1.0, "alternatives": [],
        }

    converted = _google_to_yahoo(original)
    if converted:
        # An explicit Google Finance ticker (or URL) maps deterministically to
        # a Yahoo symbol; no network search is needed to resolve it.
        return {
            "symbol": converted, "name": converted, "query": query,
            "status": "resolved", "confidence": 1.0, "alternatives": [],
        }

    if upper.startswith("^") or re.search(r"=([XF])$", upper):
        return {
            "symbol": upper, "name": upper, "query": query,
            "status": "resolved", "confidence": 1.0, "alternatives": [],
        }

    isin = upper if ISIN_RE.match(upper) else ""
    quotes: list[dict] = []
    if isin:
        quotes = search_yahoo(isin, 12)
        if not quotes and name:
            quotes = search_yahoo(name, 12)
    if not quotes:
        quotes = search_yahoo(original, 12)
    if not quotes:
        return {
            "symbol": "", "name": "", "query": query,
            "status": "unresolved", "confidence": 0.0, "alternatives": [],
        }

    scored = sorted(
        ((_quote_score(q, upper, name, isin), q) for q in quotes),
        key=lambda item: item[0], reverse=True,
    )
    best_score, best = scored[0]
    alternatives = [
        {
            "symbol": q.get("symbol"), "name": q.get("shortname") or q.get("longname"),
            "exchange": q.get("exchDisp") or q.get("exchange"),
            "type": q.get("quoteType"), "score": round(score, 1),
        }
        for score, q in scored[:5]
    ]
    status = "resolved" if best_score >= 45 else "low_confidence"
    return {
        "symbol": best.get("symbol"),
        "name": best.get("longname") or best.get("shortname") or best.get("symbol"),
        "exchange": best.get("exchDisp") or best.get("exchange"),
        "quote_type": best.get("quoteType"),
        "query": query,
        "status": status,
        "confidence": round(min(best_score / 100.0, 1.0), 2),
        "alternatives": alternatives,
    }


def fetch_chart(symbol: str, start: date, end: date) -> dict:
    """Fetch daily prices and split events for ``symbol`` between dates."""
    cache_key = f"{symbol}|{start}|{end}"
    cached = _cached(_chart_cache, cache_key)
    if cached is not None:
        return cached
    p1 = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp()) - 86400
    p2 = int(
        datetime(end.year, end.month, end.day, tzinfo=timezone.utc).timestamp()
    ) + 86400
    url = (
        f"{YAHOO_HOSTS[0]}/v8/finance/chart/{urllib.parse.quote(symbol, safe='^=.-')}"
        f"?period1={p1}&period2={p2}&interval=1d&events=split,div"
        f"&includeAdjustedClose=true"
    )
    data = _http_json(url)
    chart = data.get("chart") or {}
    if chart.get("error"):
        raise ValueError(chart["error"].get("description") or "Yahoo chart error")
    result = (chart.get("result") or [None])[0]
    if not result:
        raise ValueError(f"No data found for {symbol}")

    meta = result.get("meta") or {}
    timestamps = result.get("timestamp") or []
    indicators = result.get("indicators") or {}
    quote = (indicators.get("quote") or [{}])[0]
    closes = quote.get("close") or []
    adj_container = (indicators.get("adjclose") or [{}])[0]
    adjcloses = adj_container.get("adjclose") or []

    events = result.get("events") or {}
    splits_raw = events.get("splits") or {}
    splits = []
    for item in splits_raw.values() if isinstance(splits_raw, dict) else []:
        numerator = float(item.get("numerator") or 1)
        denominator = float(item.get("denominator") or 1)
        if denominator == 0:
            continue
        ratio = numerator / denominator
        if ratio <= 0 or ratio == 1:
            continue
        ts = item.get("date")
        if ts is None:
            continue
        split_date = datetime.fromtimestamp(int(ts), timezone.utc).date().isoformat()
        splits.append({"date": split_date, "ratio": ratio})
    splits.sort(key=lambda x: x["date"])

    dividends = []
    dividends_raw = events.get("dividends") or {}
    for item in dividends_raw.values() if isinstance(dividends_raw, dict) else []:
        ts = item.get("date")
        amount = item.get("amount")
        if ts is None or amount is None:
            continue
        dividends.append({
            "date": datetime.fromtimestamp(int(ts), timezone.utc).date().isoformat(),
            "amount": float(amount),
        })
    dividends.sort(key=lambda x: x["date"])

    points: list[dict] = []
    for index, ts in enumerate(timestamps):
        close = closes[index] if index < len(closes) else None
        if close is None:
            continue
        day = datetime.fromtimestamp(int(ts), timezone.utc).date().isoformat()
        adjusted = adjcloses[index] if index < len(adjcloses) else None
        factor = 1.0
        for split in splits:
            if split["date"] > day:
                factor *= split["ratio"]
        points.append({
            "date": day,
            "close": float(close),
            "adj_close": float(adjusted) if adjusted is not None else float(close),
            "raw_close": float(close) * factor,
            "currency": meta.get("currency") or "USD",
        })
    # De-duplicate dates (keep the last point).
    dedup: dict[str, dict] = {p["date"]: p for p in points}
    points = [dedup[k] for k in sorted(dedup)]
    result_payload = {
        "symbol": symbol,
        "name": meta.get("longName") or meta.get("shortName") or symbol,
        "currency": meta.get("currency") or "USD",
        "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
        "points": points,
        "splits": splits,
        "dividends": dividends,
        "regular_market_price": meta.get("regularMarketPrice"),
    }
    _store(_chart_cache, cache_key, result_payload)
    return result_payload


def fetch_fx(start: date, end: date, currencies: set[str]) -> list[dict]:
    """Return ECB rates expressed as units of currency per 1 EUR."""
    currencies = {c for c in currencies if c and c != "EUR"}
    if not currencies:
        return []
    rows: list[dict] = []
    symbols = ",".join(sorted(currencies))
    url = (
        f"https://api.frankfurter.dev/v1/{start.isoformat()}..{end.isoformat()}"
        f"?base=EUR&symbols={urllib.parse.quote(symbols)}"
    )
    try:
        data = _http_json(url, retries=2)
        rates = data.get("rates") or {}
        for day, values in rates.items():
            for currency, rate in values.items():
                if rate:
                    rows.append({"date": day, "currency": currency, "rate": float(rate)})
    except Exception as exc:  # noqa: BLE001
        log.warning("Frankfurter FX failed: %s", exc)

    have = {row["currency"] for row in rows}
    missing = currencies - have
    for currency in sorted(missing):
        try:
            chart = fetch_chart(f"EUR{currency}=X", start, end)
            for point in chart["points"]:
                rows.append({
                    "date": point["date"], "currency": currency,
                    "rate": point["close"],
                })
        except Exception as exc:  # noqa: BLE001
            log.warning("Yahoo FX failed for %s: %s", currency, exc)
    return rows


def latest_quote(symbol: str) -> dict:
    end = date.today()
    start = end - timedelta(days=10)
    chart = fetch_chart(symbol, start, end)
    points = chart["points"]
    latest = points[-1] if points else None
    previous = points[-2] if len(points) > 1 else None
    change = None
    if latest and previous and previous["close"]:
        change = latest["close"] / previous["close"] - 1
    return {
        "symbol": symbol,
        "name": chart["name"],
        "currency": chart["currency"],
        "price": latest["close"] if latest else None,
        "date": latest["date"] if latest else None,
        "change_pct": change,
        "exchange": chart.get("exchange"),
    }


# ---------------------------------------------------------------------------
# Background refresh
# ---------------------------------------------------------------------------

_refresh_lock = threading.Lock()
_refresh_states: dict[str, dict[str, Any]] = {}


def _new_refresh_state() -> dict[str, Any]:
    return {
        "running": False,
        "started_at": None,
        "finished_at": None,
        "total": 0,
        "done": 0,
        "current": None,
        "errors": [],
        "message": "",
    }


def _refresh_key() -> str:
    return str(db.current_path())


def _refresh_state_for(key: str) -> dict[str, Any]:
    state = _refresh_states.get(key)
    if state is None:
        state = _new_refresh_state()
        _refresh_states[key] = state
    return state


def _update_refresh_state(key: str, **fields: Any) -> None:
    with _refresh_lock:
        _refresh_state_for(key).update(fields)


def _copy_state(state: dict[str, Any]) -> dict[str, Any]:
    copied = dict(state)
    copied["errors"] = list(state.get("errors") or [])
    return copied


def get_refresh_status() -> dict:
    key = _refresh_key()
    with _refresh_lock:
        return _copy_state(_refresh_state_for(key))


def is_stale(hours: int = 6) -> bool:
    raw = db.get_meta("last_refresh", "")
    if not raw:
        return True
    try:
        last = datetime.fromisoformat(raw)
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - last).total_seconds() > hours * 3600
    except ValueError:
        return True


def start_refresh(force: bool = False) -> dict:
    if force:
        with _cache_lock:
            _chart_cache.clear()
    key = _refresh_key()
    with _refresh_lock:
        state = _refresh_state_for(key)
        if state["running"]:
            return _copy_state(state)
        state.update({
            "running": True,
            "started_at": db.utcnow(),
            "finished_at": None,
            "total": 0,
            "done": 0,
            "current": None,
            "errors": [],
            "message": "Starting…",
        })
    thread = threading.Thread(target=_refresh_worker, args=(force, key), daemon=True)
    thread.start()
    return get_refresh_status()


def maybe_start_refresh() -> None:
    if db.count_transactions() and is_stale():
        start_refresh(force=False)


def _refresh_worker(force: bool, key: str | None = None) -> None:
    key = key or _refresh_key()
    errors: list[dict] = []
    with db.using_path(Path(key)):
        try:
            txs = db.all_transactions()
            if not txs:
                _update_refresh_state(
                    key,
                    running=False,
                    finished_at=db.utcnow(),
                    message="No transactions to refresh",
                )
                return
            start = date.fromisoformat(min(t["date"] for t in txs)) - timedelta(days=60)
            end = date.today()
            symbols = sorted({t["symbol"] for t in txs if t["symbol"]})
            _update_refresh_state(
                key,
                total=len(symbols),
                done=0,
                message="Resolving instruments…",
            )

            currencies: set[str] = {"EUR"}
            for tx in txs:
                for code in (tx.get("original_currency"), tx.get("currency")):
                    if code and code.upper() != "EUR":
                        currencies.add(code.upper())
            for override in db.get_holding_overrides().values():
                code = str(override.get("price_currency") or "").upper()
                if code and code != "EUR":
                    currencies.add(code)
            for index, symbol in enumerate(symbols, start=1):
                instrument = db.get_instrument(symbol) or {
                    "symbol": symbol, "name": "", "asset_class": "",
                }
                _update_refresh_state(
                    key,
                    current=symbol,
                    done=index - 1,
                    message=f"Fetching {symbol}…",
                )
                try:
                    resolved = _resolve_instrument(instrument)
                    yahoo_symbol = resolved.get("symbol") or ""
                    if not yahoo_symbol:
                        raise ValueError("could not resolve a Yahoo symbol")
                    chart = fetch_chart(yahoo_symbol, start, end)
                    db.upsert_prices(symbol, chart["points"])
                    db.replace_splits(symbol, chart["splits"])
                    currencies.add(chart["currency"])
                    db.upsert_instrument(
                        symbol,
                        yahoo_symbol=yahoo_symbol,
                        resolved_name=resolved.get("name") or chart["name"],
                        currency=chart["currency"],
                        status=resolved.get("status") or "resolved",
                        confidence=resolved.get("confidence"),
                        alternatives=json.dumps(resolved.get("alternatives") or []),
                        last_fetched=db.utcnow(),
                        error="",
                    )
                except Exception as exc:  # noqa: BLE001 - continue with other symbols
                    log.warning("refresh failed for %s: %s", symbol, exc)
                    errors.append({"symbol": symbol, "error": str(exc)})
                    db.upsert_instrument(
                        symbol,
                        status="unresolved",
                        error=str(exc)[:500],
                        last_fetched=db.utcnow(),
                    )
                time.sleep(0.25)

            _update_refresh_state(
                key,
                done=len(symbols),
                message="Fetching FX rates…",
            )
            fx_rows = fetch_fx(start, end, currencies)
            if fx_rows:
                db.upsert_fx(fx_rows)

            db.set_meta("last_refresh", db.utcnow())
            db.bump_version()
            _update_refresh_state(
                key,
                running=False,
                finished_at=db.utcnow(),
                current=None,
                errors=errors,
                message=(
                    f"Updated {len(symbols) - len(errors)}/{len(symbols)} instruments"
                    if errors else f"Updated {len(symbols)} instruments"
                ),
            )
        except Exception as exc:  # noqa: BLE001 - surface fatal error
            log.exception("refresh worker failed")
            _update_refresh_state(
                key,
                running=False,
                finished_at=db.utcnow(),
                errors=errors + [{"symbol": "*", "error": str(exc)}],
                message=f"Refresh failed: {exc}",
            )


def _resolve_instrument(instrument: dict) -> dict:
    symbol = instrument.get("symbol") or ""
    name = instrument.get("name") or ""
    if instrument.get("status") == "manual" and instrument.get("yahoo_symbol"):
        return {
            "symbol": instrument["yahoo_symbol"],
            "name": instrument.get("resolved_name") or name,
            "status": "manual",
            "confidence": 1.0,
            "alternatives": [],
        }
    if instrument.get("yahoo_symbol") and instrument.get("status") in {"resolved", "low_confidence"}:
        return {
            "symbol": instrument["yahoo_symbol"],
            "name": instrument.get("resolved_name") or name,
            "status": instrument["status"],
            "confidence": instrument.get("confidence"),
            "alternatives": [],
        }
    return resolve_ticker(symbol, name)
