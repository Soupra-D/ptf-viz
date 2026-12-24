#!/usr/bin/env python3
"""Folio — a local, dependency-free portfolio comparison dashboard.

Run with::

    python3 app.py

Then open http://127.0.0.1:8000.  Data is stored in ``data/portfolio.db``.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import math
import mimetypes
import os
import select
import socket
import ssl
import sys
import threading
import traceback
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import portfolio
from portfolio import analytics, auth, connectors, db, fundamentals, importer, market

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DEMO_FILE = BASE_DIR / "demo" / "sample_transactions.csv"

SESSION_COOKIE = "folio_session"
PUBLIC_API_GET = {"/api/health", "/api/auth/status"}
PUBLIC_API_POST = {"/api/auth/setup", "/api/auth/login", "/api/auth/logout"}
PUBLIC_STATIC = {"/styles.css", "/account.js"}

log = logging.getLogger("folio")

BENCHMARK_PRESETS = [
    {"name": "Amundi MSCI World (CW8)", "ticker": "CW8:EPA", "yahoo": "CW8.PA"},
    {"name": "iShares Core S&P 500 (CSSPX)", "ticker": "CSSPX:BIT", "yahoo": "CSSPX.MI"},
    {"name": "CAC 40", "ticker": ".FCHI:INDEXEPA", "yahoo": "^FCHI"},
    {"name": "S&P 500", "ticker": ".INX:INDEXSP", "yahoo": "^GSPC"},
    {"name": "Nasdaq 100", "ticker": ".NDX:INDEXNASDAQ", "yahoo": "^NDX"},
    {"name": "EURO STOXX 50", "ticker": ".STOXX50E:INDEXEURO", "yahoo": "^STOXX50E"},
    {"name": "BTC (EUR)", "ticker": "BTC-EUR", "yahoo": "BTC-EUR"},
    {"name": "Gold (EUR)", "ticker": "4GLD:ETR", "yahoo": "4GLD.DE"},
]

SCHEMA_COLUMNS = [
    "datetime", "date", "account_type", "category", "type", "asset_class",
    "name", "symbol", "shares", "price", "amount", "fee", "tax", "currency",
    "original_amount", "original_currency", "fx_rate", "description",
    "transaction_id", "counterparty_name", "counterparty_iban",
    "payment_reference", "mcc_code",
]

VALID_INCLUDE_CASH = {"auto", "1", "0", "on", "off", "true", "false"}


def parse_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def parse_boolean_option(value: Any, name: str, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "on"}:
            return True
        if low in {"false", "0", "no", "off", ""}:
            return False
    raise ValueError(f"{name} must be true or false")


def parse_user_id(body: dict) -> int:
    raw = body.get("user_id", body.get("id"))
    if raw is None or isinstance(raw, bool):
        raise ValueError("Missing user_id.")
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValueError("Invalid user_id.") from None


def parse_other_user_id(body: dict) -> int:
    for key in ("user_id", "friend_id", "target_id", "requester_id", "id"):
        if body.get(key) is not None:
            raw = body.get(key)
            break
    else:
        raise ValueError("Missing user_id.")
    if isinstance(raw, bool):
        raise ValueError("Invalid user_id.")
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValueError("Invalid user_id.") from None


def sanitize(value: Any) -> Any:
    """Make a structure JSON-safe: replace NaN/Inf and dates."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def get_settings() -> dict:
    try:
        risk_free = float(db.get_meta("risk_free", "0") or 0)
    except (TypeError, ValueError):
        risk_free = 0.0
    return {
        "include_cash": db.get_meta("include_cash", "auto"),
        "default_benchmark": db.get_meta("default_benchmark", "CW8.PA"),
        "risk_free": risk_free,
    }


def facets() -> dict:
    with db.db() as conn:
        accounts = [r["account_type"] for r in conn.execute(
            "SELECT DISTINCT account_type FROM transactions WHERE account_type IS NOT NULL ORDER BY 1"
        )]
        types = [r["type"] for r in conn.execute(
            "SELECT DISTINCT type FROM transactions WHERE type IS NOT NULL ORDER BY 1"
        )]
    return {"accounts": accounts, "types": types}


def ensure_trade_fx(body: dict) -> None:
    raw_currency = str(
        body.get('price_currency') or body.get('currency') or ''
    ).strip().upper()
    if raw_currency and raw_currency != 'EUR':
        currency = importer.OVERRIDE_CURRENCY_ALIASES.get(raw_currency)
        if not currency:
            raise ValueError('Price currency must be EUR, USD or JPY.')
        if currency != 'EUR' and not db.get_fx().get(currency):
            trade_day = date.today()
            try:
                trade_day = date.fromisoformat(str(body.get('date') or ''))
            except ValueError:
                pass
            start = trade_day - timedelta(days=7)
            end = min(date.today(), trade_day + timedelta(days=7))
            if end < start:
                end = start
            rates = market.fetch_fx(start, end, {currency})
            if not rates:
                raise ValueError(
                    f'No {currency}/EUR exchange rate available. Try again later.'
                )
            db.upsert_fx(rates)


class RequestTooLarge(ValueError):
    pass


class FolioServer(ThreadingHTTPServer):
    def __init__(self, *args):
        self.slots = threading.BoundedSemaphore(32)
        super().__init__(*args)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class FolioHandler(BaseHTTPRequestHandler):
    timeout = 15
    import_slots = threading.BoundedSemaphore(1)
    login_slots = threading.BoundedSemaphore(2)
    portfolio_locks = tuple(threading.RLock() for _ in range(64))

    def handle_one_request(self):
        # Socket timeouts apply between reads. Also bound the entire input phase.
        def end_input():
            try:
                self.connection.shutdown(socket.SHUT_RD)
            except OSError:
                pass

        self.input_deadline = threading.Timer(120, end_input)
        self.input_deadline.daemon = True
        self.input_deadline.start()
        try:
            super().handle_one_request()
        finally:
            self.input_deadline.cancel()
    server_version = "Folio/1.0"
    protocol_version = "HTTP/1.1"

    # -- infrastructure -------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        cache: str = "no-store",
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        for key, value in extra_headers or []:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(
        self, payload: Any, status: int = 200, extra_headers: list[tuple[str, str]] | None = None
    ) -> None:
        body = json.dumps(sanitize(payload), ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra_headers=extra_headers)

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"error": message}, status)

    def _redirect(
        self, location: str, status: int = 302,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        headers = [("Location", location), *(extra_headers or [])]
        self._send(status, b"", "text/html; charset=utf-8", extra_headers=headers)

    def _cookie_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except CookieError:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _cookie_secure(self) -> bool:
        configured = os.environ.get("FOLIO_COOKIE_SECURE", "").strip().lower()
        if configured in {"1", "true", "yes", "on"}:
            return True
        if configured in {"0", "false", "no", "off"}:
            return False
        forwarded = self.headers.get("X-Forwarded-Proto", "")
        return forwarded.split(",")[0].strip().lower() == "https"

    def _session_cookie_header(self, token: str, max_age: int) -> tuple[str, str]:
        parts = [
            f"{SESSION_COOKIE}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={int(max_age)}",
        ]
        if self._cookie_secure():
            parts.append("Secure")
        return ("Set-Cookie", "; ".join(parts))

    def _clear_cookie_header(self) -> tuple[str, str]:
        parts = [
            f"{SESSION_COOKIE}=",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            "Max-Age=0",
            "Expires=Thu, 01 Jan 1970 00:00:00 GMT",
        ]
        if self._cookie_secure():
            parts.append("Secure")
        return ("Set-Cookie", "; ".join(parts))

    def _require_admin(self) -> None:
        user = getattr(self, "_current_user", None)
        if not user or not user.get("is_admin"):
            raise PermissionError("Administrator access required.")

    def _read_json(self, limit: int) -> dict:
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) > 1:
            raise ValueError("Unsupported request framing.")
        value = lengths[0] if lengths else "0"
        if not value.isascii() or not value.isdecimal() or len(value) > 10:
            raise ValueError("Invalid Content-Length.")
        length = int(value)
        if length > limit:
            raise RequestTooLarge("Request body exceeds the limit for this route.")
        raw = self.rfile.read(length) if length else b""
        if len(raw) != length:
            raise ValueError("Incomplete request body.")
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object.")
        return data

    def _query(self) -> dict[str, str]:
        parsed = urllib.parse.urlparse(self.path)
        values = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        return {k: v[-1] for k, v in values.items()}

    # -- GET ------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        self.input_deadline.cancel()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path.startswith("/api/"):
                if path in PUBLIC_API_GET:
                    self._api_public_get(path)
                    return
                user = auth.identify(self._cookie_token())
                if not user:
                    self._json({"error": "Authentication required."}, 401)
                    return
                if user.get("must_change_password") and path != "/api/account":
                    self._json({"error": "Password change required."}, 403)
                    return
                self._current_user = user
                if (
                    path.startswith("/api/banks/revolut/remote/view/")
                    and (self.headers.get("Upgrade") or "").strip().lower() == "websocket"
                ):
                    process_id = urllib.parse.unquote(path.rsplit("/", 1)[-1])
                    with auth.user_context(user["id"]):
                        target = connectors.remote_ws_target(process_id)
                    self._proxy_websocket(target)
                    return
                with auth.user_context(user["id"]):
                    self._api_get(path, self._query())
                return

            if path in ("/login", "/login.html"):
                user = auth.identify(self._cookie_token())
                if user:
                    target = "/account.html?must_change=1" if user.get("must_change_password") else "/"
                    self._redirect(target)
                    return
                self._serve_static("/login.html")
                return
            if path in PUBLIC_STATIC:
                self._serve_static(path)
                return

            user = auth.identify(self._cookie_token())
            if not user:
                target = path or "/"
                if parsed.query:
                    target += "?" + parsed.query
                self._redirect("/login.html?next=" + urllib.parse.quote(target, safe=""))
                return
            if user.get("must_change_password") and path != "/account.html":
                self._redirect("/account.html?must_change=1")
                return
            self._serve_static(path)
        except PermissionError as exc:
            self._error(str(exc), 403)
        except ValueError as exc:
            self._error(str(exc), 400)
        except fundamentals.ProviderError as exc:
            self._error(str(exc), 502)
        except connectors.ConnectorError as exc:
            self._error(str(exc), getattr(exc, "status", 502))
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            log.error("GET %s failed: %s\n%s", self.path, exc, traceback.format_exc())
            self._error(f"Internal error: {exc}", 500)

    def _proxy_websocket(self, target: dict[str, Any]) -> None:
        """Relay the Revolut sidecar's binary VNC websocket through the app origin."""
        client = self.connection
        upstream: socket.socket | None = None
        try:
            upstream = socket.create_connection(
                (target["host"], int(target["port"])), timeout=15,
            )
            if target.get("secure"):
                context = ssl.create_default_context()
                upstream = context.wrap_socket(
                    upstream, server_hostname=target["host"],
                )
            ws_key = self.headers.get("Sec-WebSocket-Key") or ""
            ws_version = self.headers.get("Sec-WebSocket-Version") or "13"
            ws_protocol = self.headers.get("Sec-WebSocket-Protocol")
            lines = [
                f"GET {target['path']} HTTP/1.1",
                f"Host: {target['host']}:{target['port']}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {ws_key}",
                f"Sec-WebSocket-Version: {ws_version}",
                "User-Agent: Folio/1.0",
            ]
            if ws_protocol:
                lines.append(f"Sec-WebSocket-Protocol: {ws_protocol}")
            for key, value in (target.get("headers") or {}).items():
                lines.append(f"{key}: {value}")
            upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
            upstream.settimeout(15)
            response = b""
            while b"\r\n\r\n" not in response and len(response) < 65536:
                chunk = upstream.recv(4096)
                if not chunk:
                    break
                response += chunk
            status_line = response.split(b"\r\n", 1)[0]
            if b" 101 " not in status_line:
                status = 502
                parts = status_line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    status = int(parts[1]) if int(parts[1]) in (400, 403, 404, 409) else 502
                if not response:
                    self._error("Remote browser is unavailable.", 502)
                else:
                    self._error("Remote browser refused the connection.", status)
                return
            header_end = response.find(b"\r\n\r\n")
            if header_end >= 0:
                client.sendall(response[:header_end + 4])
                if response[header_end + 4:]:
                    client.sendall(response[header_end + 4:])
            else:
                client.sendall(response)
            client.setblocking(True)
            upstream.setblocking(True)
            upstream.settimeout(None)
            self.close_connection = True
            while True:
                readable, _, _ = select.select([client, upstream], [], [], 30)
                if not readable:
                    continue
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    destination = upstream if source is client else client
                    destination.sendall(data)
        except OSError:
            log.info("Remote browser websocket relay ended")
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass

    def _api_public_get(self, path: str) -> None:
        if path == "/api/health":
            self._json({"ok": True, "version": portfolio.__version__, "time": db.utcnow()})
            return
        if path == "/api/auth/status":
            user = auth.identify(self._cookie_token())
            self._json({
                "authenticated": bool(user),
                "setup_required": not auth.has_users(),
                "user": user,
            })
            return
        self._error("Not found", 404)

    def _api_get(self, path: str, query: dict[str, str]) -> None:
        if path == "/api/account":
            self._json(self._current_user)
            return

        if path == "/api/users":
            self._require_admin()
            self._json({"users": auth.list_users()})
            return

        if path == "/api/friends":
            self._json(auth.friends_summary(self._current_user["id"]))
            return

        if path == "/api/friends/compare":
            raw_friend = query.get("friend_id", query.get("user_id", query.get("id")))
            if raw_friend in (None, ""):
                raise ValueError("Missing friend_id.")
            try:
                friend_id = int(raw_friend)
            except (TypeError, ValueError):
                raise ValueError("Invalid friend_id.") from None
            if friend_id == int(self._current_user["id"]):
                raise ValueError("You cannot compare with yourself.")
            friend = auth.get_user(friend_id)
            if not friend or friend.get("disabled"):
                raise ValueError("Unknown user.")
            if not auth.are_friends(int(self._current_user["id"]), friend_id):
                raise PermissionError("You can only compare portfolios with accepted friends.")
            expires_at = auth.compare_access_expiry(
                int(self._current_user["id"]), friend_id
            )
            if not expires_at:
                raise PermissionError(
                    "Comparison access is not active. Request a comparison and wait for it to be accepted."
                )
            period = (query.get("period") or "1Y").upper()
            if period not in analytics.PERIODS:
                raise ValueError(f"Unknown period {period!r}")
            scope = (query.get("scope") or "all").strip()
            friend_scope = (query.get("friend_scope") or "").strip() or None
            own_model = analytics.build_model()
            auth.ensure_portfolio_db(friend_id)
            with auth.user_context(friend_id):
                friend_model = analytics.build_model()
            result = analytics.compare_friend_models(
                own_model, friend_model, period, scope, friend_scope
            )
            result["friend"] = {"id": friend["id"], "name": friend["name"]}
            result["expires_at"] = expires_at
            self._json(result)
            return

        if path == "/api/state":
            stats = db.get_stats()
            self._json({
                "empty": stats["transactions"] == 0,
                "stats": stats,
                "settings": get_settings(),
                "facets": facets(),
                "refreshing": market.get_refresh_status(),
                "stale": market.is_stale(),
                "presets": BENCHMARK_PRESETS,
                "demo_available": DEMO_FILE.exists(),
            })
            return

        if path == "/api/summary":
            market.maybe_start_refresh()
            data = analytics.summary()
            self._json(data)
            return

        if path == "/api/performance":
            period = (query.get("period") or "ALL").upper()
            if period not in analytics.PERIODS:
                raise ValueError(f"Unknown period {period!r}")
            self._json(analytics.performance(period))
            return

        if path == "/api/compare":
            ticker = (query.get("ticker") or "").strip()
            if not ticker:
                raise ValueError("Missing ticker")
            period = (query.get("period") or "1Y").upper()
            if period not in analytics.PERIODS:
                raise ValueError(f"Unknown period {period!r}")
            scope = (query.get("scope") or "all").strip()
            self._json(analytics.compare(ticker, period, scope))
            return

        if path in ("/api/holdings/transactions", "/api/holdings/advanced"):
            bucket = query.get("bucket") or query.get("account") or query.get("scope") or ""
            symbol = query.get("symbol") or query.get("ticker") or ""
            self._json(importer.list_holding_transactions(bucket, symbol))
            return

        if path == "/api/holdings":
            model = analytics.build_model()
            if model.get("empty"):
                self._json({"empty": True, "holdings": []})
                return
            holdings = analytics.holdings_table(model)
            self._json({
                "empty": False,
                "holdings": holdings,
                "cash": model["total"]["cash"][-1] if model["total"]["cash"] else 0.0,
                "invested": model["total"]["invested"][-1] if model["total"]["invested"] else 0.0,
                "realized": sum(model[key]["realized"] for key in ("cto_sim", "pea", "btc")),
                "buckets": {
                    "CTO": model["cto"]["value"][-1] if model["cto"]["value"] else 0.0,
                    "PEA": model["pea"]["value"][-1] if model["pea"]["value"] else 0.0,
                    "BTC": model["btc"]["value"][-1] if model["btc"]["value"] else 0.0,
                },
                "warnings": analytics._warnings(model, holdings),
            })
            return

        if path == "/api/transactions":
            limit = min(max(int(query.get("limit") or 100), 1), 500)
            offset = max(int(query.get("offset") or 0), 0)
            rows, total = db.query_transactions(
                limit=limit, offset=offset,
                account=(query.get("account") or "").strip(),
                type_=(query.get("type") or "").strip(),
                search=(query.get("q") or "").strip(),
            )
            self._json({"rows": rows, "total": total, "limit": limit, "offset": offset})
            return

        if path == "/api/instruments":
            self._json(self._instruments_payload())
            return

        if path == "/api/settings":
            self._json(get_settings())
            return

        if path == "/api/imports":
            self._json({"batches": db.get_batches(30)})
            return

        if path == "/api/refresh/status":
            self._json({"status": market.get_refresh_status(), "stale": market.is_stale(),
                        "stats": db.get_stats()})
            return

        if path == "/api/benchmark/resolve":
            ticker = (query.get("q") or "").strip()
            if not ticker:
                raise ValueError("Missing ticker")
            resolved = market.resolve_ticker(ticker)
            result: dict[str, Any] = {"resolved": resolved, "quote": None, "error": None}
            if resolved.get("symbol"):
                try:
                    result["quote"] = market.latest_quote(resolved["symbol"])
                except Exception as exc:  # noqa: BLE001
                    result["error"] = str(exc)
            self._json(result)
            return

        if path == "/api/export.csv":
            self._export_csv()
            return

        if path == "/api/stock/providers":
            self._json({
                "providers": fundamentals.list_providers(),
                "default": fundamentals.DEFAULT_PROVIDER,
            })
            return

        if path == "/api/stock-analysis":
            ticker = (query.get("ticker") or "").strip()
            if not ticker:
                raise ValueError("Missing ticker")
            provider = (query.get("provider") or fundamentals.DEFAULT_PROVIDER).strip().lower()
            fundamentals.provider_meta(provider)
            refresh = (query.get("refresh") or "").strip().lower() in ("1", "true", "yes")
            key = fundamentals.cache_key(ticker, provider)
            if not refresh:
                cached = db.get_fundamental_cache(provider, key)
                if cached:
                    payload = dict(cached["payload"])
                    payload["cached"] = True
                    payload["updated_at"] = cached["updated_at"]
                    self._json(payload)
                    return
            analysis = fundamentals.lookup(ticker, provider, force=True) if refresh else fundamentals.lookup(ticker, provider)
            stored_at = db.put_fundamental_cache(provider, key, analysis)
            payload = dict(analysis)
            payload["cached"] = False
            payload["updated_at"] = stored_at
            self._json(payload)
            return

        if path == "/api/stock-pe":
            ticker = (query.get("ticker") or "").strip()
            if not ticker:
                raise ValueError("Missing ticker")
            provider = (query.get("provider") or fundamentals.DEFAULT_PROVIDER).strip().lower()
            fundamentals.provider_meta(provider)
            cached = db.get_fundamental_cache(provider, fundamentals.cache_key(ticker, provider))
            if cached:
                self._json(fundamentals.pe_history(ticker, provider, analysis=cached["payload"]))
            else:
                self._json(fundamentals.pe_history(ticker, provider))
            return

        if path == "/api/demo":
            self._json({"available": DEMO_FILE.exists()})
            return

        if path == "/api/banks/providers":
            self._json({"providers": connectors.list_providers()})
            return

        if path == "/api/banks":
            self._json({
                "providers": connectors.list_providers(),
                "connections": connectors.list_connections(),
            })
            return

        if path == "/api/banks/summary":
            self._json(connectors.bank_summary())
            return

        if path == "/api/banks/credit-agricole/banks":
            self._json({"banks": connectors.credit_agricole_banks()})
            return

        if path.startswith("/api/banks/"):
            raw_id = path[len("/api/banks/"):].strip("/")
            if raw_id.isdigit():
                self._json({"connection": connectors.get_connection_public(int(raw_id))})
                return
            self._error("Not found", 404)
            return

        self._error("Not found", 404)

    def _instruments_payload(self) -> dict:
        instruments = db.get_instruments()
        prices = db.get_prices()
        txs = db.all_transactions()
        counts: dict[str, int] = {}
        for tx in txs:
            counts[tx["symbol"]] = counts.get(tx["symbol"], 0) + 1
        rows = []
        for symbol, inst in instruments.items():
            price_rows = prices.get(symbol, [])
            rows.append({
                **inst,
                "transactions": counts.get(symbol, 0),
                "price_count": len(price_rows),
                "price_first": price_rows[0]["date"] if price_rows else None,
                "price_last": price_rows[-1]["date"] if price_rows else None,
                "price_latest": price_rows[-1]["close"] if price_rows else None,
            })
        rows.sort(key=lambda item: (-item["transactions"], item["symbol"]))
        return {"instruments": rows, "refreshing": market.get_refresh_status()}

    # -- POST -----------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        self.close_connection = True  # Rejected or partial bodies must never become another request.
        importing = False
        try:
            if path in PUBLIC_API_POST:
                body = self._read_json(8192)
                self.input_deadline.cancel()
                if path == "/api/auth/logout":
                    self._api_auth_post(path, body)
                elif not self.login_slots.acquire(blocking=False):
                    self._error("Sign-in is busy. Retry shortly.", 429)
                else:
                    try:
                        self._api_auth_post(path, body)
                    finally:
                        self.login_slots.release()
                return
            user = auth.identify(self._cookie_token())
            if not user:
                self._json({"error": "Authentication required."}, 401)
                return
            if user.get("must_change_password") and path != "/api/account/password":
                self._json({"error": "Password change required."}, 403)
                return
            self._current_user = user
            limit = 1024 * 1024
            if path in {"/api/import", "/api/import/preview"}:
                importing = self.import_slots.acquire(blocking=False)
                if not importing:
                    self._error("Another import is running. Retry shortly.", 429)
                    return
                limit = 150 * 1024 * 1024
            body = self._read_json(limit)
            self.input_deadline.cancel()
            lock_id = user["id"]
            if path == "/api/users/delete" and user["is_admin"]:
                lock_id = parse_user_id(body)
            with self.portfolio_locks[lock_id % len(self.portfolio_locks)]:
                if not auth.identify(self._cookie_token()):
                    self._error("Authentication required.", 401)
                    return
                with auth.user_context(user["id"]):
                    self._api_post(path, body)
        except TimeoutError:
            self._error("Request timed out.", 408)
        except RequestTooLarge as exc:
            self._error(str(exc), 413)
        except PermissionError as exc:
            self._error(str(exc), 403)
        except ValueError as exc:
            self._error(str(exc), 400)
        except connectors.ConnectorError as exc:
            self._error(str(exc), getattr(exc, "status", 502))
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            log.error("POST %s failed: %s\n%s", self.path, exc, traceback.format_exc())
            self._error(f"Internal error: {exc}", 500)

        finally:
            if importing:
                self.import_slots.release()

    def _api_auth_post(self, path: str, body: dict) -> None:
        if path == "/api/auth/setup":
            if auth.has_users():
                raise ValueError("Initial setup is already complete.")
            name = str(body.get("name") or "").strip()
            password = body.get("password")
            user = auth.create(name, password, admin=True, only_if_empty=True)
            token = auth.login(name, password)
            if not token:
                raise ValueError("Could not sign in the new account.")
            auth.ensure_portfolio_db(user["id"])
            self._json(
                {"user": auth.identify(token)},
                extra_headers=[self._session_cookie_header(token, auth.session_ttl())],
            )
            return

        if path == "/api/auth/login":
            name = str(body.get("name") or "").strip()
            password = body.get("password")
            token = auth.login(name, password if isinstance(password, str) else "")
            if not token:
                self._json({
                    "error": "Invalid username or password. "
                             f"After {auth.MAX_FAILURES} failed attempts an administrator must unlock the account.",
                }, 401)
                return
            user = auth.identify(token)
            if not user:
                raise ValueError("Could not open the session.")
            auth.ensure_portfolio_db(user["id"])
            self._json(
                {"user": user},
                extra_headers=[self._session_cookie_header(token, auth.session_ttl())],
            )
            return

        if path == "/api/auth/logout":
            auth.logout(self._cookie_token())
            self._json({"ok": True}, extra_headers=[self._clear_cookie_header()])
            return

        self._error("Not found", 404)

    def _api_users_post(self, path: str, body: dict) -> None:
        if path == "/api/users/create":
            name = str(body.get("name") or "").strip()
            password = body.get("password")
            user = auth.create(name, password, admin=parse_flag(body.get("is_admin")))
            auth.ensure_portfolio_db(user["id"])
            self._json({"user": user})
            return

        if path == "/api/users/unlock":
            if body.get("user_id") is not None or body.get("id") is not None:
                user_id = parse_user_id(body)
            else:
                name = str(body.get("name") or "").strip()
                if not name:
                    raise ValueError("Missing user_id or name.")
                target = auth.get_user_by_name(name)
                if not target:
                    raise ValueError("Unknown username.")
                user_id = target["id"]
            self._json({"user": auth.unlock_user(user_id)})
            return

        if path in ("/api/users/disable", "/api/users/enable"):
            user_id = parse_user_id(body)
            user = auth.set_disabled(
                user_id, path.endswith("/disable"), actor_id=self._current_user["id"]
            )
            self._json({"user": user})
            return

        if path == "/api/users/reset-password":
            user_id = parse_user_id(body)
            password = body.get("password")
            if body.get("confirm") is not None and body.get("confirm") != password:
                raise ValueError("Passwords do not match.")
            auth.reset_password(user_id, password)
            self._json({"ok": True})
            return

        if path == "/api/users/delete":
            user_id = parse_user_id(body)
            auth.delete_user(user_id, actor_id=self._current_user["id"])
            auth.remove_portfolio_data(user_id)
            self._json({"ok": True})
            return

        self._error("Not found", 404)

    def _api_banks_post(self, path: str, body: dict) -> None:
        parts = [part for part in path[len("/api/banks/"):].split("/") if part]
        if len(parts) == 3 and parts[1] == "auth" and parts[2] == "start":
            result = connectors.start_auth(parts[0], body)
            self._json(result)
            return
        if not parts or not parts[0].isdigit():
            self._error("Not found", 404)
            return
        connection_id = int(parts[0])
        if len(parts) == 3 and parts[1] == "auth" and parts[2] == "keypad":
            self._json(connectors.submit_keypad(connection_id, body))
            return
        if len(parts) == 3 and parts[1] == "auth" and parts[2] == "complete":
            self._json(connectors.complete_auth(connection_id, body))
            return
        if len(parts) == 2 and parts[1] == "poll":
            self._json(connectors.poll_connection(connection_id))
            return
        if len(parts) == 2 and parts[1] == "sync":
            result = connectors.sync_connection(connection_id, body)
            sync = result.get("sync") or {}
            if sync.get("imported"):
                result["refreshing"] = market.get_refresh_status()
            self._json(result)
            return
        if len(parts) == 2 and parts[1] == "cancel":
            self._json(connectors.cancel_pending(connection_id))
            return
        if len(parts) == 2 and parts[1] == "disconnect":
            self._json(connectors.disconnect_connection(connection_id))
            return
        self._error("Not found", 404)

    def _api_post(self, path: str, body: dict) -> None:
        if path == "/api/account/password":
            current_password = body.get("current_password")
            new_password = body.get("new_password")
            if body.get("confirm") is not None and body.get("confirm") != new_password:
                raise ValueError("New passwords do not match.")
            auth.change_password(
                self._current_user["id"],
                current_password if isinstance(current_password, str) else "",
                new_password,
            )
            self._json({"ok": True}, extra_headers=[self._clear_cookie_header()])
            return

        if path.startswith("/api/users/"):
            self._require_admin()
            self._api_users_post(path, body)
            return

        if path.startswith("/api/friends/"):
            uid = int(self._current_user["id"])
            if path == "/api/friends/compare/request":
                self._json(auth.request_compare(uid, parse_other_user_id(body)))
                return
            if path == "/api/friends/compare/accept":
                if body.get("request_id") is not None and all(
                    body.get(key) is None
                    for key in ("user_id", "friend_id", "target_id", "requester_id", "id")
                ):
                    raw = body.get("request_id")
                    if isinstance(raw, bool):
                        raise ValueError("Invalid request_id.")
                    try:
                        request_id = int(raw)
                    except (TypeError, ValueError):
                        raise ValueError("Invalid request_id.") from None
                    self._json(auth.accept_compare_request(uid, request_id))
                else:
                    self._json(auth.accept_compare(uid, parse_other_user_id(body)))
                return
            if path in ("/api/friends/compare/decline", "/api/friends/compare/reject"):
                self._json(auth.decline_compare(uid, parse_other_user_id(body)))
                return
            if path == "/api/friends/compare/cancel":
                self._json(auth.cancel_compare(uid, parse_other_user_id(body)))
                return
            if path in ("/api/friends/request", "/api/friends/add"):
                target_id = parse_other_user_id(body)
                self._json(auth.request_friend(uid, target_id))
                return
            if path == "/api/friends/accept":
                if body.get("request_id") is not None and all(
                    body.get(key) is None
                    for key in ("user_id", "friend_id", "target_id", "requester_id", "id")
                ):
                    raw = body.get("request_id")
                    if isinstance(raw, bool):
                        raise ValueError("Invalid request_id.")
                    try:
                        request_id = int(raw)
                    except (TypeError, ValueError):
                        raise ValueError("Invalid request_id.") from None
                    self._json(auth.accept_friend_request(uid, request_id))
                else:
                    self._json(auth.accept_friend(uid, parse_other_user_id(body)))
                return
            if path in ("/api/friends/decline", "/api/friends/reject"):
                self._json(auth.decline_friend(uid, parse_other_user_id(body)))
                return
            if path in (
                "/api/friends/remove", "/api/friends/cancel",
                "/api/friends/unfriend", "/api/friends/delete",
            ):
                self._json(auth.remove_friend(uid, parse_other_user_id(body)))
                return
            self._error("Not found", 404)
            return

        if path.startswith("/api/banks/"):
            self._api_banks_post(path, body)
            return

        if path == "/api/import/preview":
            text = str(body.get("csv") or "")
            if not text.strip():
                raise ValueError("The CSV is empty.")
            essentials_raw = body.get("essentials_only", body.get("essential_only"))
            if essentials_raw is None:
                essentials_raw = body.get("essentials")
            essentials_only = parse_boolean_option(essentials_raw, "essentials_only")
            report = importer.preview_import(
                text, replace=bool(body.get("replace")), essentials_only=essentials_only
            )
            self._json(report)
            return

        if path == "/api/import":
            text = str(body.get("csv") or "")
            if not text.strip():
                raise ValueError("The CSV is empty.")
            filename = str(body.get("filename") or "upload.csv")[:200]
            essentials_raw = body.get("essentials_only", body.get("essential_only"))
            if essentials_raw is None:
                essentials_raw = body.get("essentials")
            essentials_only = parse_boolean_option(essentials_raw, "essentials_only")
            report = importer.import_text(
                text, filename=filename, replace=bool(body.get("replace")),
                essentials_only=essentials_only,
            )
            # Kick off a price refresh if new data arrived.
            if report.get("imported"):
                market.start_refresh(force=False)
            self._json({**report, "refreshing": market.get_refresh_status()})
            return

        if path in ("/api/transactions", "/api/transactions/manual"):
            result = importer.create_manual_transaction(body)
            if result.get("imported") and (result.get("transaction") or {}).get("symbol"):
                market.start_refresh(force=False)
            self._json({**result, "refreshing": market.get_refresh_status()})
            return

        if path in (
            "/api/holdings/transactions", "/api/holdings/advanced",
            "/api/holdings/transactions/delete", "/api/holdings/advanced/delete",
            "/api/holdings/transactions/batch",
        ):
            model = analytics.build_model()
            body_bucket = importer.OVERRIDE_BUCKET_ALIASES.get(
                str(body.get('bucket') or '').strip().upper()
            )
            body_symbol = str(body.get('symbol') or '').strip().upper()
            if model['empty'] or not any(
                row['bucket'] == body_bucket and row['symbol'] == body_symbol
                for row in analytics.holdings_table(model)
            ):
                raise ValueError('Holding not found in this portfolio.')
            if path.endswith("/delete"):
                result = importer.delete_holding_transaction(body)
                self._json(result)
                return
            if path.endswith('/batch'):
                changes = body.get('changes')
                if not isinstance(changes, list) or not changes:
                    raise ValueError('No changes to save.')
                for change in changes:
                    if not isinstance(change, dict) or change.get('action') not in ('add', 'update', 'delete'):
                        raise ValueError('Invalid holding change.')
                    if change['action'] != 'delete':
                        ensure_trade_fx(change)
                with db.write_transaction():
                    current = importer.list_holding_transactions(body_bucket, body_symbol)['transactions']
                    if current != body.get('original'):
                        raise ValueError('Holding history changed. Reopen Advanced edit before saving.')
                    batch = db.create_batch('Advanced edit', {'rows_total': len(changes), 'imported': len(changes),
                                                              'changes': changes})
                    seen = set()
                    for change in changes:
                        action = change['action']
                        item = {**change, 'symbol': body_symbol, 'bucket': body_bucket}
                        if action == 'add':
                            if 'id' in item or 'tx_id' in item:
                                raise ValueError('New rows cannot have transaction IDs.')
                        else:
                            row_id = str(item.get('id', ''))
                            if row_id in seen or not any(str(row['id']) == row_id for row in current):
                                raise ValueError('Invalid or repeated transaction ID.')
                            seen.add(row_id)
                        if action == 'delete':
                            importer.delete_holding_transaction(item, batch)
                        else:
                            importer.save_holding_transaction(item, batch)
                self._json({'ok': True, 'batch_id': batch})
                return
            ensure_trade_fx(body)
            result = importer.save_holding_transaction(body)
            self._json(result)
            return

        if path in ("/api/holdings", "/api/holdings/edit"):
            model = analytics.build_model()
            body_bucket = importer.OVERRIDE_BUCKET_ALIASES.get(
                str(body.get('bucket') or '').strip().upper()
            )
            body_symbol = str(body.get('symbol') or '').strip().upper()
            if model['empty'] or not any(
                row['bucket'] == body_bucket and row['symbol'] == body_symbol
                for row in analytics.holdings_table(model)
            ):
                raise ValueError('Holding not found in this portfolio.')
            currency = str(body.get('price_currency', 'EUR')).upper()
            if currency not in {'EUR', 'USD', 'JPY'}:
                raise ValueError('Price currency must be EUR, USD or JPY.')
            if currency != 'EUR' and not model['ctx']['fx'].get(currency):
                today = date.today()
                rates = market.fetch_fx(today - timedelta(days=7), today, {currency})
                if not rates:
                    raise ValueError(f'No {currency}/EUR exchange rate available. Try again later.')
                db.upsert_fx(rates)
            result = importer.save_holding_override(body)
            self._json(result)
            return

        if path == "/api/demo":
            if not DEMO_FILE.exists():
                raise ValueError("Demo file is missing.")
            text = DEMO_FILE.read_text(encoding="utf-8")
            report = importer.import_text(text, filename="demo.csv", replace=bool(body.get("replace")))
            if report.get("imported"):
                market.start_refresh(force=False)
            self._json({**report, "refreshing": market.get_refresh_status()})
            return

        if path == "/api/refresh":
            force = bool(body.get("force", True))
            status = market.start_refresh(force=force)
            self._json({"status": status})
            return

        if path == "/api/settings":
            include_cash = str(body.get("include_cash", get_settings()["include_cash"])).lower()
            if include_cash not in VALID_INCLUDE_CASH:
                raise ValueError("include_cash must be auto, on or off")
            if include_cash == "true":
                include_cash = "on"
            if include_cash == "false":
                include_cash = "off"
            try:
                risk_free = float(body.get("risk_free", get_settings()["risk_free"]))
            except (TypeError, ValueError) as exc:
                raise ValueError("risk_free must be a number") from exc
            if not (-0.5 <= risk_free <= 1.0):
                raise ValueError("risk_free is outside the plausible range")
            default_benchmark = str(body.get("default_benchmark", "")).strip()[:80]
            db.set_meta("include_cash", include_cash)
            db.set_meta("risk_free", str(risk_free))
            db.set_meta("default_benchmark", default_benchmark)
            db.bump_version()
            self._json(get_settings())
            return

        if path.startswith("/api/instruments/"):
            symbol = urllib.parse.unquote(path[len("/api/instruments/"):])
            if not symbol:
                raise ValueError("Missing instrument symbol")
            inst = db.get_instrument(symbol)
            if not inst:
                raise ValueError(f"Unknown instrument {symbol}")
            yahoo_symbol = str(body.get("yahoo_symbol") or "").strip()
            if not yahoo_symbol:
                # Reset to automatic resolution.
                db.upsert_instrument(
                    symbol, yahoo_symbol="", status="pending", confidence=None,
                    alternatives=[], error="", resolved_name="",
                )
                market.start_refresh(force=False)
                self._json({"instrument": db.get_instrument(symbol), "refreshing": market.get_refresh_status()})
                return
            # Validate the ticker before saving it.
            quote = market.latest_quote(yahoo_symbol)
            db.upsert_instrument(
                symbol, yahoo_symbol=yahoo_symbol, status="manual", confidence=1.0,
                resolved_name=quote.get("name") or "", error="",
                alternatives=[], last_fetched=db.utcnow(),
            )
            db.bump_version()
            market.start_refresh(force=False)
            self._json({
                "instrument": db.get_instrument(symbol),
                "quote": quote,
                "refreshing": market.get_refresh_status(),
            })
            return

        if path == "/api/data/delete":
            if str(body.get("confirm") or "") != "DELETE":
                raise ValueError("Send confirm: DELETE to erase all data.")
            db.delete_all_data()
            self._json({"ok": True})
            return

        if path == "/api/benchmark/test":
            ticker = str(body.get("ticker") or "").strip()
            if not ticker:
                raise ValueError("Missing ticker")
            resolved = market.resolve_ticker(ticker)
            result: dict[str, Any] = {"resolved": resolved, "quote": None, "error": None}
            if resolved.get("symbol"):
                try:
                    result["quote"] = market.latest_quote(resolved["symbol"])
                except Exception as exc:  # noqa: BLE001
                    result["error"] = str(exc)
            self._json(result)
            return

        self._error("Not found", 404)

    # -- static ---------------------------------------------------------

    def _serve_static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        elif path in ("/stock", "/stock/"):
            path = "/stock.html"
        elif path in ("/account", "/account/"):
            path = "/account.html"
        relative = urllib.parse.unquote(path).lstrip("/")
        candidate = (STATIC_DIR / relative).resolve()
        try:
            candidate.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._error("Forbidden", 403)
            return
        if candidate.is_dir():
            candidate = candidate / "index.html"
        if not candidate.is_file():
            # SPA-ish fallback for unknown non-file paths.
            if "." not in Path(relative).name:
                candidate = STATIC_DIR / "index.html"
            else:
                self._error("Not found", 404)
                return
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if candidate.suffix == ".js":
            content_type = "application/javascript; charset=utf-8"
        elif candidate.suffix == ".css":
            content_type = "text/css; charset=utf-8"
        elif candidate.suffix == ".html":
            content_type = "text/html; charset=utf-8"
        cache = "public, max-age=31536000, immutable" if "/vendor/" in str(candidate) else "no-cache"
        self._send(200, candidate.read_bytes(), content_type, cache)

    # -- export ---------------------------------------------------------

    def _export_csv(self) -> None:
        rows = db.all_transactions()
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(SCHEMA_COLUMNS)
        for row in rows:
            writer.writerow(["" if row.get(col) is None else row.get(col) for col in SCHEMA_COLUMNS])
        body = buffer.getvalue().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="portfolio-transactions.csv"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def run(host: str = "127.0.0.1", port: int = 8000) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.umask(0o077)
    db.init()
    auth.init()
    for path in db.DB_PATH.with_name("users").glob("user-*.db"):
        with db.using_path(path):
            db.init()
    try:
        bootstrap_user = auth.bootstrap_admin_from_env()
    except ValueError as exc:
        log.error("Cannot bootstrap administrator from environment: %s", exc)
        raise SystemExit(1) from None
    if bootstrap_user:
        log.warning(
            "Created initial administrator %r from FOLIO_ADMIN_PASSWORD; "
            "the password must be changed on first sign-in.",
            bootstrap_user["name"],
        )
    elif os.environ.get("FOLIO_ADMIN_PASSWORD"):
        log.warning(
            "FOLIO_ADMIN_PASSWORD is set but accounts already exist; ignoring it. "
            "Use the Account page or auth.reset_password to change passwords."
        )
    market.maybe_start_refresh()
    server = FolioServer((host, port), FolioHandler)
    stop_cleanup = threading.Event()
    threading.Thread(target=connectors.retry_profile_deletions, args=(stop_cleanup,), daemon=True).start()
    server.daemon_threads = True
    url = f"http://{host}:{port}"
    print(f"\n  Folio is running at {url}\n  Press Ctrl+C to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping…")
    finally:
        stop_cleanup.set()
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Folio portfolio dashboard")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    try:
        run(args.host, args.port)
    except OSError as exc:
        print(f"Could not start server: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
