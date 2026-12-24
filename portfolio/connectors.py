"""Bank API connectors for Crédit Agricole, Revolut and Trade Republic.

The app stays dependency-free: each connector talks over HTTP to the matching
Picsou sidecar (``credit-agricole-auth``, ``revolut-auth`` and ``tr-auth``)
using the shared ``X-Picsou-Sidecar-Key`` header.  Sidecar base URLs and keys
are configured with ``FOLIO_<PROVIDER>_URL`` / ``FOLIO_<PROVIDER>_KEY`` and
fall back to ``FOLIO_SIDECAR_KEY`` or ``APP_SIDECAR_API_KEY``.

Authentication state is kept in the user's local portfolio SQLite database so
a session can be refreshed without asking for credentials again.  Session
state is never echoed by the HTTP API.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import db, importer, market

log = logging.getLogger(__name__)

KEY_HEADER = "X-Picsou-Sidecar-Key"
DEFAULT_TIMEOUT = 30
TR_AUTH_TIMEOUT = 160
TR_EXPORT_TIMEOUT = 110
TR_MAX_DAYS = 1830

PROVIDERS: dict[str, dict[str, Any]] = {
    "credit_agricole": {
        "id": "credit_agricole",
        "name": "Crédit Agricole",
        "description": "Bank accounts, savings and PEA balances through CA-Connect.",
        "kind": "balances",
        "url_env": "FOLIO_CREDIT_AGRICOLE_URL",
        "key_env": "FOLIO_CREDIT_AGRICOLE_KEY",
        "default_url": "http://127.0.0.1:8001",
        "auth": ["customer_id", "keypad", "code"],
        "can_sync": True,
    },
    "revolut": {
        "id": "revolut",
        "name": "Revolut",
        "description": "Remote-browser sign-in followed by a read-only account snapshot.",
        "kind": "remote_browser",
        "url_env": "FOLIO_REVOLUT_URL",
        "key_env": "FOLIO_REVOLUT_KEY",
        "default_url": "http://127.0.0.1:8002",
        "auth": ["remote_browser"],
        "can_sync": False,
    },
    "trade_republic": {
        "id": "trade_republic",
        "name": "Trade Republic",
        "description": "Official transaction CSV export over the TR sidecar session.",
        "kind": "transactions",
        "url_env": "FOLIO_TR_URL",
        "key_env": "FOLIO_TR_KEY",
        "default_url": "http://127.0.0.1:8001",
        "auth": ["phone", "pin", "otp_or_app"],
        "can_sync": True,
    },
}
PROVIDER_ORDER = ("credit_agricole", "revolut", "trade_republic")

_ERROR_MESSAGES = {
    "UPSTREAM_UNAVAILABLE": "The bank or sidecar is temporarily unavailable. Try again.",
    "AUTH_ATTEMPT_EXPIRED": "The login attempt expired. Start again.",
    "INVALID_OTP": "The code was rejected. Check it and try again.",
    "INVALID_CREDENTIALS": "The bank rejected the customer ID, password or keypad code.",
    "INVALID_POSITIONS": "Enter six valid keypad positions.",
    "KEYPAD_EXPIRED": "The keypad expired. Start the connection again.",
    "APP_VALIDATION_CANCELLED": "The app confirmation was cancelled or expired. Start again.",
    "INVALID_DATA": "The bank rejected the submitted data.",
    "INVALID_SESSION_STATE": "The saved bank session is invalid. Reconnect this account.",
    "SESSION_EXPIRED": "The bank session expired. Reconnect this account.",
    "RATE_LIMITED": "The bank rate-limited the request. Wait and try again.",
    "CAPTCHA_BLOCKED": "The bank blocked the login with a captcha.",
    "APP_VALIDATION_TIMEOUT": "The bank app confirmation timed out. Start again.",
    "MFA_TYPE_UNSUPPORTED": "This bank requires an unsupported authentication method.",
    "UPSTREAM_FORMAT_CHANGED": "The bank returned an unexpected response format.",
    "PORTFOLIO_INCOMPLETE": "The bank returned an incomplete account listing.",
    "BROWSER_LAUNCH_FAILED": "The sidecar could not launch the remote browser.",
    "NOT_FOUND": "The remote login session was not found. Start again.",
}


class ConnectorError(RuntimeError):
    """A connector/sidecar failure with an HTTP status and optional error code."""

    def __init__(self, message: str, status: int = 502, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


# ---------------------------------------------------------------------------
# Provider configuration and sidecar HTTP
# ---------------------------------------------------------------------------


def _env_value(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _provider_config(provider: str) -> dict[str, str]:
    meta = _provider(provider)
    base_url = _env_value(meta["url_env"], "FOLIO_SIDECAR_URL") or meta["default_url"]
    key = _env_value(
        meta["key_env"], "FOLIO_SIDECAR_KEY", "APP_SIDECAR_API_KEY",
    )
    return {"base_url": base_url.rstrip("/"), "key": key}


def _provider(provider: str) -> dict[str, Any]:
    key = str(provider or "").strip().lower().replace("-", "_")
    meta = PROVIDERS.get(key)
    if not meta:
        raise ValueError("Unknown bank provider.")
    return meta


def provider_id(provider: str) -> str:
    return str(_provider(provider)["id"])


def list_providers() -> list[dict[str, Any]]:
    out = []
    for key in PROVIDER_ORDER:
        meta = PROVIDERS[key]
        cfg = _provider_config(key)
        out.append({
            **{k: v for k, v in meta.items() if k not in {"url_env", "key_env", "default_url"}},
            "sidecar_url": cfg["base_url"],
            "configured": bool(cfg["base_url"]),
            "key_configured": bool(cfg["key"]),
        })
    return out


def provider_public(provider: str) -> dict[str, Any]:
    meta = _provider(provider)
    cfg = _provider_config(provider)
    return {
        **{k: v for k, v in meta.items() if k not in {"url_env", "key_env", "default_url"}},
        "sidecar_url": cfg["base_url"],
        "configured": bool(cfg["base_url"]),
        "key_configured": bool(cfg["key"]),
    }


def _friendly_error(code: str, fallback: str | None = None) -> str:
    if code in _ERROR_MESSAGES:
        return _ERROR_MESSAGES[code]
    if fallback:
        return fallback
    return "The bank connector returned an error."


def _decode_detail(payload: bytes) -> tuple[str | None, str | None]:
    if not payload:
        return None, None
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        text = payload.decode("utf-8", "replace").strip()
        return None, text[:300] or None
    if isinstance(data, dict):
        detail = data.get("detail", data.get("error"))
        if isinstance(detail, list):
            detail = "Invalid request."
        elif detail is not None and not isinstance(detail, str):
            detail = str(detail)
        message = data.get("message")
        return detail, message if isinstance(message, str) else None
    return None, None


def _request(
    provider: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    raw: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
) -> Any:
    meta = _provider(provider)
    cfg = _provider_config(provider)
    base_url = cfg["base_url"]
    url = base_url + path
    data = None
    headers = {
        "Accept": "*/*" if raw else "application/json",
        "User-Agent": "Folio/1.0",
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if cfg["key"]:
        headers[KEY_HEADER] = cfg["key"]
    request = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        code, message = _decode_detail(body)
        if exc.code == 401 and code == "UNAUTHORIZED":
            raise ConnectorError(
                f"{meta['name']} sidecar rejected the API key. Check its sidecar key configuration.",
                502, code="UNAUTHORIZED",
            ) from None
        if exc.code == 401 and not code:
            raise ConnectorError(
                f"{meta['name']} sidecar rejected the API key. Check its sidecar key configuration.",
                502, code="UNAUTHORIZED",
            ) from None
        if code == "SESSION_EXPIRED":
            raise ConnectorError(_friendly_error(code), 400, code=code) from None
        if exc.code in (400, 401, 408, 409, 410, 422):
            text = _friendly_error(str(code or ""), message)
            if text == "The bank connector returned an error.":
                text = f"{meta['name']}: {message or code or 'invalid request.'}"
            raise ConnectorError(text, 400, code=str(code) if code else None) from None
        if exc.code == 404:
            raise ConnectorError(_friendly_error(str(code or "NOT_FOUND")), 400, code=str(code or "NOT_FOUND")) from None
        if exc.code == 429:
            raise ConnectorError(_friendly_error("RATE_LIMITED"), 502, code="RATE_LIMITED") from None
        raise ConnectorError(
            f"{meta['name']} sidecar returned HTTP {exc.code}"
            + (f" ({code})" if code else "") + ".",
            502, code=str(code) if code else None,
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.warning("%s sidecar request failed: %s", meta["name"], type(exc).__name__)
        raise ConnectorError(
            f"Could not reach the {meta['name']} sidecar at {base_url}.", 502, code="SIDECAR_UNREACHABLE",
        ) from None
    if raw:
        return body
    if not body:
        return {}
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ConnectorError(f"{meta['name']} sidecar returned an invalid JSON response.", 502) from None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_float(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    return result if math.isfinite(result) else 0.0


def _to_eur(amount: float, currency: str) -> float:
    currency = str(currency or "EUR").strip().upper() or "EUR"
    if currency == "EUR":
        return amount
    try:
        rows = db.get_fx().get(currency) or []
    except Exception:  # noqa: BLE001 - FX cache must never block a sync
        rows = []
    if rows:
        today = date.today().isoformat()
        chosen = None
        for row in sorted(rows, key=lambda item: item.get("date") or ""):
            if (row.get("date") or "") <= today:
                chosen = row
        chosen = chosen or rows[-1]
        rate = _as_float(chosen.get("rate"))
        if rate > 0:
            return amount / rate
    return amount


# ---------------------------------------------------------------------------
# Connection/account helpers
# ---------------------------------------------------------------------------


def _clip_label(value: Any, default: str) -> str:
    label = str(value or "").strip()
    return (label or default)[:120]


def _public_account(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "external_id": row.get("external_id"),
        "name": row.get("name") or "Account",
        "kind": row.get("kind") or "",
        "bucket": row.get("bucket") or "CASH",
        "currency": row.get("currency") or "EUR",
        "balance": _as_float(row.get("balance")),
        "balance_eur": _as_float(row.get("balance_eur")),
        "updated_at": row.get("updated_at"),
    }


def public_connection(row: dict[str, Any]) -> dict[str, Any]:
    meta = _provider(row["provider"])
    auth = row.get("auth") if isinstance(row.get("auth"), dict) else {}
    accounts = [_public_account(account) for account in db.list_bank_accounts(row["id"])]
    status = row.get("status") or "pending"
    return {
        "id": int(row["id"]),
        "provider": row["provider"],
        "provider_name": meta["name"],
        "label": row.get("label") or meta["name"],
        "status": status,
        "flow": row.get("flow"),
        "process_id": row.get("process_id"),
        "last_error": row.get("last_error"),
        "last_sync_at": row.get("last_sync_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "accounts": accounts,
        "accounts_count": len(accounts),
        "can_sync": bool(meta.get("can_sync")) and status == "connected",
        "action_required": auth.get("action_required"),
        "listing_complete": auth.get("listing_complete"),
        "remote_status": auth.get("remote_status"),
        "auth_status": auth.get("status"),
    }


def list_connections() -> list[dict[str, Any]]:
    return [public_connection(row) for row in db.list_connections()]


def get_connection_public(connection_id: int) -> dict[str, Any]:
    row = db.get_connection(connection_id)
    if not row:
        raise ValueError("Bank connection not found.")
    return public_connection(row)


def _require_connection(connection_id: int) -> dict[str, Any]:
    row = db.get_connection(connection_id)
    if not row:
        raise ValueError("Bank connection not found.")
    return row


def _mark_expired(connection_id: int, message: str) -> None:
    db.update_connection(
        connection_id, status="expired", last_error=message, process_id=None,
    )


AUTH_TERMINAL_CODES = {
    "AUTH_ATTEMPT_EXPIRED", "KEYPAD_EXPIRED", "APP_VALIDATION_CANCELLED",
    "APP_VALIDATION_TIMEOUT", "CAPTCHA_BLOCKED", "SESSION_EXPIRED",
    "INVALID_SESSION_STATE", "MFA_TYPE_UNSUPPORTED",
}


def _handle_auth_error(connection_id: int, exc: "ConnectorError") -> None:
    """Record a failed login step; terminal errors end the pending connection."""
    row = db.get_connection(connection_id) or {}
    if exc.code in AUTH_TERMINAL_CODES:
        auth = {
            **(row.get("auth") or {}),
            "status": "expired",
            "error_code": exc.code,
        }
        db.update_connection(
            connection_id, status="expired", last_error=str(exc),
            process_id=None, flow=None, auth=auth,
        )
    else:
        db.update_connection(connection_id, last_error=str(exc))


def _normalise_accounts(provider: str, accounts: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in accounts:
        if not isinstance(item, dict):
            continue
        external_id = str(
            item.get("externalId") or item.get("external_id") or item.get("id") or ""
        ).strip()
        if not external_id:
            continue
        key = external_id[:200]
        if key in seen:
            continue
        seen.add(key)
        balance = _as_float(item.get("balance"))
        currency = str(item.get("currency") or "EUR").strip().upper()[:12] or "EUR"
        kind = str(item.get("kind") or item.get("type") or "").strip().upper()[:40]
        bucket = "CASH"
        if provider == "credit_agricole":
            if kind == "PEA":
                bucket = "PEA"
            elif kind == "COMPTE_TITRES":
                bucket = "CTO"
        out.append({
            "external_id": key,
            "name": str(item.get("name") or "Account").strip()[:200] or "Account",
            "kind": kind,
            "bucket": bucket,
            "currency": currency,
            "balance": balance,
            "balance_eur": _to_eur(balance, currency),
            "parent_external_id": str(
                item.get("parentExternalId") or item.get("parent_external_id") or ""
            ).strip()[:200],
        })
    return out


def _store_accounts(connection_id: int, provider: str, accounts: list[Any]) -> int:
    return db.replace_bank_accounts(
        connection_id, _normalise_accounts(provider, accounts),
    )


# ---------------------------------------------------------------------------
# Authentication flows
# ---------------------------------------------------------------------------


def credit_agricole_banks() -> list[dict[str, Any]]:
    response = _request("credit_agricole", "GET", "/banks", timeout=30)
    banks = []
    for item in _as_list(response):
        if not isinstance(item, dict):
            continue
        identifier = str(item.get("identifier") or "").strip()
        structure_id = str(item.get("structureId") or "").strip()
        name = str(item.get("name") or "").strip()
        if identifier and structure_id and name:
            banks.append({"identifier": identifier, "structure_id": structure_id, "name": name})
    return banks


def start_auth(provider: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    key = provider_id(provider)
    if key == "credit_agricole":
        customer_id = str(payload.get("customer_id") or payload.get("customerId") or "").strip()
        structure_id = str(payload.get("structure_id") or payload.get("structureId") or "").strip()
        if not customer_id or not structure_id:
            raise ValueError("Enter your Crédit Agricole customer ID and choose your regional bank.")
        if not re.fullmatch(r"[0-9]{6,16}", customer_id):
            raise ValueError("Crédit Agricole customer ID must be 6 to 16 digits.")
        response = _request("credit_agricole", "POST", "/initiate", {
            "customerId": customer_id,
            "structureId": structure_id,
        }, timeout=80)
        body = _as_dict(response)
        process_id = str(body.get("processId") or "").strip()
        if not process_id:
            raise ConnectorError("Crédit Agricole sidecar did not return a login process.", 502)
        keypad = _as_dict(body.get("keypad"))
        label = _clip_label(payload.get("label"), "Crédit Agricole")
        row = db.create_connection("credit_agricole", label)
        auth = {
            "process_id": process_id,
            "keypad": keypad,
            "status": "keypad",
        }
        row = db.update_connection(
            row["id"], process_id=process_id, flow="keypad", auth=auth,
        ) or row
        return {
            "connection": public_connection(row),
            "process_id": process_id,
            "keypad": keypad,
            "expires_in_seconds": body.get("expiresInSeconds"),
        }

    if key == "trade_republic":
        phone = str(
            payload.get("phone_number") or payload.get("phoneNumber") or payload.get("phone") or ""
        ).strip()
        pin = payload.get("pin")
        if not phone or not isinstance(pin, str) or not pin:
            raise ValueError("Enter your Trade Republic phone number and PIN/password.")
        response = _request("trade_republic", "POST", "/initiate", {
            "phoneNumber": phone,
            "pin": pin,
        }, timeout=50)
        body = _as_dict(response)
        process_id = str(body.get("processId") or "").strip()
        if not process_id:
            raise ConnectorError("Trade Republic sidecar did not return a login process.", 502)
        flow = str(body.get("flow") or "confirmInApp")
        label = _clip_label(payload.get("label"), "Trade Republic")
        row = db.create_connection("trade_republic", label)
        auth = {"process_id": process_id, "flow": flow}
        row = db.update_connection(
            row["id"], process_id=process_id, flow=flow, auth=auth,
        ) or row
        return {
            "connection": public_connection(row),
            "process_id": process_id,
            "flow": flow,
            "countdown_in_seconds": body.get("countdownInSeconds"),
        }

    # The shared sidecar accepts decimal member IDs; SQLite IDs are per portfolio.
    label = _clip_label(payload.get("label"), "Revolut")
    row = db.create_connection("revolut", label)
    connection_id = int(row["id"])
    member_id = str(uuid.uuid4().int)
    profile_key = f"member-{member_id}"
    viewport = payload.get("viewport") if isinstance(payload.get("viewport"), dict) else {}
    width = int(_as_float(viewport.get("width")) or 412)
    height = int(_as_float(viewport.get("height")) or 860)
    row = db.update_connection(connection_id, auth={"member_id": member_id}) or row
    try:
        response = _request("revolut", "POST", "/remote/start", {
            "profileKey": profile_key,
            "viewport": {"width": max(320, min(width, 1920)), "height": max(480, min(height, 1200))},
        })
    except Exception:
        _forget_revolut_remote(row)
        db.delete_connection(connection_id)
        raise
    body = _as_dict(response)
    process_id = str(body.get("processId") or "").strip()
    if not process_id:
        _forget_revolut_remote(row)
        db.delete_connection(connection_id)
        raise ConnectorError("Revolut sidecar did not return a remote login process.", 502)
    auth = {
        "member_id": member_id,
        "process_id": process_id,
        "remote_status": str(body.get("status") or "WAITING_LOGIN"),
    }
    row = db.update_connection(
        connection_id, process_id=process_id, flow="remote", auth=auth,
    ) or row
    return {
        "connection": public_connection(row),
        "process_id": process_id,
        "profile_key": profile_key,
        "remote_status": auth["remote_status"],
    }


def submit_keypad(connection_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    row = _require_connection(connection_id)
    if row["provider"] != "credit_agricole":
        raise ValueError("This connection does not use a keypad.")
    if row.get("status") != "pending" or not row.get("process_id"):
        raise ValueError("This login attempt is no longer waiting for a keypad code.")
    positions = payload.get("positions")
    if not isinstance(positions, list) or len(positions) != 6:
        raise ValueError("Enter the six keypad positions.")
    clean_positions: list[int] = []
    for value in positions:
        if isinstance(value, bool):
            raise ValueError("Keypad positions must be digits from 0 to 9.")
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError("Keypad positions must be digits from 0 to 9.") from None
        if isinstance(value, float) and not value.is_integer():
            raise ValueError("Keypad positions must be digits from 0 to 9.")
        if number < 0 or number > 9:
            raise ValueError("Keypad positions must be digits from 0 to 9.")
        clean_positions.append(number)
    try:
        response = _request("credit_agricole", "POST", "/keypad", {
            "processId": row["process_id"],
            "positions": clean_positions,
        }, timeout=80)
    except ConnectorError as exc:
        _handle_auth_error(connection_id, exc)
        raise
    body = _as_dict(response)
    status = str(body.get("status") or "PENDING")
    auth = {**(row.get("auth") or {}), "status": status}
    row = db.update_connection(connection_id, auth=auth, last_error=None) or row
    return {"connection": public_connection(row), "status": status}


def complete_auth(connection_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    row = _require_connection(connection_id)
    provider = row["provider"]
    if provider == "revolut":
        raise ValueError("Revolut sign-in completes in the remote browser. Check the connection status.")
    if row.get("status") != "pending" or not row.get("process_id"):
        raise ValueError("This login attempt is no longer active.")
    process_id = row["process_id"]
    if provider == "credit_agricole":
        code = payload.get("code")
        body: dict[str, Any] = {"processId": process_id}
        if code is not None and str(code).strip():
            body["code"] = str(code).strip()
        try:
            response = _as_dict(_request(
                "credit_agricole", "POST", "/complete", body, timeout=180,
            ))
        except ConnectorError as exc:
            _handle_auth_error(connection_id, exc)
            raise
        session_state = response.get("sessionState")
        if not isinstance(session_state, str) or not session_state:
            status = str(response.get("status") or "PENDING")
            auth = {**(row.get("auth") or {}), "status": status}
            row = db.update_connection(connection_id, auth=auth, last_error=None) or row
            return {"connection": public_connection(row), "status": status, "completed": False}
        auth = {**(row.get("auth") or {}), "sessionState": session_state}
        row = db.update_connection(
            connection_id, status="connected", process_id=None,
            flow=None, last_error=None, auth=auth,
        ) or row
        try:
            sync = _sync_credit_agricole(row, session_state)
        except ConnectorError as exc:
            current = db.get_connection(connection_id) or {}
            if current.get("status") != "expired":
                db.update_connection(connection_id, last_error=str(exc))
            raise
        return {
            "connection": get_connection_public(connection_id),
            "completed": True,
            "sync": sync,
        }

    # Trade Republic
    tan = payload.get("tan")
    body = {"processId": process_id}
    if tan is not None and str(tan).strip():
        body["tan"] = str(tan).strip()
    try:
        response = _as_dict(_request(
            "trade_republic", "POST", "/complete", body, timeout=TR_AUTH_TIMEOUT,
        ))
    except ConnectorError as exc:
        _handle_auth_error(connection_id, exc)
        raise
    session_state = response.get("sessionState")
    if not isinstance(session_state, str) or not session_state:
        status = str(response.get("status") or "PENDING")
        auth = {**(row.get("auth") or {}), "status": status}
        row = db.update_connection(connection_id, auth=auth, last_error=None) or row
        return {"connection": public_connection(row), "status": status, "completed": False}
    auth = {"sessionState": session_state, "flow": row.get("flow")}
    row = db.update_connection(
        connection_id, status="connected", process_id=None,
        flow=None, last_error=None, auth=auth,
    ) or row
    try:
        sync = _sync_trade_republic(row, session_state)
    except ConnectorError as exc:
        db.update_connection(connection_id, last_error=str(exc))
        raise
    return {
        "connection": get_connection_public(connection_id),
        "completed": True,
        "sync": sync,
    }


def poll_connection(connection_id: int) -> dict[str, Any]:
    row = _require_connection(connection_id)
    if row["provider"] != "revolut":
        return {"connection": public_connection(row)}
    if row.get("status") != "pending" or not row.get("process_id"):
        return {"connection": public_connection(row)}
    process_id = row["process_id"]
    member_id = row["auth"].get("member_id")
    if not member_id:
        raise ValueError("Disconnect this legacy Revolut connection and reconnect it.")
    try:
        response = _as_dict(_request(
            "revolut", "GET", f"/remote/status/{urllib.parse.quote(process_id, safe='')}",
        ))
    except ConnectorError as exc:
        if exc.code in {"NOT_FOUND", "AUTH_ATTEMPT_EXPIRED"}:
            message = _friendly_error("AUTH_ATTEMPT_EXPIRED")
            db.update_connection(
                connection_id, status="error", last_error=message,
                process_id=None, flow=None,
                auth={"member_id": member_id, "remote_status": "FAILED", "error_code": "AUTH_ATTEMPT_EXPIRED"},
            )
            return {
                "connection": get_connection_public(connection_id),
                "remote_status": "FAILED",
                "error": message,
            }
        raise
    remote_status = str(response.get("status") or "WAITING_LOGIN")
    auth = {**(row.get("auth") or {}), "remote_status": remote_status, "process_id": process_id}
    if remote_status == "DONE":
        try:
            snapshot = _as_dict(_request(
                "revolut", "POST", "/sync", {"memberId": member_id}, timeout=60,
            ))
        except ConnectorError as exc:
            if exc.code == "SESSION_EXPIRED":
                message = "The Revolut login snapshot expired before it could be saved. Start again."
                db.update_connection(
                    connection_id, status="error", last_error=message,
                    process_id=None, flow=None, auth={"member_id": member_id, "remote_status": "EXPIRED"},
                )
                return {
                    "connection": get_connection_public(connection_id),
                    "remote_status": "FAILED",
                    "error": message,
                }
            raise
        count = _store_accounts(connection_id, "revolut", _as_list(snapshot.get("accounts")))
        now = db.utcnow()
        db.update_connection(
            connection_id, status="connected", process_id=None, flow=None,
            last_error=None, last_sync_at=now,
            auth={"member_id": member_id, "remote_status": "DONE", "accounts_found": count},
        )
        return {
            "connection": get_connection_public(connection_id),
            "remote_status": "DONE",
            "completed": True,
            "sync": {"accounts_count": count},
        }
    if remote_status in {"FAILED", "CANCELLED"}:
        code = str(response.get("errorCode") or remote_status)
        message = _friendly_error(code, f"Revolut login {remote_status.lower()}.")
        db.update_connection(
            connection_id, status="error", last_error=message,
            process_id=None, flow=None,
            auth={**auth, "remote_status": remote_status, "error_code": code},
        )
        return {
            "connection": get_connection_public(connection_id),
            "remote_status": remote_status,
            "error": message,
        }
    row = db.update_connection(connection_id, auth=auth) or row
    return {
        "connection": public_connection(row),
        "remote_status": remote_status,
    }


def _cleanup_directory() -> Path:
    return db.vault_path(db.DB_PATH).parent / "pending-revolut-deletions"


def _finish_cleanup(marker: Path) -> None:
    member_id = marker.name
    if not re.fullmatch(r"[1-9][0-9]{0,38}", member_id):
        raise ValueError("Invalid Revolut deletion record.")
    _request("revolut", "POST", "/remote/forget", {"profileKey": f"member-{member_id}"}, timeout=10)
    _request("revolut", "DELETE", f"/session/{member_id}", timeout=10)
    marker.unlink(missing_ok=True)


def retry_profile_deletions(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            for marker in _cleanup_directory().glob("[0-9]*"):
                if stop.is_set():
                    return
                try:
                    _finish_cleanup(marker)
                except (ConnectorError, OSError, ValueError):
                    log.warning("A Revolut profile deletion remains pending")
        except (ConnectorError, OSError, ValueError):
            log.warning("Revolut profile cleanup remains pending; retrying later")
        stop.wait(60)


def _forget_revolut_remote(row: dict) -> None:
    """Keep the deletion intent across outages and restarts until confirmed."""
    member_id = row["auth"].get("member_id")
    if not member_id:
        # Old local IDs could refer to another user's profile. Only the operator
        # can attest that the shared profile volume was retired at cutover.
        if os.environ.get("FOLIO_LEGACY_REVOLUT_RETIRED") != "1":
            raise ConnectorError("Administrator must retire the legacy Revolut profile volume before deletion.", 409)
        return
    if not re.fullmatch(r"[1-9][0-9]{0,38}", member_id):
        raise ValueError("Invalid Revolut member ID.")
    directory = _cleanup_directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = directory / member_id
    marker.touch(mode=0o600)
    db.update_connection(row["id"], status="deleting", process_id=None)
    _finish_cleanup(marker)


def forget_portfolio_profiles() -> None:
    for row in db.list_connections():
        if row["provider"] == "revolut":
            _forget_revolut_remote(row)


def cancel_pending(connection_id: int) -> dict[str, Any]:
    row = _require_connection(connection_id)
    if row["provider"] == "revolut":
        if row.get("process_id"):
            try:
                _request(
                    "revolut", "POST",
                    f"/remote/cancel/{urllib.parse.quote(row['process_id'], safe='')}",
                    timeout=10,
                )
            except ConnectorError:
                log.info("Revolut remote cancel request failed; dropping local connection")
        _forget_revolut_remote(row)
    db.delete_connection(connection_id)
    return {"ok": True, "id": int(connection_id)}


def disconnect_connection(connection_id: int) -> dict[str, Any]:
    row = _require_connection(connection_id)
    if row["provider"] == "revolut":
        if row.get("status") == "pending" and row.get("process_id"):
            try:
                _request(
                    "revolut", "POST",
                    f"/remote/cancel/{urllib.parse.quote(row['process_id'], safe='')}",
                    timeout=10,
                )
            except ConnectorError:
                log.info("Revolut remote cancel failed while disconnecting")
        _forget_revolut_remote(row)
    db.delete_connection(connection_id)
    return {"ok": True, "id": int(connection_id)}


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


def _parse_iso_date(value: Any, label: str) -> date:
    raw = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise ValueError(f"{label} must use YYYY-MM-DD format.")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"{label} must use YYYY-MM-DD format.") from None


def _sync_credit_agricole(row: dict[str, Any], session_state: str) -> dict[str, Any]:
    connection_id = int(row["id"])
    try:
        response = _as_dict(_request(
            "credit_agricole", "POST", "/accounts", {"sessionState": session_state}, timeout=95,
        ))
    except ConnectorError as exc:
        if exc.code in {"SESSION_EXPIRED", "INVALID_SESSION_STATE"}:
            _mark_expired(connection_id, str(exc))
        raise
    count = _store_accounts(connection_id, "credit_agricole", _as_list(response.get("accounts")))
    new_state = response.get("sessionState")
    auth = {
        "sessionState": new_state if isinstance(new_state, str) and new_state else session_state,
        "action_required": response.get("actionRequired"),
        "listing_complete": response.get("listingComplete"),
        "unsupported_count": len(_as_list(response.get("unsupported"))),
        "complete_families": _as_list(response.get("completeFamilies")),
    }
    now = db.utcnow()
    db.update_connection(
        connection_id, status="connected", process_id=None, flow=None,
        last_error=None, last_sync_at=now, auth=auth,
    )
    warnings: list[str] = []
    if response.get("actionRequired"):
        warnings.append(
            "Crédit Agricole asks you to finish a first-visit or KYC step on its website. "
            "Balances are shown, but some accounts may be missing until that is done."
        )
    if response.get("listingComplete") is False:
        warnings.append("Some Crédit Agricole account families could not be listed completely.")
    return {
        "accounts_count": count,
        "action_required": response.get("actionRequired"),
        "listing_complete": response.get("listingComplete"),
        "unsupported_count": len(_as_list(response.get("unsupported"))),
        "warnings": warnings,
    }


def _sync_trade_republic(
    row: dict[str, Any],
    session_state: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    connection_id = int(row["id"])
    payload = payload if isinstance(payload, dict) else {}
    today = date.today()
    last_sync = str(row.get("last_sync_at") or "")
    default_from = today - timedelta(days=TR_MAX_DAYS)
    if last_sync:
        try:
            synced_day = date.fromisoformat(last_sync[:10])
            default_from = max(default_from, synced_day - timedelta(days=7))
        except ValueError:
            pass
    raw_from = payload.get("from") or default_from.isoformat()
    raw_to = payload.get("to") or today.isoformat()
    start = _parse_iso_date(raw_from, "from")
    end = _parse_iso_date(raw_to, "to")
    if start > end:
        raise ValueError("from must be before or equal to to.")
    if (end - start).days > TR_MAX_DAYS:
        raise ValueError(f"Trade Republic exports are limited to {TR_MAX_DAYS} days per sync.")
    try:
        raw = _request(
            "trade_republic", "POST", "/transactions", {
                "sessionState": session_state,
                "from": start.isoformat(),
                "to": end.isoformat(),
            },
            raw=True, timeout=TR_EXPORT_TIMEOUT,
        )
    except ConnectorError as exc:
        if exc.code == "SESSION_EXPIRED":
            _mark_expired(connection_id, str(exc))
        raise
    if not isinstance(raw, (bytes, bytearray)):
        raise ConnectorError("Trade Republic sidecar returned an invalid transaction export.", 502)
    text = bytes(raw).decode("utf-8", "replace").lstrip("\ufeff")
    if not text.strip():
        report = {
            "rows_total": 0, "parsed": 0, "imported": 0, "duplicates": 0,
            "errors": [], "error_count": 0, "warnings": [],
        }
    else:
        try:
            report = importer.import_text(
                text,
                filename=f"Trade Republic · {row.get('label') or 'account'} ({start} to {end})"[:200],
                replace=False,
                essentials_only=False,
                connection_id=connection_id,
                source="trade_republic",
            )
        except ValueError as exc:
            raise ConnectorError(
                f"Trade Republic returned an unreadable transaction export: {exc}", 502,
            ) from None
    now = db.utcnow()
    db.update_connection(
        connection_id, status="connected", process_id=None, flow=None,
        last_error=None, last_sync_at=now,
        auth={**(row.get("auth") or {}), "sessionState": session_state},
    )
    if report.get("imported"):
        try:
            market.start_refresh(force=False)
        except Exception:  # noqa: BLE001 - refresh is best-effort
            log.warning("Could not start market refresh after Trade Republic sync", exc_info=True)
    return {
        "rows_total": report.get("rows_total", 0),
        "parsed": report.get("parsed", 0),
        "imported": report.get("imported", 0),
        "duplicates": report.get("duplicates", 0),
        "error_count": report.get("error_count", len(report.get("errors") or [])),
        "warnings": report.get("warnings") or [],
        "from": start.isoformat(),
        "to": end.isoformat(),
    }


def sync_connection(connection_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    row = _require_connection(connection_id)
    provider = row["provider"]
    if row.get("status") != "connected":
        raise ValueError("Connect this bank before syncing it.")
    auth = row.get("auth") or {}
    session_state = auth.get("sessionState") if isinstance(auth, dict) else None
    if provider == "credit_agricole":
        if not isinstance(session_state, str) or not session_state:
            raise ValueError("Reconnect Crédit Agricole to refresh balances.")
        try:
            sync = _sync_credit_agricole(row, session_state)
        except ConnectorError as exc:
            current = db.get_connection(connection_id) or {}
            if current.get("status") != "expired":
                db.update_connection(connection_id, last_error=str(exc))
            raise
        return {"connection": get_connection_public(connection_id), "sync": sync}
    if provider == "trade_republic":
        if not isinstance(session_state, str) or not session_state:
            raise ValueError("Reconnect Trade Republic to refresh transactions.")
        try:
            sync = _sync_trade_republic(row, session_state, payload)
        except ConnectorError as exc:
            current = db.get_connection(connection_id) or {}
            if current.get("status") != "expired":
                db.update_connection(connection_id, last_error=str(exc))
            raise
        return {"connection": get_connection_public(connection_id), "sync": sync}
    raise ValueError("Reconnect Revolut to refresh its balances.")


def remote_ws_target(process_id: str) -> dict[str, Any]:
    """Return the sidecar websocket target for a pending Revolut remote login."""
    process_id = str(process_id or "").strip()
    if not process_id:
        raise ValueError("Remote login session not found.")
    row = next(
        (
            conn for conn in db.list_connections()
            if conn.get("provider") == "revolut" and conn.get("process_id") == process_id
        ),
        None,
    )
    if not row or not row["auth"].get("member_id"):
        raise ValueError("Remote login session not found.")
    cfg = _provider_config("revolut")
    parsed = urllib.parse.urlparse(cfg["base_url"])
    scheme = (parsed.scheme or "http").lower()
    if scheme not in {"http", "https", "ws", "wss"} or not parsed.hostname:
        raise ConnectorError("Revolut sidecar URL is invalid.", 502)
    secure = scheme in {"https", "wss"}
    port = parsed.port or (443 if secure else 80)
    path = parsed.path.rstrip("/") + "/remote/view/" + urllib.parse.quote(process_id, safe="")
    return {
        "host": parsed.hostname,
        "port": port,
        "secure": secure,
        "path": path,
        "headers": {KEY_HEADER: cfg["key"]} if cfg["key"] else {},
    }


# ---------------------------------------------------------------------------
# Portfolio statistics by bank and aggregate
# ---------------------------------------------------------------------------


def _empty_stats() -> dict[str, float]:
    return {"cash": 0.0, "cto": 0.0, "pea": 0.0, "btc": 0.0, "total": 0.0}


def _add_stats(target: dict[str, float], source: dict[str, float]) -> None:
    for key in ("cash", "cto", "pea", "btc"):
        target[key] = target.get(key, 0.0) + float(source.get(key) or 0.0)
    target["total"] = sum(target.get(key, 0.0) for key in ("cash", "cto", "pea", "btc"))


def _stats_from_model(model: dict[str, Any]) -> dict[str, float]:
    if not model or model.get("empty"):
        return _empty_stats()
    total = model["total"]
    pea = model["pea"]
    btc = model["btc"]
    cto = model["cto"]
    value_total = _as_float(total["value"][-1]) if total.get("value") else 0.0
    cash_total = _as_float(total["cash"][-1]) if total.get("cash") else 0.0
    pea_value = _as_float(pea["value"][-1]) if pea.get("value") else 0.0
    pea_cash = _as_float(pea["cash"][-1]) if pea.get("cash") else 0.0
    btc_value = _as_float(btc["value"][-1]) if btc.get("value") else 0.0
    cto_value = _as_float(cto["value"][-1]) if cto.get("value") else 0.0
    cto_cash = _as_float(cto["cash"][-1]) if cto.get("cash") else 0.0
    stats = {
        "cash": cash_total,
        "cto": cto_value - cto_cash,
        "pea": pea_value - pea_cash,
        "btc": btc_value,
    }
    stats["total"] = stats["cash"] + stats["cto"] + stats["pea"] + stats["btc"]
    return stats


def _resolve_mode(ctx: dict[str, Any]) -> str:
    setting = str(ctx.get("settings", {}).get("include_cash", "auto"))
    if setting in {"1", "true", "on", "yes"}:
        return "full"
    if setting in {"0", "false", "off", "no"}:
        return "holdings"
    has_deposits = any(
        (tx.get("type") in importer.EXTERNAL_IN_TYPES
         and float(tx.get("cash_flow") or 0) > 0)
        for tx in ctx.get("txs", [])
    )
    return "full" if has_deposits else "holdings"


def _ledger_stats_for_txs(
    txs: list[dict[str, Any]], ctx: dict[str, Any], mode: str,
) -> dict[str, float]:
    if not txs:
        return _empty_stats()
    # Imported lazily: analytics imports connectors for the Overview overlay.
    from . import analytics

    inception = min(analytics._parse_iso(tx["date"]) for tx in txs)
    end = date.today()

    def external(tx: dict[str, Any]) -> float:
        if mode == "full":
            return float(tx.get("external_flow") or 0)
        return analytics._trade_external(tx)

    total = analytics.simulate(ctx, txs, inception, end, mode, external)
    pea_txs = [tx for tx in txs if (tx.get("account_type") or "") == "PEA"]
    btc_txs = [
        tx for tx in txs
        if (tx.get("symbol") or "").upper() == "BTC"
        or (tx.get("asset_class") or "") == "CRYPTO"
    ]
    pea = analytics.simulate(ctx, pea_txs, inception, end, mode, external)
    btc = analytics.simulate(
        ctx, btc_txs, inception, end, "none", analytics._trade_external,
    )
    value_total = _as_float(total["value"][-1]) if total.get("value") else 0.0
    cash_total = _as_float(total["cash"][-1]) if total.get("cash") else 0.0
    pea_value = _as_float(pea["value"][-1]) if pea.get("value") else 0.0
    pea_cash = _as_float(pea["cash"][-1]) if pea.get("cash") else 0.0
    btc_value = _as_float(btc["value"][-1]) if btc.get("value") else 0.0
    value_cto = value_total - pea_value - btc_value
    cash_cto = cash_total - pea_cash
    stats = {
        "cash": cash_total,
        "cto": value_cto - cash_cto,
        "pea": pea_value - pea_cash,
        "btc": btc_value,
    }
    stats["total"] = value_total
    return stats


def _external_totals(accounts: list[dict[str, Any]] | None = None) -> dict[str, float]:
    rows = accounts if accounts is not None else db.list_bank_accounts()
    known_ids = {
        (account.get("connection_id"), str(account.get("external_id") or ""))
        for account in rows
    }
    stats = _empty_stats()
    for account in rows:
        parent = str(account.get("parent_external_id") or "").strip()
        if parent and (account.get("connection_id"), parent) in known_ids:
            continue
        bucket = str(account.get("bucket") or "CASH").upper()
        amount = _as_float(account.get("balance_eur"))
        if bucket == "CTO":
            stats["cto"] += amount
        elif bucket == "PEA":
            stats["pea"] += amount
        elif bucket == "BTC":
            stats["btc"] += amount
        else:
            stats["cash"] += amount
    stats["total"] = sum(stats[key] for key in ("cash", "cto", "pea", "btc"))
    return stats


def external_totals() -> dict[str, float]:
    return _external_totals()


def overview_account_stats(model: dict[str, Any]) -> dict[str, Any]:
    """Aggregate ledger buckets plus external bank account balances for Overview."""
    ledger = _stats_from_model(model)
    external = _external_totals()
    combined = _empty_stats()
    _add_stats(combined, ledger)
    _add_stats(combined, external)
    connections = db.list_connections()
    pending = [conn for conn in connections if conn.get("status") == "pending"]
    active = [conn for conn in connections if conn.get("status") == "connected"]
    return {
        "cash": combined["cash"],
        "cto": combined["cto"],
        "pea": combined["pea"],
        "btc": combined["btc"],
        "total": combined["total"],
        "ledger": ledger,
        "external": external,
        "external_cash": external["cash"],
        "external_cto": external["cto"],
        "external_pea": external["pea"],
        "external_btc": external["btc"],
        "connected_count": len(active),
        "pending_count": len(pending),
        "has_accounts": bool(accounts_available(connections)),
        "has_external_balances": external["total"] > 0,
    }


def accounts_available(connections: list[dict[str, Any]] | None = None) -> bool:
    if connections is None:
        connections = db.list_connections()
    if any(conn.get("status") == "connected" for conn in connections):
        return True
    return bool(db.list_bank_accounts())


def bank_summary() -> dict[str, Any]:
    """Return totals and per-connection stats for the Accounts page."""
    from . import analytics

    model = analytics.build_model()
    ctx = model.get("ctx") or analytics.load_context()
    mode = model.get("mode") if not model.get("empty") else _resolve_mode(ctx)
    txs = ctx.get("txs") or []
    all_accounts = db.list_bank_accounts()
    accounts_by_connection: dict[int, list[dict[str, Any]]] = {}
    for account in all_accounts:
        accounts_by_connection.setdefault(int(account["connection_id"]), []).append(account)

    connections = db.list_connections()
    result_connections: list[dict[str, Any]] = []
    connected_totals = _empty_stats()
    for row in connections:
        conn_id = int(row["id"])
        conn_txs = [tx for tx in txs if tx.get("connection_id") == conn_id]
        ledger = _ledger_stats_for_txs(conn_txs, ctx, mode)
        external = _external_totals(accounts_by_connection.get(conn_id, []))
        stats = _empty_stats()
        _add_stats(stats, ledger)
        _add_stats(stats, external)
        _add_stats(connected_totals, stats)
        public = public_connection(row)
        public["stats"] = stats
        public["ledger_stats"] = ledger
        public["external_stats"] = external
        public["transaction_count"] = len(conn_txs)
        result_connections.append(public)

    local_txs = [tx for tx in txs if tx.get("connection_id") is None]
    local_stats = _ledger_stats_for_txs(local_txs, ctx, mode)
    all_totals = _empty_stats()
    _add_stats(all_totals, connected_totals)
    _add_stats(all_totals, local_stats)
    return {
        "connections": result_connections,
        "totals": connected_totals,
        "local": {
            "label": "CSV imports & manual entries",
            "transaction_count": len(local_txs),
            "stats": local_stats,
        },
        "all_totals": all_totals,
        "updated_at": db.utcnow(),
    }
