"""Single-queue refresh and in-app daily forecast scheduling."""
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

from PySide6.QtCore import QObject, QTimer, Signal

from pivluma.audit import AuditStore, price_rows
from pivluma.audit_ui import model_identity
from pivluma.daily import DailyStore, expected_close, load_book_inputs
from pivluma.forecast import TRAINING_WINDOW, analyze
from pivluma.headlines import HeadlineFeed
from pivluma.lab import ForecastStore
from pivluma.llama_forecast import forecast_input, forecast_path
from pivluma.local_assets import ready
from pivluma.local_model import LocalModel
from pivluma.market import FX_SYMBOLS, PUBLIC_SYMBOLS, MarketFeed
from pivluma.news import align_scores
from pivluma.research_store import ResearchStore


DEFAULT_SCHEDULE = {"enabled": False, "time": "09:00", "symbols": [], "horizon": 5}
MAX_SCHEDULE_SYMBOLS = 5
MANUAL_LIMIT = 20


def next_occurrence(config, last_day, now):
    if not config["enabled"] or not config["symbols"]:
        return None
    hour, minute = map(int, config["time"].split(":"))
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if last_day == now.date().isoformat():
        at += timedelta(days=1)
    return at


class DailyRunner(QObject):
    updated = Signal()
    status = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.config = DEFAULT_SCHEDULE.copy()
        self.market = MarketFeed(self)
        self.market.history.connect(self.history)
        self.market.history_warning.connect(self.history_failed)
        self.market.status.connect(self.market_status)
        self.headlines = HeadlineFeed(self)
        self.headlines.loaded.connect(self.news_loaded)
        self.headlines.failed.connect(self.news_failed)
        self.model = LocalModel(window.local_model.root, self)
        self.model.completed.connect(self.forecast_ready)
        self.timer = QTimer(self, interval=15000)
        self.timer.timeout.connect(self.tick)
        self.queue = []
        self.job = None
        self.active = ""
        self.stage = ""
        self.details = []
        self.prices = []
        self.message = ""

    @property
    def busy(self):
        return bool(self.stage or self.queue)

    def load(self):
        try:
            with closing(sqlite3.connect(self.window.database)) as connection:
                store = DailyStore(connection)
                store.interrupt()
                self.config = store.setting("schedule", DEFAULT_SCHEDULE)
        except sqlite3.Error:
            return
        self.timer.start()

    def configure(self, config):
        with closing(sqlite3.connect(self.window.database)) as connection:
            DailyStore(connection).set_setting("schedule", config)
        self.config = config
        self.updated.emit()

    def last(self):
        with closing(sqlite3.connect(self.window.database)) as connection:
            return DailyStore(connection).last_job()

    def report(self, message):
        self.message = message
        self.status.emit(message)

    def tick(self):
        if self.busy:
            return
        try:
            last = self.last() if self.config["enabled"] else None
            now = datetime.now()
            when = next_occurrence(self.config, last[0] if last else None, now)
            if when is None or now < when:
                return
            if self.window.llama_pending or self.window.analysis_dialog_open:
                if self.message != "Waiting for foreground analysis to finish":
                    self.report("Waiting for foreground analysis to finish")
                return
            with closing(sqlite3.connect(self.window.database)) as connection:
                self.job = DailyStore(connection).claim(now, self.config["time"])
            if self.job:
                self.horizon = self.config["horizon"]
                self.start(self.config["symbols"])
        except (sqlite3.Error, ValueError):
            self.report("Daily settings unavailable.")

    def refresh(self, symbols):
        if not self.busy and symbols:
            self.job = None
            self.start(symbols[:MANUAL_LIMIT])

    def start(self, symbols):
        self.details = []
        self.queue = list(dict.fromkeys(symbols))
        self.next_symbol()

    def next_symbol(self):
        if not self.queue:
            if self.job is not None:
                try:
                    with closing(sqlite3.connect(self.window.database)) as connection:
                        DailyStore(connection).finish(self.job, self.details)
                    saved = sum(status in {"Local forecast saved", "Statistical forecast saved"} for _, status in self.details)
                    self.window.telegram.send("daily", self.window.text(
                        "Daily analysis finished · {count} forecasts saved", count=saved
                    ))
                except sqlite3.Error:
                    self.report("Daily settings unavailable.")
            self.job = None
            self.active = self.stage = ""
            self.model.stop_engine()
            self.report("Research refresh finished")
            self.updated.emit()
            return
        self.active = self.queue.pop(0)
        self.prices = []
        self.data_reason = ""
        self.source = ""
        self.stage = "history"
        self.report("Refreshing research")
        key = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
        key = key if key and key.isascii() and key.isprintable() and " " not in key else None
        if self.active in PUBLIC_SYMBOLS:
            key = None
        elif not key and self.active not in FX_SYMBOLS:
            self.history_failed("No configured closing-data source")
            return
        self.market.start(self.active, key, history_only=True)

    def market_status(self, message):
        if self.stage == "history" and message == "ECB · Daily reference rates unavailable.":
            self.history_failed("Closing refresh unavailable")

    def history_failed(self, message):
        if self.stage != "history":
            return
        self.data_reason = "No configured closing-data source" if message == "No configured closing-data source" else "Closing refresh unavailable"
        try:
            with closing(sqlite3.connect(self.window.database)) as connection:
                self.prices = load_book_inputs(connection).get(self.active, [])
        except sqlite3.Error:
            self.prices = []
        self.fetch_headlines()

    def history(self, symbol, prices):
        if self.stage != "history" or symbol != self.active:
            return
        today = datetime.now(timezone.utc).date()
        self.prices = [price for price in prices if price.day < today or self.market.provider == "ECB"]
        self.source = self.market.provider
        try:
            with closing(sqlite3.connect(self.window.database)) as connection:
                AuditStore(connection).track(symbol, self.source, self.prices)
                ForecastStore(connection).reconcile(symbol, self.prices)
        except sqlite3.Error:
            self.data_reason = "Analysis records unavailable."
        self.fetch_headlines()

    def fetch_headlines(self):
        self.stage = "news"
        self.headlines.start(self.active)

    def archive_headlines(self, symbol, articles):
        if not self.window.database.is_absolute():
            return
        with closing(sqlite3.connect(self.window.database)) as connection:
            DailyStore(connection).headlines(symbol, articles)

    def news_loaded(self, symbol, articles):
        if self.stage != "news" or symbol != self.active:
            return
        try:
            self.archive_headlines(symbol, articles)
        except sqlite3.Error:
            self.details.append([symbol, "Daily settings unavailable."])
        self.after_news()

    def news_failed(self, _):
        if self.stage == "news":
            self.details.append([self.active, "Headlines could not be refreshed"])
            self.after_news()

    def after_news(self):
        today = datetime.now(timezone.utc).date()
        self.prices = [price for price in self.prices if price.day < today
                       or (not self.data_reason and self.source == "ECB" and price.day == today)]
        if self.data_reason:
            self.details.append([self.active, self.data_reason])
            self.source = "Saved closing history"
        if self.job is None:
            self.complete_symbol("Closing data saved" if self.prices and not self.data_reason else "")
            return
        self.start_forecast()

    def start_forecast(self):
        if self.job is None:
            return
        if self.window.llama_pending or self.window.analysis_dialog_open:
            self.stage = "waiting"
            self.report("Waiting for foreground analysis to finish")
            QTimer.singleShot(15000, self, self.start_forecast)
            return
        today = datetime.now(timezone.utc).date()
        horizon = self.horizon
        if not self.prices or self.prices[-1].day < expected_close(self.active, today):
            self.complete_symbol("Forecast skipped: closing data is stale or missing")
            return
        if len(self.prices) < TRAINING_WINDOW + horizon + 9:
            self.complete_symbol("Forecast skipped: not enough closing observations")
            return
        try:
            with closing(sqlite3.connect(self.window.database)) as connection:
                source, scores = ResearchStore(connection).scores_at(
                    self.active, self.prices[-1].day + timedelta(days=1)
                )
        except sqlite3.Error:
            self.complete_symbol("Analysis records unavailable.")
            return
        self.scores = scores
        self.facts = forecast_input(self.prices, horizon, scores, source)
        self.stage = "forecast"
        self.report("Generating scheduled forecast")
        self.model.root = self.window.local_model.root
        if ready(self.model.root):
            self.model.start_forecast(self.facts)
        else:
            stats = analyze([price.close for price in self.prices], horizon, align_scores(self.prices, scores) if scores else None)
            self.record_forecast("Statistical reference", stats.forecast, None)

    def forecast_ready(self, _, response):
        if self.stage != "forecast":
            return
        facts = self.facts
        try:
            path = forecast_path(response, facts["last_close"], self.horizon,
                                 facts["research_evidence"]["bounded_adjustment_percent"], facts["historical_patterns"])
        except (ValueError, OverflowError):
            self.complete_symbol("llama.cpp forecast unavailable.")
            return
        self.record_forecast("llama.cpp", path, response)

    def record_forecast(self, engine, path, response):
        latest = self.prices[-1]
        horizon = self.horizon
        try:
            with closing(sqlite3.connect(self.window.database)) as connection:
                forecast = ForecastStore(connection)
                forecast.reconcile(self.active, self.prices)
                baseline = analyze([price.close for price in self.prices], horizon,
                                   align_scores(self.prices, self.scores) if self.scores else None)
                calibrated = forecast.calibrate(self.active, latest.day, latest.close, path) if response else [None]*len(path)
                bands = [(band.lower, band.upper) if band else
                         (max(0., value - (base - lower)), value + (upper - base))
                         for value, base, lower, upper, band in zip(path, baseline.forecast, baseline.lower, baseline.upper, calibrated)]
                forecast.save(self.active, latest.day, engine, path, origin_close=latest.close, bands=bands)
                AuditStore(connection).save("llama.cpp forecast" if response else "Statistical forecast", self.active, {
                    "engine": model_identity() if response else {"engine": baseline.model},
                    "facts": self.facts, "horizon": horizon, "response": response,
                    "prices": price_rows(self.prices), "price_source": self.source,
                    "news_scores": {str(day): score for day, score in self.scores.items()}, "scheduled": True,
                }, {"path": list(path)})
        except (sqlite3.Error, ValueError):
            self.complete_symbol("Analysis records unavailable.")
            return
        self.complete_symbol("Local forecast saved" if response else "Statistical forecast saved")

    def complete_symbol(self, message):
        if message:
            self.details.append([self.active, message])
        self.stage = "between"
        self.updated.emit()
        QTimer.singleShot(0, self, self.next_symbol)

    def stop(self):
        self.timer.stop()
        self.queue.clear()
        self.stage = ""
        self.market.stop()
        self.headlines.cancel()
        self.model.stop_engine()
        if self.job is not None:
            try:
                with closing(sqlite3.connect(self.window.database)) as connection:
                    DailyStore(connection).finish(self.job, self.details + [["", "Interrupted by app shutdown"]])
            except sqlite3.Error:
                pass
        self.job = None
