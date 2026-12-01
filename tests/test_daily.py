import sqlite3
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import load_workbook
from PySide6.QtWidgets import QApplication

from pivluma.audit import AuditStore, replay_record
from pivluma.daily import DailyStore, attribution, matches, scan_rows
from pivluma.daily_runner import next_occurrence
from pivluma.daily_ui import DailyDialog
from pivluma.data import Price, sample_prices
from pivluma.desktop import Dashboard
from pivluma.export import write_attribution
from pivluma.headlines import Article
from pivluma.lab import ForecastStore
from pivluma.portfolio import Entry, PriceBook


class DailyTests(unittest.TestCase):
    def test_one_claim_per_windows_date_and_catchup(self):
        now = datetime(2026, 11, 29, 15, 30)
        config = {"enabled":True,"time":"09:00","symbols":["BTC/USD"]}
        with closing(sqlite3.connect(":memory:")) as connection:
            store = DailyStore(connection)
            self.assertLess(next_occurrence(config, None, now), now)
            self.assertEqual(store.claim(now, "09:00"), "2026-11-29")
            self.assertIsNone(store.claim(now, "09:00"))
            self.assertEqual(next_occurrence(config, "2026-11-29", now), datetime(2026,11,30,9))
            store.interrupt()
            self.assertIsNotNone(store.last_job()[3])

    def test_review_snapshot_suppresses_old_outcomes_but_reports_new_same_day(self):
        today = date.today()
        start, middle = today-timedelta(days=2), today-timedelta(days=1)
        review = datetime.combine(middle, datetime.min.time(), timezone.utc).isoformat()
        with closing(sqlite3.connect(":memory:")) as connection:
            daily = DailyStore(connection)
            audit = AuditStore(connection)
            forecast = ForecastStore(connection)
            audit.track("DEMO", "Imported CSV", [Price(start, 100), Price(middle, 120)])
            forecast.save("DEMO", start, "llama.cpp", [102], bands=[(100,110)])
            now = datetime.now(timezone.utc)
            daily.headlines("DEMO", [Article("Headline", "https://example.com/x", "example.com", now)])
            fresh = scan_rows(connection, ["DEMO"], review, today)[0]
            self.assertEqual((fresh.completed, fresh.breaches, len(fresh.titles)), (1, 1, 1))
            self.assertTrue(matches(fresh, {"move":.10,"volatility":0,"news":True,"breach":True,"missing":False}))
            snapshot = {"DEMO":{"close":120, "complete":fresh.completed_ids, "breaches":fresh.breach_ids}}
            audit.track("DEMO", "Imported CSV", [Price(start, 100), Price(middle, 122)])
            forecast.save("DEMO", start, "llama.cpp", [104], bands=[(102,105)])
            updated = scan_rows(connection, ["DEMO"], review, today, snapshot)[0]
            self.assertEqual((updated.completed, updated.breaches), (1, 1))
            self.assertAlmostEqual(updated.review_move, 122/120-1)

    def test_older_close_does_not_replace_review_baseline(self):
        today = date.today()
        previous = today - timedelta(days=1)
        older = previous - timedelta(days=1)
        stamp = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(":memory:")) as connection:
            store = DailyStore(connection)
            audit = AuditStore(connection)
            store.review(stamp, {"BTC/USD": {"date": str(previous), "close": 120}})
            audit.track("BTC/USD", "Kraken", [Price(older, 100)])
            snapshot = store.setting("review_snapshot", {})
            row = scan_rows(connection, ["BTC/USD"], stamp, today, snapshot)[0]
            self.assertTrue(row.missing)
            self.assertIsNone(row.review_move)
            store.review(stamp, {"BTC/USD": {"date": str(older), "close": 100}})
            self.assertEqual(store.setting("review_snapshot", {})["BTC/USD"], snapshot["BTC/USD"])
            audit.track("BTC/USD", "Kraken", [Price(previous, 121)])
            row = scan_rows(connection, ["BTC/USD"], stamp, today, snapshot)[0]
            self.assertAlmostEqual(row.review_move, 121 / 120 - 1)

    def test_attribution_reconciles_and_exports_numeric_xlsx(self):
        start, end = date(2026,11,24), date(2026,11,26)
        journal = [
            Entry(start,"Deposit",price=D(1000)),
            Entry(start,"Buy","A","EUR",D(2),D(100),fx=D("1.1")),
            Entry(end,"Deposit",price=D(500)),
            Entry(end,"Buy","A","EUR",D(1),D(105),D(2),D("1.15")),
            Entry(end,"Sell","A","EUR",D(1),D(108),D(1),D("1.14")),
            Entry(end,"Withdrawal",price=D(50)),
        ]
        book = PriceBook({"A":[Price(start,100),Price(end,110)],"EUR/USD":[Price(start,1.1),Price(end,1.2)]})
        opening, closing_value, rows, missing = attribution(journal, book, "USD",start,end)
        self.assertEqual(missing, [])
        self.assertEqual(sum(row.net for row in rows), closing_value-opening)
        asset = next(row for row in rows if row.symbol=="A")
        self.assertEqual((asset.price,asset.fx,asset.fees), (D(22),D(22),D("-3.44")))
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"test.xlsx"
            write_attribution(path,start,end,"USD",opening,closing_value,rows,lambda s:s)
            workbook = load_workbook(path, data_only=True)
            try:
                sheet = workbook.active
                self.assertEqual(sheet["B2"].value,"USD")
                self.assertAlmostEqual(sum(cell[0].value for cell in sheet["G7:G8"]),sheet["B4"].value)
            finally:
                workbook.close()
        self.assertEqual(attribution(journal, PriceBook({}),"USD",start,end)[3],["A"])


class DailyInterfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_scheduled_statistical_forecast_can_be_replayed(self):
        with TemporaryDirectory() as tmp:
            db=Path(tmp)/"test.sqlite3"
            window=Dashboard(db)
            today=date.today()
            prices=[Price(today-timedelta(days=120-i),p.close) for i,p in enumerate(sample_prices())]
            with closing(sqlite3.connect(db)) as connection:
                AuditStore(connection).track("BTC/USD","Imported CSV",prices)
            window.watchlist=["BTC/USD"]
            dialog=DailyDialog(window)
            runner=window.daily_runner
            try:
                self.assertEqual(dialog.scan_table.rowCount(),1)
                runner.configure({"enabled":True,"time":"00:00","symbols":["BTC/USD"],"horizon":5})
                with patch.object(runner.market,"start",side_effect=lambda symbol,*a,**kw:runner.history(symbol,prices)):
                    with patch.object(runner.headlines,"start",side_effect=runner.news_failed):
                        runner.tick()
                self.app.processEvents()
                self.assertFalse(runner.busy)
                with closing(sqlite3.connect(db)) as connection:
                    audit=AuditStore(connection)
                    key=audit.records()[0][0]
                    kind,_,inputs,outputs=audit.load(key)
                    self.assertEqual(kind,"Statistical forecast")
                    self.assertEqual(replay_record(kind, inputs), outputs)
                    self.assertIsNotNone(DailyStore(connection).last_job()[3])
                self.assertGreater(dialog.run_table.rowCount(),0)
            finally:
                dialog.close()
                window.close()
