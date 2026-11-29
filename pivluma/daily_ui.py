"""Windows desktop workspace for daily research and portfolio change reports."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PySide6.QtCore import QDate, Qt, QTime, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton, QSpinBox, QTabWidget,
    QTableWidget, QTableWidgetItem, QTimeEdit, QVBoxLayout, QWidget,
)

from pivluma.daily import DailyStore, attribution, load_book_inputs, matches, scan_rows, utc_stamp
from pivluma.daily_runner import MANUAL_LIMIT, MAX_SCHEDULE_SYMBOLS, next_occurrence
from pivluma.export import write_attribution
from pivluma.portfolio import PortfolioStore, PriceBook


class DailyDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.window, self.text = window, window.text
        self.database = window.database
        self.runner = window.daily_runner
        self.rows, self.events = [], []
        self.report_snapshot = None
        self.resize(1080, 730)
        self.setWindowTitle(self.text("Daily research and monitoring"))
        root = QVBoxLayout(self)
        tabs = QTabWidget()
        root.addWidget(tabs)

        summary = self.page(tabs, "Daily market brief")
        row = QHBoxLayout()
        summary.addLayout(row)
        self.refresh_button = self.button(row, "Refresh watchlist data", self.refresh_network)
        self.button(row, "Mark as reviewed", self.review)
        self.summary_status = self.note(summary)
        self.summary_note = self.note(summary)
        self.summary_table = self.table(summary, ("Symbol", "Check", "Details"))
        for column in (0, 1):
            self.summary_table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.summary_table.cellDoubleClicked.connect(self.open_event)

        scanner = self.page(tabs, "Multi-symbol scanner")
        inputs = QFormLayout()
        scanner.addLayout(inputs)
        self.move = QDoubleSpinBox()
        self.move.setRange(0, 1000)
        self.move.setSuffix(" %")
        self.volatility = QDoubleSpinBox()
        self.volatility.setRange(0, 1000)
        self.volatility.setSuffix("×")
        inputs.addRow(self.text("Minimum absolute close move"), self.move)
        inputs.addRow(self.text("Minimum volatility ratio"), self.volatility)
        self.news_only = QCheckBox(self.text("New headlines only"))
        self.band_only = QCheckBox(self.text("Saved band breaches only"))
        self.missing_only = QCheckBox(self.text("Missing data only"))
        checks = QHBoxLayout()
        for checkbox in (self.news_only, self.band_only, self.missing_only):
            checks.addWidget(checkbox)
            checkbox.toggled.connect(self.render_scan)
        scanner.addLayout(checks)
        self.move.valueChanged.connect(self.render_scan)
        self.volatility.valueChanged.connect(self.render_scan)
        row = QHBoxLayout()
        scanner.addLayout(row)
        self.filter_names = QComboBox()
        self.filter_names.setEditable(True)
        self.filter_names.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.filter_names.lineEdit().setPlaceholderText(self.text("Saved scan name"))
        row.addWidget(self.filter_names, 1)
        self.button(row, "Save scan", self.save_filter)
        self.button(row, "Remove saved scan", self.delete_filter)
        self.filter_names.activated.connect(self.load_filter)
        self.scan_note = self.note(scanner)
        self.scan_table = self.table(scanner, ("Symbol", "Last close", "Close move", "Volatility ratio",
                                              "New headlines", "Band breaches", "Missing data"))
        self.scan_table.cellDoubleClicked.connect(self.open_scan_symbol)

        schedule = self.page(tabs, "Scheduled analyses")
        form = QFormLayout()
        schedule.addLayout(form)
        self.enabled = QCheckBox(self.text("Daily schedule enabled"))
        form.addRow(self.enabled)
        self.schedule_time = QTimeEdit(QTime(9, 0))
        self.schedule_time.setDisplayFormat("HH:mm")
        form.addRow(self.text("Daily time (Windows local time)"), self.schedule_time)
        self.symbols = QLineEdit()
        self.symbols.setPlaceholderText(self.text("Watchlist symbols separated by spaces"))
        form.addRow(self.text("Symbol"), self.symbols)
        self.horizon = QSpinBox()
        self.horizon.setRange(1, 30)
        form.addRow(self.text("Forecast steps"), self.horizon)
        self.note(schedule, "Runs while Pivluma is open. A missed run starts when the app opens later the same day.")
        self.button(schedule, "Save schedule", self.save_schedule)
        self.schedule_note = self.note(schedule)
        self.last_run = self.note(schedule)
        self.run_table = self.table(schedule, ("Symbol", "Status"))

        report = self.page(tabs, "Portfolio change report")
        self.note(report, "Opening holdings are measured at the first date. Transactions and fees after that date are included through the end date.")
        row = QHBoxLayout()
        report.addLayout(row)
        self.start = self.date_field(row, "Start date", QDate.currentDate().addMonths(-1))
        self.end = self.date_field(row, "End date", QDate.currentDate())
        actions = QHBoxLayout()
        report.addLayout(actions)
        self.button(actions, "Calculate portfolio change", self.calculate)
        self.export_button = self.button(actions, "Export report XLSX", self.export)
        self.export_button.setEnabled(False)
        self.report_note = self.note(report)
        self.report_table = self.table(report, ("Symbol", "Price effect", "FX effect", "Trade effect",
                                               "Fees", "External cash flow", "Net change"))
        self.start.dateChanged.connect(self.clear_report)
        self.end.dateChanged.connect(self.clear_report)

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.button(QDialogButtonBox.StandardButton.Close).setText(self.text("Close"))
        close.rejected.connect(self.reject)
        root.addWidget(close)
        self.runner.updated.connect(self.load_data)
        self.runner.status.connect(self.runner_status)
        self.load_schedule_fields()
        self.reload_filters()
        self.load_data()
        self.runner_status(self.runner.message)

    def page(self, tabs, title):
        widget = QWidget()
        tabs.addTab(widget, self.text(title))
        return QVBoxLayout(widget)

    def note(self, layout, content=""):
        label = QLabel(self.text(content))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label)
        return label

    def button(self, layout, label, handler):
        button = QPushButton(self.text(label))
        button.clicked.connect(handler)
        layout.addWidget(button)
        return button

    def date_field(self, layout, label, value):
        text = QLabel(self.text(label))
        layout.addWidget(text)
        field = QDateEdit(value)
        field.setCalendarPopup(True)
        field.setDisplayFormat("yyyy-MM-dd")
        field.setMaximumDate(QDate.currentDate())
        text.setBuddy(field)
        layout.addWidget(field)
        return field

    def table(self, layout, headings):
        table = QTableWidget(0, len(headings))
        table.setHorizontalHeaderLabels([self.text(heading) for heading in headings])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.verticalHeader().hide()
        layout.addWidget(table, 1)
        return table

    @staticmethod
    def fill(table, rows):
        table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for col, value in enumerate(values):
                cell = QTableWidgetItem("—" if value is None else str(value))
                cell.setToolTip(cell.text())
                table.setItem(row, col, cell)

    def load_data(self):
        symbols = list(dict.fromkeys(self.window.watchlist))
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                store = DailyStore(connection)
                cutoff = store.setting("last_review", None)
                since = cutoff or (datetime.now(timezone.utc)-timedelta(days=2)).isoformat(timespec="seconds")
                self.rows = scan_rows(connection, symbols, since, datetime.now(timezone.utc).date(),
                                      store.setting("review_snapshot", {}))
            self.summary_note.setText(self.text("Since last review · {time}", time=self.local_time(cutoff))
                                      if cutoff else self.text("First review · Showing the past two days"))
        except (sqlite3.Error, ValueError):
            self.summary_note.setText(self.text("Daily settings unavailable."))
            self.rows = []
        self.refresh_button.setEnabled(bool(symbols) and not self.runner.busy)
        self.render_summary()
        self.render_scan()
        self.render_schedule()

    @staticmethod
    def local_time(stamp):
        return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M:%S") if stamp else "—"

    def render_summary(self):
        self.events = []
        if not self.window.watchlist:
            self.summary_note.setText(self.text("Add symbols to the watchlist to begin."))
        for row in sorted(self.rows, key=lambda entry: abs(entry.review_move or 0), reverse=True):
            if row.review_move is not None:
                self.events.append((row.symbol, "Price change", f"{row.review_move:+.2%} · {row.price_date}", None))
            if row.completed:
                self.events.append((row.symbol, "Completed forecasts", row.completed, "forecast"))
            if row.breaches:
                self.events.append((row.symbol, "Band breaches", row.breaches, "forecast"))
            for title, publisher, seen, url in row.titles[:5]:
                self.events.append((row.symbol, "New headlines", f"{title} · {publisher} · {self.local_time(seen)}", url))
            if row.missing:
                self.events.append((row.symbol, "Missing data", str(row.price_date or "—"), None))
        self.fill(self.summary_table, [(symbol, self.text(kind), content) for symbol, kind, content, _ in self.events])

    def open_event(self, row, _):
        if 0 <= row < len(self.events):
            symbol, _, _, target = self.events[row]
            if target and target != "forecast":
                QDesktopServices.openUrl(QUrl(target))
            else:
                self.open_symbol(symbol, target == "forecast")

    def open_scan_symbol(self, row, _):
        cell = self.scan_table.item(row, 0)
        if cell is not None:
            self.open_symbol(cell.text())

    def open_symbol(self, symbol, forecasts=False):
        self.accept()
        if forecasts:
            def inspect():
                from pivluma.dialogs import watch_forecasts_dialog
                watch_forecasts_dialog(self.window, initial_symbol=symbol)
            self.window.open_watch_symbol(symbol)
            inspect()
        else:
            self.window.open_watch_symbol(symbol)

    def review(self):
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                store = DailyStore(connection)
                now = utc_stamp()
                snapshot = {row.symbol: {"close": row.latest_close, "date": str(row.price_date),
                                        "complete": row.completed_ids, "breaches": row.breach_ids} for row in self.rows}
                store.review(now, snapshot)
        except sqlite3.Error:
            self.summary_note.setText(self.text("Daily settings unavailable."))
            return
        self.load_data()

    def refresh_network(self):
        self.runner.refresh(self.window.watchlist)
        self.runner_status(self.runner.message)
        if len(self.window.watchlist) > MANUAL_LIMIT:
            self.summary_note.setText(self.text("Refreshing the first 20 watchlist symbols."))

    def runner_status(self, message):
        self.summary_status.setText(self.text(message))
        self.refresh_button.setEnabled(bool(self.window.watchlist) and not self.runner.busy)
        self.render_schedule()

    def filter_config(self):
        return {"move": self.move.value()/100, "volatility": self.volatility.value(),
                "news": self.news_only.isChecked(), "breach": self.band_only.isChecked(),
                "missing": self.missing_only.isChecked()}

    def render_scan(self):
        if not hasattr(self, "scan_table"):
            return
        found = sorted((row for row in self.rows if matches(row, self.filter_config())),
                       key=lambda row: abs(row.move or 0), reverse=True)
        self.fill(self.scan_table, [(row.symbol, row.price_date, f"{row.move:+.2%}" if row.move is not None else None,
                                    f"{row.volatility:.2f}×" if row.volatility is not None else None,
                                    len(row.titles), row.breaches, self.text("Yes") if row.missing else "—")
                                   for row in found])
        self.scan_note.setText(self.text("{found}/{total} symbols match · Volatility: last 5 returns vs. prior returns",
                                        found=len(found), total=len(self.rows)))

    def reload_filters(self, name=""):
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                self.filters = DailyStore(connection).filters()
            self.filter_names.clear()
            self.filter_names.addItems(self.filters)
            self.filter_names.setEditText(name)
        except sqlite3.Error:
            self.scan_note.setText(self.text("Daily settings unavailable."))

    def load_filter(self, index):
        option = self.filters[self.filter_names.itemText(index)]
        self.move.setValue(option["move"]*100)
        self.volatility.setValue(option["volatility"])
        self.news_only.setChecked(option["news"])
        self.band_only.setChecked(option["breach"])
        self.missing_only.setChecked(option["missing"])

    def save_filter(self):
        name = self.filter_names.currentText().strip()
        if not name or len(name)>64:
            self.scan_note.setText(self.text("Enter a scan name of up to 64 characters."))
            return
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                DailyStore(connection).save_filter(name, self.filter_config())
            self.reload_filters(name)
        except sqlite3.Error:
            self.scan_note.setText(self.text("Daily settings unavailable."))

    def delete_filter(self):
        name = self.filter_names.currentText()
        if name not in self.filters:
            return
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                DailyStore(connection).delete_filter(name)
            self.reload_filters()
        except sqlite3.Error:
            self.scan_note.setText(self.text("Daily settings unavailable."))

    def load_schedule_fields(self):
        conf = self.runner.config
        self.enabled.setChecked(conf["enabled"])
        self.symbols.setText(" ".join(conf["symbols"]))
        self.horizon.setValue(conf["horizon"])
        self.schedule_time.setTime(QTime.fromString(conf["time"], "HH:mm"))

    def save_schedule(self):
        symbols = list(dict.fromkeys(self.symbols.text().upper().split()))
        if self.enabled.isChecked() and (not 1 <= len(symbols) <= MAX_SCHEDULE_SYMBOLS
                                          or any(symbol not in self.window.watchlist for symbol in symbols)):
            self.schedule_note.setText(self.text("Select one to five existing watchlist symbols."))
            return
        try:
            self.runner.configure({"symbols": symbols, "horizon": self.horizon.value(),
                                   "enabled": self.enabled.isChecked(), "time": self.schedule_time.time().toString("HH:mm")})
            self.runner.tick()
        except (sqlite3.Error, ValueError):
            self.schedule_note.setText(self.text("Daily settings unavailable."))

    def render_schedule(self):
        try:
            last = self.runner.last()
            next_time = next_occurrence(self.runner.config, last[0] if last else None, datetime.now())
        except (sqlite3.Error, ValueError):
            self.schedule_note.setText(self.text("Daily settings unavailable."))
            return
        status = self.runner.message if self.runner.busy or self.runner.message.startswith("Waiting") else ""
        self.schedule_note.setText(
            self.text("Next daily run · {date}", date=next_time.strftime("%Y-%m-%d %H:%M"))
            if next_time else self.text("Daily schedule disabled")
        )
        if status:
            self.schedule_note.setText(self.schedule_note.text()+" · "+self.text(status))
        self.last_run.setText(self.text("Last run · Started {start} · Finished {finish}",
                                       start=self.local_time(last[2]), finish=self.local_time(last[3]))
                              if last else self.text("No scheduled run yet"))
        details = (json.loads(last[4]) if last and last[3] else self.runner.details if self.runner.job else [])
        self.fill(self.run_table, [(symbol, self.text(detail)) for symbol, detail in details])

    def clear_report(self):
        self.report_snapshot = None
        self.export_button.setEnabled(False)
        self.report_note.clear()
        self.fill(self.report_table, [])

    def calculate(self):
        self.clear_report()
        start, end = self.start.date().toPython(), self.end.date().toPython()
        if start >= end:
            self.report_note.setText(self.text("Choose an end date after the start date."))
            return
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                store = PortfolioStore(connection)
                base = store.base()
                entries = [entry for _, entry in store.entries()]
                book = PriceBook(load_book_inputs(connection))
            first, last, rows, missing = attribution(entries, book, base, start, end)
        except (sqlite3.Error, ValueError):
            self.report_note.setText(self.text("Portfolio calculation unavailable."))
            return
        if missing:
            self.report_note.setText(self.text("Attribution unavailable · Missing price or FX for {symbols}", symbols=", ".join(missing)))
            return
        self.report_snapshot = (start, end, base, first, last, rows)
        self.report_note.setText(self.text("Opening {first:,.2f} · Closing {last:,.2f} · Change {change:+,.2f} {base}",
                                          first=first, last=last, change=last-first, base=base))
        self.fill(self.report_table, [
            (row.symbol or self.text("Cash"), *(f"{value:+,.2f}" for value in (row.price,row.fx,row.trades,row.fees,row.flows,row.net)))
            for row in rows
        ])
        self.export_button.setEnabled(True)

    def export(self):
        if self.report_snapshot is None:
            return
        filename, _ = QFileDialog.getSaveFileName(self, self.text("Export report XLSX"), "pivluma-portfolio-change.xlsx",
                                                  self.text("Excel workbook (*.xlsx)"))
        if filename:
            path = Path(filename)
            try:
                write_attribution(path if path.suffix.lower()==".xlsx" else path.with_suffix(".xlsx"),
                                  *self.report_snapshot, self.text)
            except OSError:
                self.report_note.setText(self.text("Could not export portfolio report."))
