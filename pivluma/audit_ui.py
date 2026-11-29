"""Data health, forecast tournament, reproducibility and portfolio timeline."""
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QDate, QTimer, Qt
from PySide6.QtWidgets import (
    QComboBox, QDateEdit, QDialog, QDialogButtonBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPushButton, QTabWidget, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from pivluma import __version__
from pivluma.audit import (
    HORIZONS, AuditStore, close_conflicts, inspect_series, portfolio_history, price_rows,
    replay_record, source_name, tournament_cases, tournament_metrics,
)
from pivluma.chart import PriceChart
from pivluma.data import PriceStore
from pivluma.llama_forecast import forecast_path
from pivluma.local_assets import MODEL, RUNTIME, ready
from pivluma.local_model import LocalModel
from pivluma.market import PUBLIC_SYMBOLS
from pivluma.portfolio import CURRENCIES, PortfolioStore, PriceBook
from pivluma.research_store import ResearchStore


def model_identity():
    return {"app": __version__, "runtime": Path(RUNTIME[0]).parent.name,
            "runtime_archive_sha256": RUNTIME[2], "model_sha256": MODEL[2]}


class AuditDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.window, self.text = window, window.text
        self.database = window.database
        self.setWindowTitle(self.text("Analysis and data center"))
        self.resize(1060, 740)
        self.jobs = []
        self.active = None
        self.mode = None
        self.saved = []
        self.model = LocalModel(window.local_model.root, self)
        self.model.completed.connect(self.receive_model)
        root = QVBoxLayout(self)
        tabs = QTabWidget()
        root.addWidget(tabs)

        health = self.page(tabs, "Data health")
        bar = QHBoxLayout()
        health.addLayout(bar)
        self.health_symbol = QComboBox()
        self.calendar = QComboBox()
        for key in ("Calendar unknown", "24/7", "NYSE"):
            self.calendar.addItem(self.text(key), key)
        bar.addWidget(self.health_symbol, 1)
        bar.addWidget(self.calendar)
        self.health_note = self.note(health)
        self.sources = self.table(health, ("Source", "Last saved (local time)", "Last close", "Use"))
        self.changes = self.table(health, ("Date", "Check", "Details"))
        for column in (0, 1):
            self.changes.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.health_symbol.currentTextChanged.connect(self.change_health)
        self.calendar.currentIndexChanged.connect(self.display_health)

        tournament = self.page(tabs, "Forecast tournament")
        self.tournament_note = self.note(tournament)
        self.tournament_note.setText(self.text("Compare the models on matching origins. Errors are normalized by the origin close."))
        row = QHBoxLayout()
        tournament.addLayout(row)
        available = window.series_symbol or ""
        self.tournament_symbols = QLineEdit(available)
        self.tournament_symbols.setPlaceholderText(self.text("One or two symbols separated by spaces"))
        row.addWidget(self.tournament_symbols, 1)
        self.tournament_button = self.button(row, "Run forecast tournament", self.start_tournament)
        self.stop_tournament = self.button(row, "Stop tournament", self.stop_cases)
        self.stop_tournament.setEnabled(False)
        self.metrics = self.table(tournament, ("Symbol", "Steps", "Market regime", "Samples", "llama.cpp MAE", "Statistical MAE", "Flat-price MAE"))

        records = self.page(tabs, "Analysis records")
        self.records = self.table(records, ("ID", "Saved time", "Analysis", "Details"))
        self.records.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.records.itemSelectionChanged.connect(self.show_record)
        actions = QHBoxLayout()
        records.addLayout(actions)
        self.replay_button = self.button(actions, "Replay saved analysis", self.replay)
        self.rerun_button = self.button(actions, "Run model again with saved inputs", self.rerun)
        self.button(actions, "Compare two records", self.compare)
        self.record_note = self.note(records)
        self.record_details = QTextEdit()
        self.record_details.setReadOnly(True)
        records.addWidget(self.record_details, 2)

        history = self.page(tabs, "Portfolio history")
        info = self.note(history)
        info.setText(self.text("Cash flows are applied at the start of the day. Data gaps start a new return segment."))
        row = QHBoxLayout()
        history.addLayout(row)
        self.start = self.date_field(row, "Start date", QDate.currentDate().addMonths(-6))
        self.end = self.date_field(row, "End date", QDate.currentDate())
        self.benchmark = QLineEdit()
        self.benchmark.setPlaceholderText(self.text("Optional benchmark symbol"))
        row.addWidget(self.benchmark)
        self.benchmark_currency = QComboBox()
        self.benchmark_currency.addItems(CURRENCIES)
        row.addWidget(self.benchmark_currency)
        self.button(row, "Calculate portfolio history", self.calculate_history)
        self.history_note = self.note(history)
        views = QHBoxLayout()
        history.addLayout(views)
        self.history_view = QComboBox()
        for mode in ("Market value", "Return index"):
            self.history_view.addItem(self.text(mode), mode)
        self.history_view.currentIndexChanged.connect(self.render_history)
        views.addWidget(self.history_view)
        views.addStretch()
        self.history_rows = []
        self.history_benchmark = ""
        self.chart = PriceChart()
        self.chart.colors = window.chart.colors
        self.chart.language = window.language
        self.chart.history_limit = 0
        self.chart.setMinimumHeight(180)
        history.addWidget(self.chart, 2)
        self.timeline = self.table(history, ("Date", "Market value", "External cash flow", "Return index", "Benchmark index", "Segment", "Missing data"))

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.button(QDialogButtonBox.StandardButton.Close).setText(self.text("Close"))
        close.rejected.connect(self.reject)
        root.addWidget(close)
        self.refresh_data()
        self.refresh_records()

    def page(self, tabs, title):
        page = QWidget()
        tabs.addTab(page, self.text(title))
        return QVBoxLayout(page)

    def note(self, layout):
        label = QLabel()
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(label)
        return label

    def date_field(self, row, name, value):
        label = QLabel(self.text(name))
        row.addWidget(label)
        edit = QDateEdit(value)
        edit.setCalendarPopup(True)
        edit.setMaximumDate(QDate.currentDate())
        edit.setDisplayFormat("yyyy-MM-dd")
        label.setBuddy(edit)
        row.addWidget(edit)
        return edit

    def button(self, layout, name, slot):
        button = QPushButton(self.text(name))
        button.clicked.connect(slot)
        layout.addWidget(button)
        return button

    def table(self, layout, headers):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels([self.text(header) for header in headers])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.verticalHeader().hide()
        layout.addWidget(table, 1)
        return table

    @staticmethod
    def fill(table, rows):
        table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                content = QTableWidgetItem(str(value) if value is not None else "—")
                content.setToolTip(content.text())
                table.setItem(row, column, content)

    def refresh_data(self):
        sources = {}
        try:
            with closing(sqlite3.connect(self.database)) as conn:
                for symbol, source, stamp, prices in AuditStore(conn).series():
                    sources.setdefault(symbol, {})[source] = stamp, prices
                portfolio = PortfolioStore(conn)
                self.base = portfolio.base()
                self.portfolio_entries = [entry for _, entry in portfolio.entries()]
                for symbol, (source, prices) in portfolio.histories().items():
                    sources.setdefault(symbol, {}).setdefault(source, ("—", prices))
                imported = PriceStore(conn)
                for symbol in imported.symbols():
                    sources.setdefault(symbol, {}).setdefault("Imported CSV", ("—", imported.load(symbol)))
        except (sqlite3.Error, ValueError):
            self.health_note.setText(self.text("Analysis records unavailable."))
            self.base, self.portfolio_entries = "USD", []
        symbol = self.window.series_symbol
        if symbol and self.window.prices:
            sources.setdefault(symbol, {}).setdefault(source_name(self.window.series_source), ("—", self.window.prices))
        self.data = sources
        self.histories, self.used_sources = {}, {}
        for symbol, versions in sources.items():
            combined, used = {}, {}
            precedence = sorted(versions, key=lambda name: (name == "Imported CSV", versions[name][0] if versions[name][0] != "—" else ""))
            for source in precedence:
                combined.update((item.day, item) for item in versions[source][1])
                used.update((item.day, source) for item in versions[source][1])
            self.used_sources[symbol] = used
            self.histories[symbol] = sorted(combined.values(), key=lambda item: item.day)
        self.health_symbol.addItems(sorted(sources))
        if self.window.series_symbol in sources:
            self.health_symbol.setCurrentText(self.window.series_symbol)
        self.change_health()
        self.tournament_button.setEnabled(ready(self.model.root) and bool(self.histories))

    def change_health(self):
        symbol = self.health_symbol.currentText()
        calendar = "24/7" if symbol in PUBLIC_SYMBOLS else "NYSE" if symbol in {"SPY", "DIA", "JPM", "V", "WMT"} else "Calendar unknown"
        self.calendar.setCurrentIndex(self.calendar.findData(calendar))
        self.display_health()

    def display_health(self):
        symbol = self.health_symbol.currentText()
        available = self.data.get(symbol, {})
        active = source_name(self.window.series_source) if symbol == self.window.series_symbol else ""
        last_dates = {}
        for source, (stamp, prices) in available.items():
            if prices:
                last_dates[source] = (datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                                      if stamp != "—" else stamp,
                                      prices[-1].day)
        self.fill(self.sources, [(self.text(source), stamp, day, self.text("Active dashboard source") if source == active else "")
                                 for source, (stamp, day) in last_dates.items()])
        items = [(day, self.text(state), "") for day, state in inspect_series(
            self.histories.get(symbol, []), self.calendar.currentData(), date.today()-timedelta(days=1))]
        items.extend((day, self.text("Source discrepancy"), " / ".join(f"{self.text(source)} {value:.8g}" for source, value in entries)
                      + " · " + self.text("Used by analysis: {source}",
                                          source=self.text(self.used_sources[symbol].get(day, ""))))
                     for day, entries in close_conflicts([(key, values[1]) for key, values in available.items()])[:50])
        self.fill(self.changes, sorted(items, key=lambda row: row[0], reverse=True))
        self.health_note.setText(self.text(
            "Checks the last 30 completed dates. NYSE closures are covered for 2026–2028. Discrepancies start at 0.5%."
        ) if available else self.text("No recorded closing history."))

    def start_tournament(self):
        symbols = list(dict.fromkeys(self.tournament_symbols.text().upper().split()))
        if not self.active and not self.mode and 1 <= len(symbols) <= 2 and all(symbol in self.histories for symbol in symbols):
            try:
                with closing(sqlite3.connect(self.database)) as connection:
                    store = ResearchStore(connection)
                    self.cases = [case for symbol in symbols for case in tournament_cases(
                        symbol, self.histories[symbol], HORIZONS, store.scores_at
                    )]
                self.tournament_series = {symbol: price_rows(self.histories[symbol]) for symbol in symbols}
            except (sqlite3.Error, ValueError):
                self.tournament_note.setText(self.text("Analysis records unavailable."))
                return
            if self.cases:
                self.jobs = self.cases.copy()
                self.mode = "tournament"
                self.set_busy(True)
                self.fill(self.metrics, [])
                self.next_case()
                return
        self.tournament_note.setText(self.text("Select one or two symbols with enough saved closing data."))

    def next_case(self):
        if self.mode != "tournament":
            return
        if self.jobs:
            case = self.jobs.pop(0)
            self.active = case
            self.tournament_note.setText(self.text("Running llama.cpp · {remaining} requests left", remaining=len(self.jobs)+1))
            self.model.start_forecast(case["facts"])
            return
        metrics = tournament_metrics(self.cases)
        self.fill(self.metrics, [(self.text(symbol), horizon, self.text(regime), count, *(f"{value:.2%}" for value in values))
                                 for symbol, horizon, regime, count, *values in metrics])
        completed = sum(case.get("llama") is not None for case in self.cases)
        self.tournament_note.setText(self.text("{completed}/{total} paired origins · 2% volatility cutoff",
                                               completed=completed, total=len(self.cases)))
        if completed:
            self.save_record("Forecast tournament", ", ".join(self.tournament_series), {
                "engine": model_identity(), "series": self.tournament_series, "cases": self.cases,
            }, {"metrics": [list(row) for row in metrics]})
        self.mode = None
        self.set_busy(False)

    def stop_cases(self):
        if self.mode != "tournament":
            return
        self.active = None
        self.jobs.clear()
        self.model.stop_engine()
        self.next_case()

    def receive_model(self, _, response):
        active, self.active = self.active, None
        if active is None:
            return
        facts, horizon = active["facts"], active["horizon"]
        try:
            path = forecast_path(response, facts["last_close"], horizon,
                                 facts["research_evidence"]["bounded_adjustment_percent"], facts["historical_patterns"])
        except (ValueError, OverflowError):
            path = ()
        if self.mode == "tournament":
            active["llama"] = path[-1] if path else None
            active["response"] = response
            QTimer.singleShot(0, self, self.next_case)
        else:
            if path:
                active.update(response=response, engine=model_identity())
                self.save_record("llama.cpp forecast", self.rerun_label, active, {"path": list(path)})
                self.record_note.setText(self.text("New model result saved. Compare the two records."))
            else:
                self.record_note.setText(self.text("llama.cpp forecast unavailable."))
            self.mode = None
            self.set_busy(False)

    def save_record(self, kind, label, inputs, outputs):
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                AuditStore(connection).save(kind, label, inputs, outputs)
            self.refresh_records()
        except (sqlite3.Error, ValueError):
            self.record_note.setText(self.text("Analysis records unavailable."))

    def refresh_records(self):
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                self.saved = AuditStore(connection).records()
        except sqlite3.Error:
            self.saved = []
        self.fill(self.records, [(key, datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                                  self.text(kind), label) for key, stamp, kind, label in self.saved])
        if self.saved:
            self.records.selectRow(0)
        self.show_record()

    def selected(self):
        indices = self.records.selectionModel().selectedRows()
        if not indices:
            return []
        with closing(sqlite3.connect(self.database)) as connection:
            store = AuditStore(connection)
            return [store.load(self.saved[index.row()][0]) for index in indices]

    def show_record(self):
        try:
            records = self.selected()
        except (sqlite3.Error, ValueError):
            records = []
        self.replay_button.setEnabled(len(records) == 1 and not self.mode)
        self.rerun_button.setEnabled(len(records) == 1 and not self.mode and records[0][0] == "llama.cpp forecast"
                                     and ready(self.model.root))
        if len(records) == 1:
            _, _, inputs, outputs = records[0]
            self.record_details.setPlainText(json.dumps({"inputs": inputs, "outputs": outputs}, indent=2, ensure_ascii=False))

    def set_busy(self, busy):
        self.tournament_button.setEnabled(not busy and ready(self.model.root) and bool(self.histories))
        self.stop_tournament.setEnabled(self.mode == "tournament")
        self.show_record()

    def replay(self):
        try:
            kind, _, inputs, saved = self.selected()[0]
            rebuilt = replay_record(kind, inputs)
            self.record_note.setText(self.text("Output matches the saved record." if rebuilt == saved else "Replayed output differs from the saved record."))
            self.record_details.setPlainText(json.dumps(rebuilt, indent=2, ensure_ascii=False))
        except (IndexError, sqlite3.Error, ValueError):
            self.record_note.setText(self.text("Analysis records unavailable."))

    def rerun(self):
        try:
            _, self.rerun_label, inputs, _ = self.selected()[0]
        except (IndexError, sqlite3.Error, ValueError):
            return
        self.mode = "rerun"
        self.active = inputs
        self.set_busy(True)
        self.record_note.setText(self.text("Running local model…"))
        self.model.start_forecast(inputs["facts"])

    def compare(self):
        try:
            selected = self.selected()
        except (sqlite3.Error, ValueError):
            return
        if len(selected) != 2:
            self.record_note.setText(self.text("Select two rows to compare."))
            return
        (_, _, left, out_left), (_, _, right, out_right) = selected
        changes = {}
        for name, first, second in (("inputs", left, right), ("outputs", out_left, out_right)):
            changes[name] = changed_fields(first, second)
        self.record_note.setText(self.text("Changed fields in the two selected records"))
        self.record_details.setPlainText(json.dumps(changes, indent=2, ensure_ascii=False))

    def calculate_history(self):
        start, end = self.start.date().toPython(), self.end.date().toPython()
        if start > end or (end-start).days > 1461:
            self.history_note.setText(self.text("Choose a date range of up to four years."))
            return
        symbol = self.benchmark.text().strip().upper()
        benchmark = (symbol, self.benchmark_currency.currentText()) if symbol else None
        rows = portfolio_history(self.portfolio_entries, PriceBook(self.histories), self.base, start, end, benchmark)
        self.fill(self.timeline, [(day, f"{value:.8g}" if value is not None else None, f"{flow:.8g}",
                                   f"{index:.4f}" if index is not None else None,
                                   f"{reference:.4f}" if reference is not None else None,
                                   group if index is not None else None, ", ".join(missing))
                                  for day, value, flow, index, reference, missing, group in reversed(rows)])
        self.history_rows = rows
        self.history_benchmark = symbol
        self.render_history()

    def render_history(self):
        rows = self.history_rows
        latest = max((row[-1] for row in rows if row[3] is not None), default=0)
        visible = [row for row in rows if row[-1] == latest and row[3] is not None]
        returns = self.history_view.currentData() == "Return index"
        self.chart.history = [float(row[3] if returns else row[1]) for row in visible]
        self.chart.days = [str(row[0]) for row in visible]
        self.chart.comparison_symbol = self.history_benchmark if returns else ""
        self.chart.comparison_closes = {str(row[0]): row[4] for row in visible if returns and row[4] is not None}
        self.chart.history_offset = 0
        self.chart.view_changed()
        self.history_note.setText(self.text(
            "Chart shows the latest complete segment · {count} dates · Base {base}", count=len(visible), base=self.base
        ) if visible else self.text("No portfolio valuation is available for this period."))

    def done(self, result):
        self.mode = self.active = None
        self.jobs.clear()
        self.model.stop_engine()
        super().done(result)


def changed_fields(left, right, prefix=""):
    result = {}
    for key in sorted(left.keys() | right.keys()):
        name = f"{prefix}.{key}" if prefix else key
        a, b = left.get(key), right.get(key)
        if a == b:
            continue
        if isinstance(a, dict) and isinstance(b, dict):
            result.update(changed_fields(a, b, name))
        elif isinstance(a, list) and isinstance(b, list):
            result[name] = {"previous_count": len(a), "next_count": len(b),
                            "first_changes": [[index, x, y] for index, (x, y) in enumerate(zip(a, b)) if x != y][:5],
                            "added": b[len(a):len(a)+5], "removed": a[len(b):len(b)+5]}
        else:
            result[name] = [a, b]
    return result
