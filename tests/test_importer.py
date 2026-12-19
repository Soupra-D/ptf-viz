"""Tests for CSV parsing, row normalisation and duplicate detection."""

from __future__ import annotations

import unittest

try:
    from .support import ROOT, TempDbTestCase
except ImportError:  # pragma: no cover - when run via "unittest discover -s tests"
    from support import ROOT, TempDbTestCase

from portfolio import db, importer


HEADER = (
    "datetime,date,account_type,category,type,asset_class,name,symbol,shares,"
    "price,amount,fee,tax,currency,original_amount,original_currency,fx_rate,"
    "description,transaction_id,counterparty_name,counterparty_iban,"
    "payment_reference,mcc_code"
)


def csv_text(rows: list[dict], header: str = HEADER, delimiter: str = ",") -> str:
    lines = [header]
    for row in rows:
        lines.append(delimiter.join(str(row.get(col, "")) for col in header.split(",")))
    return "\n".join(lines) + "\n"


class ParseHelpersTest(unittest.TestCase):
    def test_parse_number_formats(self) -> None:
        cases = {
            "1,234.56": 1234.56,
            "1.234,56": 1234.56,
            "1234": 1234.0,
            "(12.5)": -12.5,
            "-42,10": -42.10,
            "1,5": 1.5,
            "abc": None,
            "": None,
            "-": None,
            "nan": None,
            None: None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(importer.parse_number(raw), expected)

    def test_norm_header_handles_aliases_and_bom(self) -> None:
        self.assertEqual(importer.norm_header("\ufeffTransaction Type"), "type")
        self.assertEqual(importer.norm_header("ISIN"), "symbol")
        self.assertEqual(importer.norm_header("  Fees "), "fee")
        self.assertEqual(importer.norm_header("Counterparty IBAN"), "counterparty_iban")

    def test_parse_date_value_formats(self) -> None:
        self.assertEqual(importer.parse_date_value("2024-02-13")[0], "2024-02-13")
        self.assertEqual(importer.parse_date_value("13.02.2024")[0], "2024-02-13")
        self.assertEqual(importer.parse_date_value("13/02/2024")[0], "2024-02-13")
        day, stamp = importer.parse_date_value(
            "", "2024-02-13T10:00:00.000Z"
        )
        self.assertEqual(day, "2024-02-13")
        self.assertEqual(stamp, "2024-02-13 10:00:00")
        with self.assertRaises(ValueError):
            importer.parse_date_value("not-a-date")

    def test_split_and_period_math_helpers(self) -> None:
        from datetime import date
        from portfolio import analytics

        self.assertEqual(analytics.period_start("1M", date(2024, 3, 31), date(2020, 1, 1)), date(2024, 2, 29))
        self.assertEqual(analytics.period_start("1Y", date(2024, 2, 29), date(2020, 1, 1)), date(2023, 2, 28))
        self.assertEqual(analytics.period_start("1W", date(2024, 3, 10), date(2020, 1, 1)), date(2024, 3, 3))
        self.assertEqual(analytics.period_start("YTD", date(2024, 3, 10), date(2020, 1, 1)), date(2024, 1, 1))
        self.assertEqual(analytics.period_start("ALL", date(2024, 3, 10), date(2021, 5, 1)), date(2021, 5, 1))


class NormaliseRowTest(unittest.TestCase):
    def test_buy_normalisation(self) -> None:
        row = importer.normalise_row({
            "date": "2024-03-07", "type": "buy", "account_type": "default",
            "category": "TRADING", "asset_class": "STOCK", "name": "NVIDIA",
            "symbol": "us67066g1040", "shares": "1", "price": "926.69",
            "amount": "-850.56", "fee": "1.00", "tax": "0",
            "currency": "eur", "original_amount": "-926.69",
            "original_currency": "usd", "fx_rate": "1.0895",
            "transaction_id": "T-1", "description": "Buy",
        })
        self.assertEqual(row["type"], "BUY")
        self.assertEqual(row["account_type"], "DEFAULT")
        self.assertEqual(row["symbol"], "US67066G1040")
        self.assertEqual(row["shares"], 1.0)
        self.assertEqual(row["amount"], -850.56)
        self.assertEqual(row["fee"], -1.0)
        self.assertEqual(row["tax"], 0.0)
        self.assertEqual(row["cash_flow"], -851.56)
        self.assertEqual(row["external_flow"], 0.0)
        self.assertEqual(row["dedup_key"], "tid:T-1")
        self.assertEqual(len(row["row_hash"]), 64)

    def test_sell_dividend_deposit_split_and_derived_amount(self) -> None:
        sell = importer.normalise_row({
            "date": "2024-05-16", "type": "SELL", "account_type": "DEFAULT",
            "symbol": "AAPL", "shares": "10", "price": "189.84",
            "amount": "-1747.10", "fee": "-1", "tax": "-2", "currency": "EUR",
        })
        self.assertEqual(sell["amount"], 1747.10)
        self.assertEqual(sell["fee"], -1.0)
        self.assertEqual(sell["tax"], -2.0)
        self.assertEqual(sell["cash_flow"], 1744.10)
        self.assertEqual(sell["external_flow"], 0.0)

        dividend = importer.normalise_row({
            "date": "2024-08-15", "type": "DIVIDEND", "account_type": "DEFAULT",
            "symbol": "AAPL", "amount": "8.49", "tax": "1.27", "currency": "EUR",
        })
        self.assertEqual(dividend["tax"], -1.27)
        self.assertAlmostEqual(dividend["cash_flow"], 7.22, places=9)
        self.assertEqual(dividend["external_flow"], 0.0)

        deposit = importer.normalise_row({
            "date": "2024-01-02", "type": "CUSTOMER_INPAYMENT", "account_type": "DEFAULT",
            "category": "CASH", "amount": "15000", "currency": "EUR",
        })
        self.assertEqual(deposit["external_flow"], 15000.0)
        self.assertEqual(deposit["cash_flow"], 15000.0)
        self.assertEqual(deposit["dedup_key"].startswith("row:"), True)

        split = importer.normalise_row({
            "date": "2024-06-10", "type": "SPLIT", "account_type": "DEFAULT",
            "category": "CORPORATE_ACTION", "symbol": "NVDA", "shares": "10",
            "price": "0", "amount": "500", "fee": "3", "tax": "2",
            "description": "Stock split 10:1",
        })
        self.assertEqual((split["amount"], split["fee"], split["tax"], split["cash_flow"]), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(split["external_flow"], 0.0)

        derived = importer.normalise_row({
            "date": "2024-01-03", "type": "BUY", "symbol": "ACME",
            "shares": "4", "price": "25", "amount": "", "currency": "EUR",
        })
        self.assertEqual(derived["amount"], -100.0)
        self.assertEqual(derived["cash_flow"], -100.0)

        missing_type = {"date": "2024-01-03"}
        with self.assertRaises(ValueError):
            importer.normalise_row(missing_type)


class ParseCsvTest(unittest.TestCase):
    def test_parse_csv_with_preamble_bom_semicolons_and_errors(self) -> None:
        text = (
            "\ufeffTrade Republic export\n"
            "Generated 2024-05-01\n"
            "date;type;account_type;category;name;symbol;shares;price;amount;fee;tax;currency;transaction_id\n"
            "13.02.2024;BUY;DEFAULT;TRADING;Apple;US0378331005;2;150;-300;1;0;EUR;X1\n"
            "not-a-date;BUY;DEFAULT;TRADING;Bad;BAD;1;10;-10;0;0;EUR;X2\n"
            "2024-02-15;;DEFAULT;TRADING;Missing type;BAD2;1;10;-10;0;0;EUR;X3\n"
            "\n"
            "2024-02-16;SELL;DEFAULT;TRADING;Apple;US0378331005;1;160;160;1;0;EUR;X4\n"
        )
        rows, errors, meta = importer.parse_csv(text)
        self.assertEqual(meta["delimiter"], ";")
        self.assertEqual(meta["header_row"], 3)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["date"], "2024-02-13")
        self.assertEqual(rows[1]["type"], "SELL")
        self.assertEqual(len(errors), 2)
        self.assertEqual({e["row"] for e in errors}, {5, 6})
        self.assertIn("date", errors[0]["error"].lower())
        self.assertIn("type", errors[1]["error"].lower())

    def test_missing_header_raises(self) -> None:
        with self.assertRaises(ValueError):
            importer.parse_csv("hello,world\n1,2\n")


class ImportDedupTest(TempDbTestCase):
    def test_import_preview_and_duplicate_detection_by_id_and_hash(self) -> None:
        rows = [
            {"date": "2024-01-02", "type": "CUSTOMER_INPAYMENT", "account_type": "DEFAULT",
             "category": "CASH", "amount": "1000", "currency": "EUR", "transaction_id": "D-1"},
            {"date": "2024-01-03", "type": "BUY", "account_type": "DEFAULT", "category": "TRADING",
             "symbol": "US0378331005", "name": "Apple", "asset_class": "STOCK",
             "shares": "1", "price": "100", "amount": "-100", "fee": "1", "currency": "EUR",
             "transaction_id": "T-1"},
        ]
        text = csv_text(rows)
        preview = importer.preview_import(text)
        self.assertEqual(preview["rows_total"], 2)
        self.assertEqual(preview["imported"], 2)
        self.assertEqual(preview["duplicates"], 0)
        self.assertEqual(preview["error_count"], 0)
        self.assertEqual(db.count_transactions(), 0, "preview must not write to the database")

        report = importer.import_text(text, filename="first.csv")
        self.assertEqual(report["imported"], 2)
        self.assertEqual(db.count_transactions(), 2)
        self.assertEqual(db.get_instruments()["US0378331005"]["name"], "Apple")
        self.assertEqual([b["filename"] for b in db.get_batches()], ["first.csv"])

        # Same CSV again: everything is a duplicate, nothing new is written.
        again = importer.import_text(text, filename="first.csv")
        self.assertEqual(again["imported"], 0)
        self.assertEqual(again["duplicates"], 2)
        self.assertEqual(db.count_transactions(), 2)

        # Same transaction id with a modified amount is still a duplicate.
        modified = [dict(rows[1], amount="-120", price="120")]
        modified_report = importer.import_text(csv_text(modified), filename="modified.csv")
        self.assertEqual(modified_report["imported"], 0)
        self.assertEqual(modified_report["duplicates"], 1)

        # Rows without transaction_id are deduplicated by their content hash.
        no_id = [dict(rows[0], transaction_id="")]
        self.assertEqual(importer.import_text(csv_text(no_id))["imported"], 1, "deposit D-1 has an id, so the id-less copy is new")
        self.assertEqual(importer.import_text(csv_text(no_id))["imported"], 0)
        self.assertEqual(importer.import_text(csv_text(no_id))["duplicates"], 1)

    def test_duplicates_and_warnings_within_one_file(self) -> None:
        rows = [
            {"date": "2024-02-01", "type": "DIVIDEND", "account_type": "DEFAULT",
             "symbol": "AAPL", "amount": "2.00", "currency": "EUR", "transaction_id": "SAME"},
            {"date": "2024-02-01", "type": "DIVIDEND", "account_type": "DEFAULT",
             "symbol": "AAPL", "amount": "2.00", "currency": "EUR", "transaction_id": "SAME"},
            # Same economic row with a different id: imported, but flagged.
            {"date": "2024-02-01", "type": "DIVIDEND", "account_type": "DEFAULT",
             "symbol": "AAPL", "amount": "2.00", "currency": "EUR", "transaction_id": "OTHER"},
        ]
        report = importer.import_text(csv_text(rows), filename="dups.csv")
        self.assertEqual(report["imported"], 2)
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(len(report["duplicate_samples"]), 1)
        self.assertEqual(len(report["warnings"]), 1)
        self.assertEqual(report["warnings"][0]["symbol"], "AAPL")
        self.assertEqual(db.count_transactions(), 2)

    def test_invalid_rows_do_not_block_valid_rows(self) -> None:
        text = HEADER + "\n" + "\n".join([
            "xx,not-a-date,DEFAULT,CASH,CUSTOMER_INPAYMENT,,Deposit,,0,0,100,0,0,EUR,,,,,x,BAD-1,,,",
            "2024-01-01T10:00:00.000Z,2024-01-01,DEFAULT,CASH,CUSTOMER_INPAYMENT,,Deposit,,0,0,100,0,0,EUR,,,,,x,GOOD-1,,,",
        ]) + "\n"
        report = importer.preview_import(text)
        self.assertEqual(report["rows_total"], 2)
        self.assertEqual(report["parsed"], 1)
        self.assertEqual(report["error_count"], 1)
        self.assertEqual(report["errors"][0]["row"], 2)
        imported = importer.import_text(text, filename="mixed.csv")
        self.assertEqual(imported["imported"], 1)
        self.assertEqual(imported["error_count"], 1)
        batch = db.get_batches()[0]
        self.assertEqual((batch["rows_total"], batch["rows_imported"], batch["rows_error"]), (2, 1, 1))

    def test_replace_mode_clears_previous_data(self) -> None:
        first = csv_text([{"date": "2024-01-01", "type": "CUSTOMER_INPAYMENT",
                           "account_type": "DEFAULT", "amount": "100", "transaction_id": "A"}])
        second = csv_text([{"date": "2024-02-01", "type": "CUSTOMER_INPAYMENT",
                            "account_type": "DEFAULT", "amount": "200", "transaction_id": "B"}])
        importer.import_text(first, filename="a.csv")
        self.assertEqual(db.count_transactions(), 1)
        report = importer.import_text(second, filename="b.csv", replace=True)
        self.assertEqual(report["imported"], 1)
        remaining = db.all_transactions()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["transaction_id"], "B")
        # Preview with replace ignores existing keys as well.
        preview = importer.preview_import(first, replace=True)
        self.assertEqual(preview["duplicates"], 0)
        self.assertEqual(preview["imported"], 1)


class DemoCsvTest(TempDbTestCase):
    def test_demo_csv_imports_cleanly_and_is_idempotent(self) -> None:
        path = ROOT / "demo" / "sample_transactions.csv"
        self.assertTrue(path.exists(), "demo CSV should exist")
        text = path.read_text(encoding="utf-8")
        preview = importer.preview_import(text)
        self.assertEqual(preview["error_count"], 0, preview["errors"])
        self.assertEqual(preview["warnings"], [])
        self.assertEqual(preview["rows_total"], preview["parsed"])
        self.assertEqual(preview["imported"], preview["parsed"])
        self.assertGreaterEqual(preview["parsed"], 50)
        self.assertEqual(set(preview["accounts"]), {"DEFAULT", "PEA"})
        symbols = {item["symbol"] for item in preview["instruments"]}
        self.assertIn("BTC", symbols)
        self.assertTrue(any(s.startswith("US") for s in symbols))
        self.assertIn("SPLIT", preview["types"])

        first = importer.import_text(text, filename="sample_transactions.csv")
        self.assertEqual(first["imported"], preview["parsed"])
        self.assertEqual(first["duplicates"], 0)
        second = importer.import_text(text, filename="sample_transactions.csv")
        self.assertEqual(second["imported"], 0)
        self.assertEqual(second["duplicates"], preview["parsed"])
        self.assertEqual(db.count_transactions(), preview["parsed"])


if __name__ == "__main__":
    unittest.main()
