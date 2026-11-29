import sqlite3
import unittest
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtWidgets import QApplication

from pivluma.audit import (
    AuditStore, close_conflicts, inspect_series, portfolio_history, replay_record, tournament_cases, tournament_metrics
)
from pivluma.audit_ui import AuditDialog, changed_fields
from pivluma.data import Price, sample_prices
from pivluma.desktop import Dashboard
from pivluma.portfolio import Entry, PriceBook


class AuditTests(unittest.TestCase):
    def test_calendar_distinguishes_holiday_weekend_and_missing_close(self):
        prices = [Price(date(2026, 7, 1), 100)]
        self.assertEqual(inspect_series(prices, "NYSE", date(2026, 7, 6), 5),
                         [(date(2026, 7, 2), "Missing close"), (date(2026, 7, 3), "Holiday"),
                          (date(2026, 7, 4), "Weekend"), (date(2026, 7, 5), "Weekend"),
                          (date(2026, 7, 6), "Missing close")])
        self.assertEqual(inspect_series(prices, "Calendar unknown", date(2026, 7, 2), 2)[0][1], "Calendar unknown")
        self.assertEqual(close_conflicts([("A", prices), ("B", [Price(prices[0].day, 101)])])[0][0], prices[0].day)

    def test_paired_metrics_exclude_all_models_from_failed_llama_case(self):
        cases = tournament_cases("DEMO", sample_prices(), (1, 5, 10), lambda *_: ("", {}))
        self.assertEqual(len(cases), 12)
        self.assertEqual({row["horizon"] for row in cases}, {1, 5, 10})
        cases[0]["llama"] = cases[0]["actual"]
        matched = next(row for row in tournament_metrics(cases) if row[0] == "DEMO" and row[2] == "All regimes")
        self.assertEqual((matched[3], matched[4]), (1, 0))

    def test_cash_flows_do_not_inflate_return_and_missing_dates_split_segments(self):
        first = date(2026, 1, 1)
        day = lambda offset: first + timedelta(days=offset)
        journal = [Entry(day(0), "Deposit", price=D(1000)),
                   Entry(day(0), "Buy", "A", "USD", D(5), D(100)),
                   Entry(day(1), "Deposit", price=D(500)),
                   Entry(day(2), "Withdrawal", price=D(100))]
        book = PriceBook({"A": [Price(day(0),100), Price(day(1),100), Price(day(2),120), Price(day(8),130)]})
        rows = portfolio_history(journal, book, "USD", day(0), day(8))
        self.assertEqual(rows[1][1:4], (D(1500), D(500), 100.))
        self.assertAlmostEqual(rows[2][3], 1500 / 1400 * 100)
        self.assertEqual(rows[7][5], ["A"])
        self.assertEqual((rows[8][3], rows[8][-1]), (100., 2))

    def test_archive_survives_later_changes_and_replays_portfolio(self):
        inputs = {"base":"USD","assets":{"A":"USD"},"weights":{"A":1.},
                  "series":{"A":[["2026-01-02",10],["2026-01-05",15]]},
                  "start":"2026-01-02","end":"2026-01-06","capital":100.,"fee":0.,"frequency":"Weekly"}
        saved = replay_record("Portfolio backtest", inputs)
        with closing(sqlite3.connect(":memory:")) as connection:
            store = AuditStore(connection)
            key = store.save("Portfolio backtest", "A", inputs, saved)
            inputs["series"]["A"][1][1] = 12
            kind, _, captured, output = store.load(key)
        self.assertEqual(replay_record(kind, captured), output)
        self.assertEqual(output["rows"][-1][1], 150)
        self.assertIn("series.A", changed_fields(inputs, captured))


class AuditInterfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_workspace_record_selection_and_data_health(self):
        with TemporaryDirectory() as temporary:
            database = Path(temporary) / "audit.sqlite3"
            window = Dashboard(database)
            prices = sample_prices()
            window.set_series("Imported CSV", prices, "DEMO")
            with closing(sqlite3.connect(database)) as connection:
                store = AuditStore(connection)
                store.track("DEMO", "Kraken daily history", [Price(price.day,price.close*1.02) for price in prices])
                store.save("Forecast tournament", "DEMO", {"cases": [], "series": {}}, {"metrics":[]})
            dialog = AuditDialog(window)
            try:
                self.assertEqual(dialog.sources.rowCount(), 2)
                self.assertGreater(dialog.changes.rowCount(), 0)
                self.assertTrue(any("Imported CSV" in dialog.changes.item(row,2).text()
                                    for row in range(dialog.changes.rowCount())))
                self.assertEqual(dialog.records.rowCount(), 1)
                dialog.replay()
                self.assertIn("matches", dialog.record_note.text())
            finally:
                dialog.close()
                window.close()
