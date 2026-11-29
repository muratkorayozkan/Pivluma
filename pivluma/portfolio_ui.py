"""Desktop portfolio journal and risk laboratory."""
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QDate, QTimer, Qt
from PySide6.QtWidgets import (
    QComboBox, QDateEdit, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from pivluma import __version__
from pivluma.audit import AuditStore, price_rows
from pivluma.chart import PriceChart
from pivluma.data import PriceStore, read_prices
from pivluma.market import FX_SYMBOLS, MarketFeed, PUBLIC_SYMBOLS
from pivluma.portfolio import (
    CURRENCIES, Entry, ONE, PriceBook, PortfolioError, PortfolioStore, ZERO, drawdown,
    ledger, number, risk_metrics, scenario, simulate,
)


class PortfolioDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.window, self.text = window, window.text
        self.database = window.database
        self.histories = {}
        self.entries = []
        self.assets = {}
        self.results = []
        self.visible_results = 0
        self.queue, self.failures = [], []
        self.pending_symbol = ""
        self.setWindowTitle(self.text("Portfolio & Risk Lab"))
        self.resize(1100, 760)
        layout = QVBoxLayout(self)
        self.info = self.label(layout, "")
        tabs = QTabWidget()
        layout.addWidget(tabs)
        journal = self.page(tabs, "Portfolio journal")
        controls = QHBoxLayout()
        journal.addLayout(controls)
        controls.addWidget(QLabel(self.text("Base currency")))
        self.base = QComboBox()
        self.base.addItems(CURRENCIES)
        self.base.currentTextChanged.connect(self.change_base)
        controls.addWidget(self.base)
        controls.addWidget(QLabel(self.text("Valuation date")))
        self.asof = self.date_field(controls, QDate.currentDate())
        self.asof.dateChanged.connect(self.refresh)
        controls.addStretch()
        form = QFormLayout()
        journal.addLayout(form)
        self.kind = QComboBox()
        for kind in ("Deposit", "Withdrawal", "Buy", "Sell"):
            self.kind.addItem(self.text(kind), kind)
        form.addRow(self.text("Transaction type"), self.kind)
        transaction = QHBoxLayout()
        self.trade_date = self.date_field(transaction, QDate.currentDate())
        self.symbol = QLineEdit(window.series_symbol)
        self.symbol.setAccessibleName(self.text("Symbol"))
        self.symbol.setPlaceholderText(self.text("Symbol"))
        transaction.addWidget(self.symbol)
        self.quote = QComboBox()
        self.quote.addItems(CURRENCIES)
        suffix = window.series_symbol.rsplit("/", 1)[-1]
        self.quote.setCurrentText(suffix if suffix in CURRENCIES else "USD")
        self.symbol.editingFinished.connect(self.infer_quote)
        transaction.addWidget(self.quote)
        form.addRow(self.text("Date, symbol and quote currency"), transaction)
        amounts = QHBoxLayout()
        self.quantity = self.field(amounts, "Quantity", with_label=True)
        self.amount = self.field(amounts, "Amount or unit price", with_label=True)
        self.fee = self.field(amounts, "Trade fee", "0", with_label=True)
        self.fx_override = self.field(amounts, "Optional FX rate", with_label=True)
        form.addRow(self.text("Transaction amounts"), amounts)
        buttons = QHBoxLayout()
        journal.addLayout(buttons)
        self.button(buttons, "Add transaction", self.add)
        self.button(buttons, "Remove selected transaction", self.remove)
        self.button(buttons, "Import price or FX CSV", self.import_csv)
        self.refresh_button = self.button(buttons, "Refresh closing data", self.fetch)
        self.journal_table = self.table(journal, ("Date", "Transaction type", "Symbol", "Quantity", "Amount or unit price", "Trade fee", "Recorded FX"))

        risk = self.page(tabs, "Portfolio risk")
        self.risk_summary = self.label(risk, "")
        self.positions = self.table(risk, ("Symbol", "Quantity", "Cost basis", "Market value", "Portfolio weight", "Open P/L", "Realized P/L", "Price / FX dates"))
        self.positions.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.ResizeToContents)
        self.risk_results = self.label(risk, "")
        self.correlations = self.table(risk, ("Symbol", "Compared symbol", "Return correlation"))

        stress = self.page(tabs, "Scenario simulator")
        self.label(stress, "Enter percentage changes as SYMBOL=percent or CURRENCY=percent, separated by spaces.")
        stress_form = QFormLayout()
        stress.addLayout(stress_form)
        self.price_shocks = QLineEdit()
        self.fx_shocks = QLineEdit()
        self.price_shocks.setPlaceholderText("BTC/USD=-15")
        self.fx_shocks.setPlaceholderText("USD=5")
        stress_form.addRow(self.text("Asset price shocks"), self.price_shocks)
        stress_form.addRow(self.text("Quote currency shocks vs. base"), self.fx_shocks)
        self.button(stress, "Run scenario", self.run_scenario)
        self.stress_status = self.label(stress, "")
        self.stress_table = self.table(stress, ("Symbol", "Market value", "Value change", "Scenario value"))

        replay = self.page(tabs, "Portfolio backtest")
        self.label(replay, "Use the open positions as the basket, or enter symbols and target weights explicitly.")
        line = QHBoxLayout()
        replay.addLayout(line)
        line.addWidget(QLabel(self.text("Start date")))
        self.start = self.date_field(line, QDate.currentDate().addMonths(-6))
        line.addWidget(QLabel(self.text("End date")))
        self.end = self.date_field(line, QDate.currentDate())
        line.addWidget(QLabel(self.text("Rebalance")))
        self.frequency = QComboBox()
        for period in ("Monthly", "Weekly"):
            self.frequency.addItem(self.text(period), period)
        line.addWidget(self.frequency)
        line.addStretch()
        settings = QHBoxLayout()
        replay.addLayout(settings)
        self.weights = self.field(settings, "Target weights", placeholder="BTC/USD=50 AAPL=50", with_label=True)
        self.capital = self.field(settings, "Starting capital", "10000", with_label=True)
        self.cost = self.field(settings, "Fee (bps)", "10", with_label=True)
        actions = QHBoxLayout()
        replay.addLayout(actions)
        self.button(actions, "Run portfolio backtest", self.run_backtest)
        self.forward = self.button(actions, "Reveal next close", self.advance)
        self.forward.setEnabled(False)
        self.reveal_all = self.button(actions, "Reveal all closes", self.finish_replay)
        self.reveal_all.setEnabled(False)
        self.backtest_status = self.label(replay, "")
        self.label(replay, "Solid: buy and hold · Dashed: rebalanced")
        self.chart = PriceChart()
        self.chart.colors = window.chart.colors
        self.chart.language = window.language
        self.chart.history_limit = 0
        self.chart.setMinimumHeight(170)
        replay.addWidget(self.chart, 2)
        self.backtest_table = self.table(replay, ("Date", "Buy and hold", "Rebalanced"))

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.button(QDialogButtonBox.StandardButton.Close).setText(self.text("Close"))
        close.rejected.connect(self.reject)
        layout.addWidget(close)
        self.feed = MarketFeed(self)
        self.feed.history.connect(self.fetched)
        self.feed.history_warning.connect(self.fetch_failed)
        self.feed.status.connect(lambda message: self.fetch_failed(message)
                                 if message == "ECB · Daily reference rates unavailable." else None)
        self.kind.currentIndexChanged.connect(self.show_transaction_fields)
        self.show_transaction_fields()
        self.load()

    def page(self, tabs, title):
        page = QWidget()
        tabs.addTab(page, self.text(title))
        return QVBoxLayout(page)

    def label(self, layout, message):
        label = QLabel(self.text(message))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label)
        return label

    def button(self, layout, message, handler):
        button = QPushButton(self.text(message))
        button.clicked.connect(handler)
        layout.addWidget(button)
        return button

    def field(self, layout, message, value="", placeholder=None, *, with_label=False):
        field = QLineEdit(value)
        if with_label:
            group = QVBoxLayout()
            label = QLabel(self.text(message))
            label.setBuddy(field)
            group.addWidget(label)
            layout.addLayout(group, 1)
            layout = group
        field.setPlaceholderText(placeholder or self.text(message))
        field.setAccessibleName(self.text(message))
        field.setToolTip(self.text(message))
        layout.addWidget(field)
        return field

    def date_field(self, layout, value):
        field = QDateEdit(value)
        field.setCalendarPopup(True)
        field.setDisplayFormat("yyyy-MM-dd")
        field.setMaximumDate(QDate.currentDate())
        layout.addWidget(field)
        return field

    def table(self, layout, columns):
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels([self.text(column) for column in columns])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.verticalHeader().hide()
        layout.addWidget(table, 1)
        return table

    @staticmethod
    def fill(table, rows):
        table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                item = QTableWidgetItem(f"{value:.8g}" if isinstance(value, (float, Decimal)) else str(value))
                item.setToolTip(item.text())
                table.setItem(row, column, item)

    def infer_quote(self):
        symbol = self.symbol.text().strip().upper()
        if "/" in symbol and (suffix := symbol.rsplit("/", 1)[1]) in CURRENCIES:
            self.quote.setCurrentText(suffix)

    def show_transaction_fields(self):
        trade = self.kind.currentData() in {"Buy", "Sell"}
        for field in (self.quantity, self.fee, self.fx_override):
            field.setEnabled(trade)

    def load(self):
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                store = PortfolioStore(connection)
                self.entries = store.entries()
                cached = store.histories()
                imported = PriceStore(connection)
                for symbol in imported.symbols():
                    source, existing = cached.get(symbol, ("", []))
                    combined = {price.day: price for price in existing}
                    combined.update((price.day, price) for price in imported.load(symbol))
                    cached[symbol] = source, sorted(combined.values(), key=lambda price: price.day)
                self.histories = {symbol: prices for symbol, (_, prices) in cached.items()}
                if (self.window.series_symbol and self.window.prices
                        and self.window.series_source in {"Kraken daily history", "Twelve Data daily history", "ECB daily reference rates"}):
                    self.histories.setdefault(self.window.series_symbol, [
                        price for price in self.window.prices if price.day < date.today()
                    ])
                self.book = PriceBook(self.histories)
                self.base.blockSignals(True)
                self.base.setCurrentText(store.base())
                self.base.blockSignals(False)
                self.base.setEnabled(not self.entries)
            self.refresh()
        except (sqlite3.Error, ValueError) as error:
            self.report(error)

    def report(self, error):
        self.info.setText(self.text(str(error)))

    def change_base(self, base):
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                PortfolioStore(connection).set_base(base)
            self.refresh()
        except (sqlite3.Error, ValueError) as error:
            self.report(error)

    def clean_symbol(self, value):
        symbol = value.strip().upper()
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9./:_-]{0,31}", symbol):
            raise PortfolioError("Enter a valid portfolio symbol.")
        return symbol

    def add(self):
        try:
            day = self.trade_date.date().toPython()
            kind = self.kind.currentData()
            amount = number(self.amount.text(), positive=True)
            if kind in {"Deposit", "Withdrawal"}:
                entry = Entry(day, kind, price=amount)
            else:
                symbol, currency, base = self.clean_symbol(self.symbol.text()), self.quote.currentText(), self.base.currentText()
                quantity = number(self.quantity.text(), positive=True)
                fee = number(self.fee.text() or "0")
                if currency == base:
                    rate = ONE
                elif self.fx_override.text().strip():
                    rate = number(self.fx_override.text(), positive=True)
                else:
                    found = self.book.fx(currency, base, day)
                    if not found:
                        raise PortfolioError("No historical FX rate. Import history or enter the transaction rate.")
                    rate = found[0]
                entry = Entry(day, kind, symbol, currency, quantity, amount, fee, rate)
            with closing(sqlite3.connect(self.database)) as connection:
                PortfolioStore(connection).add(entry)
            self.load()
            self.info.setText(self.text("Transaction saved."))
            self.amount.clear()
        except (sqlite3.Error, ValueError) as error:
            self.report(error)

    def remove(self):
        index = self.journal_table.currentRow()
        if index < 0:
            return
        if QMessageBox.question(self, self.text("Remove transaction"), self.text("Remove the selected journal transaction?")) != QMessageBox.StandardButton.Yes:
            return
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                PortfolioStore(connection).remove(self.entries[index][0])
            self.load()
            self.info.setText(self.text("Transaction removed."))
        except (sqlite3.Error, ValueError) as error:
            self.report(error)

    def import_csv(self):
        try:
            symbol = self.clean_symbol(self.symbol.text())
            filename, _ = QFileDialog.getOpenFileName(self, self.text("Import price or FX CSV"), "", "CSV (*.csv)")
            if not filename:
                return
            with Path(filename).open(encoding="utf-8-sig", newline="") as stream:
                prices = read_prices(stream)
            with closing(sqlite3.connect(self.database)) as connection:
                PriceStore(connection).replace(symbol, prices)
                AuditStore(connection).track(symbol, "Imported CSV", prices)
            self.load()
            self.info.setText(self.text("Closing history imported · {symbol}", symbol=symbol))
        except (OSError, sqlite3.Error, ValueError) as error:
            self.report(error)

    def refresh(self):
        if not hasattr(self, "book"):
            return
        day = self.asof.date().toPython()
        base = self.base.currentText()
        self.fill(self.journal_table, [
            (entry.day, self.text(entry.kind), entry.symbol, entry.quantity if entry.symbol else "—", entry.price,
             entry.fee if entry.symbol else "—", entry.fx if entry.symbol else "—") for _, entry in self.entries
        ])
        cash, net, positions = ledger(entry for _, entry in self.entries if entry.day <= day)
        self.assets = {symbol: position.currency for symbol, position in positions.items() if position.quantity}
        self.marks = {symbol: self.book.mark(symbol, currency, base, day) for symbol, currency in self.assets.items()}
        missing = [symbol for symbol, mark in self.marks.items() if mark is None]
        self.values = {symbol: positions[symbol].quantity * mark[0] for symbol, mark in self.marks.items() if mark}
        self.total = None if missing else cash + sum(self.values.values(), ZERO)
        self.fill(self.positions, [
            (symbol, position.quantity, position.basis, self.values.get(symbol, "—") if position.quantity else ZERO,
             f"{float(self.values.get(symbol, ZERO) / self.total):.1%}" if self.total else "—",
             self.values[symbol] - position.basis if symbol in self.values else ZERO if not position.quantity else "—",
             position.realized, " / ".join(str(stamp) for stamp in self.marks[symbol][1:]) if self.marks.get(symbol) else "—")
            for symbol, position in positions.items()
        ])
        if missing:
            summary = self.text("Valuation unavailable · Missing fresh price or FX for {symbols}", symbols=", ".join(missing))
        else:
            summary = self.text("Portfolio value {value:.8g} {base} · Net P/L {profit:.8g}",
                                value=self.total, base=base, profit=self.total - net)
        self.risk_summary.setText(self.text("Cash {cash:.8g} {base}", cash=cash, base=base) + " · " + summary)
        marks = self.book.common_marks(self.assets, base, day - timedelta(days=365), day)
        volatility, decline, pairs = risk_metrics(
            marks, {symbol: float(positions[symbol].quantity) for symbol in self.assets}, float(cash)
        )
        self.risk_results.setText(self.text("Fixed current basket · {count} shared closes · Volatility {volatility} · Max drawdown {drawdown}",
                                            count=len(marks), volatility=f"{volatility:.2%}" if volatility is not None else "—",
                                            drawdown=f"{decline:.2%}" if len(marks) > 1 else "—"))
        symbols = tuple(self.assets)
        self.fill(self.correlations, [
            (symbol, other, pairs.get((symbol, other)) if pairs.get((symbol, other)) is not None else "—")
            for index, symbol in enumerate(symbols) for other in symbols[index + 1:]
        ])
        self.fill(self.stress_table, [])
        self.stress_status.clear()

    def edits(self, field, minimum):
        result = {}
        for token in field.text().upper().split():
            key, separator, value = token.partition("=")
            if not separator or key in result:
                raise PortfolioError("Use unique KEY=number entries separated by spaces.")
            result[self.clean_symbol(key)] = number(value, minimum)
        return {key: value / 100 for key, value in result.items()}

    def run_scenario(self):
        try:
            if self.total is None or not self.assets:
                raise PortfolioError("A complete valuation with open positions is needed.")
            price_shocks = self.edits(self.price_shocks, Decimal(-100))
            fx_shocks = self.edits(self.fx_shocks, Decimal(-100))
            if price_shocks.keys() - self.assets.keys() or fx_shocks.keys() - (set(self.assets.values()) - {self.base.currentText()}):
                raise PortfolioError("Use held symbols and non-base quote currencies in the scenario.")
            changes = scenario(self.values, self.assets, price_shocks, fx_shocks)
            change = sum(changes.values(), ZERO)
            self.stress_status.setText(self.text("Scenario value {value:.8g} {base} · Change {change:+.8g}",
                                                 value=self.total + change, base=self.base.currentText(), change=change))
            self.fill(self.stress_table, [
                (symbol, self.values[symbol], delta, self.values[symbol] + delta)
                for symbol, delta in sorted(changes.items(), key=lambda pair: abs(pair[1]), reverse=True)
            ])
        except ValueError as error:
            self.fill(self.stress_table, [])
            self.stress_status.setText(self.text(str(error)))

    def basket(self):
        weights = self.edits(self.weights, ZERO)
        assets = self.assets.copy()
        if weights:
            recorded = {entry.symbol: entry.currency for _, entry in self.entries if entry.symbol}
            for symbol in weights:
                tail = symbol.rsplit("/", 1)[-1]
                assets[symbol] = recorded.get(symbol, tail if tail in CURRENCIES else "USD")
            return {symbol: assets[symbol] for symbol in weights}, {symbol: float(weight) for symbol, weight in weights.items()}
        if not assets:
            raise PortfolioError("Enter target weights or add open positions.")
        return assets, {symbol: 1 / len(assets) for symbol in assets}

    def run_backtest(self):
        self.results = []
        self.visible_results = 0
        self.forward.setEnabled(False)
        self.render_backtest()
        try:
            assets, weights = self.basket()
            start, end = self.start.date().toPython(), self.end.date().toPython()
            if start >= end:
                raise PortfolioError("Choose an end date after the start date.")
            marks = self.book.common_marks(assets, self.base.currentText(), start, end)
            capital = number(self.capital.text(), positive=True)
            fee = number(self.cost.text()) / 10000
            if fee > Decimal(".05"):
                raise PortfolioError("Use a fee from 0 to 500 basis points.")
            self.results, self.hold_cost, self.rebalance_cost = simulate(
                marks, weights, float(capital), float(fee), self.frequency.currentData()
            )
            self.render_backtest()
            relevant = set(assets)
            for currency in set(assets.values()) - {self.base.currentText()}:
                relevant.update((f"{currency}/{self.base.currentText()}", f"{self.base.currentText()}/{currency}"))
            capture = {
                "app": __version__, "assets": assets, "weights": weights, "base": self.base.currentText(),
                "start": str(start), "end": str(end), "capital": float(capital), "fee": float(fee),
                "frequency": self.frequency.currentData(),
                "series": {symbol: price_rows(self.histories[symbol]) for symbol in sorted(relevant) if symbol in self.histories},
            }
            if self.database.is_absolute():
                try:
                    with closing(sqlite3.connect(self.database)) as connection:
                        AuditStore(connection).save("Portfolio backtest", ", ".join(assets), capture, {
                            "rows": [[str(day), hold, adjusted] for day, hold, adjusted in self.results],
                            "initial_fee": self.hold_cost, "fees": self.rebalance_cost,
                        })
                except (sqlite3.Error, ValueError) as error:
                    self.report(error)
        except ValueError as error:
            self.backtest_status.setText(self.text(str(error)))

    def advance(self):
        self.visible_results += 1
        self.render_backtest()

    def finish_replay(self):
        self.visible_results = len(self.results) - 1
        self.render_backtest()

    def render_backtest(self):
        rows = self.results[:self.visible_results + 1]
        self.fill(self.backtest_table, rows)
        self.chart.history = [hold for _, hold, _ in rows]
        self.chart.days = [day.isoformat() for day, _, _ in rows]
        self.chart.comparison_symbol = self.text("Rebalanced") if rows else ""
        self.chart.comparison_closes = {day.isoformat(): value for day, _, value in rows}
        self.chart.history_offset = 0
        self.chart.view_changed()
        if rows:
            self.backtest_table.scrollToBottom()
        self.forward.setEnabled(len(rows) < len(self.results))
        self.reveal_all.setEnabled(self.forward.isEnabled())
        if rows and len(rows) < len(self.results):
            self.backtest_status.setText(self.text("{shown}/{total} shared closes revealed · Solid: buy and hold · Comparison: rebalanced",
                                                   shown=len(rows), total=len(self.results)))
        elif rows:
            hold_drawdown = drawdown([row[1] for row in rows])
            rebalance_drawdown = drawdown([row[2] for row in rows])
            self.backtest_status.setText(self.text(
                "{count} shared closes · Fees {hold_fee:.5g} / {rebalance_fee:.5g} · Max drawdown {hold_dd:.2%} / {rebalance_dd:.2%}",
                count=len(rows), hold_fee=self.hold_cost, rebalance_fee=self.rebalance_cost,
                hold_dd=hold_drawdown, rebalance_dd=rebalance_drawdown,
            ))

    def fetch(self):
        requested = dict(self.assets)
        symbol = self.symbol.text().strip().upper()
        if symbol:
            try:
                requested[self.clean_symbol(symbol)] = self.quote.currentText()
            except ValueError as error:
                self.report(error)
                return
        if self.weights.text().strip():
            try:
                requested.update(self.basket()[0])
            except ValueError as error:
                self.report(error)
                return
        self.queue = [(asset, False) for asset in requested]
        self.queue.extend((f"{currency}/{self.base.currentText()}", True)
                          for currency in sorted(set(requested.values()) - {self.base.currentText()}))
        self.queue = list(dict.fromkeys(self.queue))
        if not self.queue:
            self.info.setText(self.text("Enter a symbol or add open positions before refreshing."))
            return
        self.failures = []
        self.refresh_button.setEnabled(False)
        self.fetch_next()

    def fetch_next(self):
        if not self.queue:
            self.refresh_button.setEnabled(True)
            self.load()
            self.info.setText(self.text("Closing data refresh complete.") if not self.failures else
                              self.text("No new closing data for {symbols}. Saved data was retained.", symbols=", ".join(self.failures)))
            return
        symbol, reference_only = self.queue.pop(0)
        self.pending_symbol = symbol
        self.info.setText(self.text("Refreshing closing data · {symbol}", symbol=symbol))
        key = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
        if reference_only or symbol in PUBLIC_SYMBOLS:
            key = None
        if not reference_only and symbol not in PUBLIC_SYMBOLS and symbol not in FX_SYMBOLS and (
            not key or not key.isascii() or not key.isprintable() or " " in key
        ):
            self.fetch_failed("")
            return
        if key and (not key.isascii() or not key.isprintable() or " " in key):
            key = None
        self.feed.start(symbol, key, history_only=True, reference_only=reference_only)

    def fetched(self, symbol, prices):
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                prices = [price for price in prices if price.day < date.today() or self.feed.provider == "ECB"]
                if not prices:
                    raise PortfolioError("No completed closes.")
                PortfolioStore(connection).save_history(symbol, self.feed.provider, prices)
                AuditStore(connection).track(symbol, self.feed.provider, prices)
        except (sqlite3.Error, ValueError):
            self.failures.append(symbol)
        QTimer.singleShot(0, self, self.fetch_next)

    def fetch_failed(self, _):
        self.failures.append(self.pending_symbol)
        QTimer.singleShot(0, self, self.fetch_next)

    def done(self, result):
        self.feed.stop()
        self.queue.clear()
        super().done(result)
