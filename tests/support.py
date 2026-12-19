"""Shared helpers for the standard-library test-suite.

Run everything with::

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from portfolio import analytics, db, importer, market  # noqa: E402


def reset_caches() -> None:
    analytics._model_cache.clear()
    analytics._benchmark_cache.clear()
    with market._cache_lock:
        market._search_cache.clear()
        market._chart_cache.clear()


def reset_refresh_state() -> None:
    with market._refresh_lock:
        market._refresh_state.update({
            "running": False,
            "started_at": None,
            "finished_at": None,
            "total": 0,
            "done": 0,
            "current": None,
            "errors": [],
            "message": "",
        })


class TempDbTestCase(unittest.TestCase):
    """Base test case with a fresh SQLite database in a temporary folder."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._original_db_path = db.DB_PATH
        db.DB_PATH = Path(self._tmpdir.name) / "test.db"
        reset_caches()
        reset_refresh_state()
        db.init()

    def tearDown(self) -> None:
        db.DB_PATH = self._original_db_path
        reset_caches()
        reset_refresh_state()
        self._tmpdir.cleanup()

    # -- convenience ----------------------------------------------------
    def add_rows(self, rows: list[dict], *, instruments: bool = True) -> int:
        normalised = []
        for raw in rows:
            row = importer.normalise_row(raw)
            if instruments and row["symbol"]:
                db.ensure_instrument(row["symbol"], row["name"], row["asset_class"])
            normalised.append(row)
        imported = db.insert_transactions(normalised)
        db.bump_version()
        return imported

    def add_prices(self, symbol: str, rows: list[tuple[str, float]], currency: str = "EUR") -> None:
        db.upsert_prices(symbol, [
            {"date": day, "close": price, "adj_close": price, "raw_close": price, "currency": currency}
            for day, price in rows
        ])
        db.bump_version()

    def set_instrument(self, symbol: str, yahoo_symbol: str, currency: str = "EUR", name: str = "") -> None:
        db.upsert_instrument(
            symbol, yahoo_symbol=yahoo_symbol, currency=currency,
            status="manual", confidence=1.0, resolved_name=name or yahoo_symbol,
        )
        db.bump_version()

    def seed_market(self, symbol: str, rows: list[tuple[str, float]], currency: str = "EUR") -> None:
        """Set a manual mapping and deterministic prices so tests never need the network."""
        self.set_instrument(symbol, "STUB-" + symbol, currency=currency, name="Stub " + symbol)
        self.add_prices(symbol, rows, currency=currency)
        db.set_meta("last_refresh", db.utcnow())
        db.bump_version()
