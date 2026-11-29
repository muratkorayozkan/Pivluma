import sqlite3
import unittest
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtWidgets import QApplication

from pivluma.data import Price
from pivluma.desktop import Dashboard
from pivluma.portfolio import Entry, PortfolioError, PortfolioStore, PriceBook, ledger, risk_metrics, scenario, simulate
from pivluma.portfolio_ui import PortfolioDialog


D = Decimal


class PortfolioTests(unittest.TestCase):
    def test_fifo_fees_and_failed_edits_roll_back(self):
        day = date(2026, 1, 1)
        with closing(sqlite3.connect(":memory:")) as connection:
            store = PortfolioStore(connection)
            store.set_base("EUR")
            store.add(Entry(day, "Deposit", price=D(1000)))
            store.add(Entry(day, "Buy", "BTC/USD", "USD", D(2), D(100), D(4), D(".9")))
            store.add(Entry(day, "Buy", "BTC/USD", "USD", D(1), D(130), D(0), D(".9")))
            store.add(Entry(day + timedelta(days=1), "Sell", "BTC/USD", "USD", D(1), D(120), D(2), D(".8")))
            cash, net, positions = ledger(entry for _, entry in store.entries())
            self.assertEqual((cash, net), (D("793.8"), D(1000)))
            self.assertEqual(positions["BTC/USD"].basis, D("208.8"))
            self.assertEqual(positions["BTC/USD"].realized, D("2.6"))
            with self.assertRaises(PortfolioError):
                store.add(Entry(day, "Withdrawal", price=D(999)))
            with self.assertRaises(PortfolioError):
                store.remove(store.entries()[0][0])
            with self.assertRaises(PortfolioError):
                store.set_base("USD")
            self.assertEqual(len(store.entries()), 4)
            self.assertEqual(store.base(), "EUR")

    def test_fx_alignment_never_uses_future_and_expires_after_four_days(self):
        day = date(2026, 1, 1)
        rows = {"A": [Price(day + timedelta(days=1), 100), Price(day + timedelta(days=6), 102)],
                "B": [Price(day + timedelta(days=1), 80), Price(day + timedelta(days=5), 85)],
                "USD/EUR": [Price(day + timedelta(days=2), .8)]}
        book = PriceBook(rows)
        self.assertEqual(book.fx("EUR", "USD", day + timedelta(days=2))[0], D("1.25"))
        self.assertIsNone(book.mark("A", "EUR", "USD", day + timedelta(days=1)))
        self.assertIsNone(book.fx("EUR", "USD", day + timedelta(days=7)))
        self.assertEqual(book.common_marks({"A":"EUR", "B":"USD"}, "USD", day, day + timedelta(days=8)), [])
        changes = scenario({"A":D(100)}, {"A":"EUR"}, {"A":D("-.15")}, {"EUR":D(".05")})
        self.assertEqual(changes["A"], D("-10.75"))

    def test_rebalance_and_hold_use_the_same_dates_and_pay_for_turnover(self):
        marks = [(date(2026, 1, 1), {"A":10, "B":10}),
                 (date(2026, 2, 2), {"A":20, "B":10}),
                 (date(2026, 2, 3), {"A":10, "B":10})]
        rows, first_fee, later_fees = simulate(marks, {"A":.5, "B":.5}, 1000, .01, "Monthly")
        self.assertAlmostEqual(rows[0][1], 1000 / 1.01)
        self.assertAlmostEqual(rows[0][1], rows[0][2])
        self.assertGreater(later_fees, first_fee)
        self.assertAlmostEqual(rows[-1][1], rows[0][1])
        self.assertGreater(rows[-1][2], rows[-1][1])
        self.assertGreater(risk_metrics(marks, {"A":10, "B":10}, 0)[0], 0)


class PortfolioInterfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_journal_risk_scenario_and_backtest_share_portfolio(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "portfolio.sqlite3"
            today = date.today()
            with closing(sqlite3.connect(database)) as connection:
                store = PortfolioStore(connection)
                for symbol, prices in {"BTC/USD": [100, 103, 110], "AAPL": [50, 54, 51]}.items():
                    store.save_history(symbol, "Fixture", [
                        Price(today - timedelta(days=3-i), value) for i, value in enumerate(prices)
                    ])
            window = Dashboard(database)
            dialog = PortfolioDialog(window)
            try:
                dialog.amount.setText("2000")
                dialog.add()
                dialog.kind.setCurrentIndex(2)
                for symbol, price in (("BTC/USD", "100"), ("AAPL", "50")):
                    dialog.symbol.setText(symbol)
                    dialog.quantity.setText("3")
                    dialog.amount.setText(price)
                    dialog.add()
                self.assertEqual(dialog.journal_table.rowCount(), 3)
                self.assertEqual(dialog.positions.rowCount(), 2)
                self.assertEqual(dialog.correlations.rowCount(), 1)
                self.assertEqual(dialog.total, D(2033))
                dialog.price_shocks.setText("BTC/USD=-10")
                dialog.run_scenario()
                self.assertEqual(dialog.stress_table.rowCount(), 2)
                self.assertIn("-33", dialog.stress_status.text())
                dialog.run_backtest()
                self.assertEqual(dialog.backtest_table.rowCount(), 1)
                dialog.advance()
                dialog.advance()
                self.assertEqual(dialog.backtest_table.rowCount(), 3)
                self.assertFalse(dialog.forward.isEnabled())
            finally:
                dialog.close()
                window.close()
