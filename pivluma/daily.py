"""Daily review, saved scans, recurring jobs and portfolio attribution."""
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from statistics import pstdev

from pivluma.audit import AuditStore, session_state
from pivluma.data import PriceStore
from pivluma.lab import ForecastStore
from pivluma.market import FX_SYMBOLS, OTHER_SYMBOLS, PUBLIC_SYMBOLS
from pivluma.portfolio import PortfolioStore, ZERO, ledger


def utc_stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class DailyStore:
    def __init__(self, connection):
        self.connection = connection
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS daily_settings (key TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS daily_filters (name TEXT PRIMARY KEY COLLATE NOCASE, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS daily_jobs (
                day TEXT PRIMARY KEY, planned TEXT NOT NULL, started TEXT NOT NULL, finished TEXT, details TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS daily_headlines (
                symbol TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL, source TEXT NOT NULL,
                seen TEXT NOT NULL, captured TEXT NOT NULL, PRIMARY KEY(symbol, url)
            );
        """)

    def setting(self, key, default):
        row = self.connection.execute("SELECT data FROM daily_settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.connection:
            self.connection.execute("INSERT OR REPLACE INTO daily_settings VALUES (?,?)", (key, json.dumps(value)))

    def review(self, stamp, snapshot):
        previous = self.setting("review_snapshot", {})
        for symbol, current in snapshot.items():
            prior = previous.get(symbol, {})
            if prior.get("close") is not None and (current.get("close") is None or current["date"] < prior["date"]):
                current.update(date=prior["date"], close=prior["close"])
        with self.connection:
            self.connection.executemany("INSERT OR REPLACE INTO daily_settings VALUES (?,?)", (
                ("last_review", json.dumps(stamp)), ("review_snapshot", json.dumps(snapshot))
            ))

    def filters(self):
        return {name: json.loads(data) for name, data in self.connection.execute(
            "SELECT name,data FROM daily_filters ORDER BY name COLLATE NOCASE"
        )}

    def save_filter(self, name, config):
        with self.connection:
            self.connection.execute("INSERT OR REPLACE INTO daily_filters VALUES (?,?)", (name, json.dumps(config)))

    def delete_filter(self, name):
        with self.connection:
            self.connection.execute("DELETE FROM daily_filters WHERE name=?", (name,))

    def claim(self, local_now, planned):
        day = local_now.date().isoformat()
        with self.connection:
            cursor = self.connection.execute(
                "INSERT OR IGNORE INTO daily_jobs(day,planned,started,details) VALUES (?,?,?,?)",
                (day, planned, utc_stamp(), "[]")
            )
            return day if cursor.rowcount else None

    def finish(self, day, details):
        with self.connection:
            self.connection.execute("UPDATE daily_jobs SET finished=?, details=? WHERE day=?",
                                    (utc_stamp(), json.dumps(details), day))

    def last_job(self):
        return self.connection.execute(
            "SELECT day,planned,started,finished,details FROM daily_jobs ORDER BY day DESC LIMIT 1"
        ).fetchone()

    def interrupt(self):
        with self.connection:
            self.connection.execute("UPDATE daily_jobs SET finished=?,details=? WHERE finished IS NULL",
                                    (utc_stamp(), json.dumps([["", "Interrupted by app shutdown"]])))

    def headlines(self, symbol, articles):
        captured = utc_stamp()
        with self.connection:
            self.connection.executemany("INSERT OR IGNORE INTO daily_headlines VALUES (?,?,?,?,?,?)", [
                (symbol, article.url, article.title, article.source, article.seen.isoformat(), captured) for article in articles
            ])
            self.connection.execute("DELETE FROM daily_headlines WHERE captured < ?",
                                    ((datetime.now(timezone.utc)-timedelta(days=30)).isoformat(),))

    def recent_headlines(self, symbol, since):
        return self.connection.execute(
            "SELECT title,source,seen,url FROM daily_headlines WHERE symbol=? AND captured>? "
            "ORDER BY seen DESC LIMIT 100", (symbol, since)
        ).fetchall()


def load_book_inputs(connection):
    sources = {}
    for symbol, source, stamp, prices in AuditStore(connection).series():
        sources.setdefault(symbol, []).append((source, stamp, prices))
    for symbol, (source, prices) in PortfolioStore(connection).histories().items():
        sources.setdefault(symbol, []).append((source, "", prices))
    imported = PriceStore(connection)
    for symbol in imported.symbols():
        sources.setdefault(symbol, []).append(("Imported CSV", "", imported.load(symbol)))
    book = {}
    for symbol, snapshots in sources.items():
        observations = {}
        for _, _, prices in sorted(snapshots, key=lambda item: (item[0] == "Imported CSV", item[1])):
            observations.update((price.day, price) for price in prices)
        book[symbol] = [price for _, price in sorted(observations.items())]
    return book


def expected_close(symbol, today):
    if symbol in PUBLIC_SYMBOLS:
        return today - timedelta(days=1)
    if symbol in OTHER_SYMBOLS and today.year in {2026, 2027, 2028}:
        for offset in range(1, 10):
            candidate = today - timedelta(days=offset)
            if session_state(candidate, "NYSE") == "Session":
                return candidate
    return today - timedelta(days=4)


def price_signals(prices, since_day):
    if len(prices) < 2:
        return None, None, None
    recent = prices[-21:]
    moves = [right.close / left.close - 1 for left, right in zip(recent, recent[1:])]
    reference = next((price for price in reversed(prices[:-1]) if price.day <= since_day), None)
    review_move = prices[-1].close / reference.close - 1 if reference and prices[-1].day > since_day else None
    earlier = pstdev(moves[:-5]) if len(moves) >= 10 else 0.
    volatility = pstdev(moves[-5:]) / earlier if earlier else None
    return moves[-1], volatility, review_move


def outcome_events(connection, symbol, since_day):
    completed, outside = [], []
    records = connection.execute(
        "SELECT id, predicted, observed, bands FROM forecast_runs WHERE symbol=? ORDER BY id", (symbol,)
    )
    for run_id, path, observations, intervals in records:
        actual, forecast = json.loads(observations), json.loads(path)
        if len(actual) == len(forecast) and actual and actual[-1][0] >= since_day.isoformat():
            completed.append(f"{run_id}:{actual[-1][0]}")
        band_values = (json.loads(intervals) or ()) if intervals else ()
        for (day, price), bounds in zip(actual, band_values):
            if day >= since_day.isoformat() and bounds is not None and not bounds[0] <= price <= bounds[1]:
                outside.append(f"{run_id}:{day}")
    return completed, outside


@dataclass
class ScanRow:
    symbol: str
    price_date: date | None
    move: float | None
    volatility: float | None
    review_move: float | None
    titles: list
    completed: int
    breaches: int
    missing: bool
    latest_close: float | None
    completed_ids: list
    breach_ids: list


def scan_rows(connection, symbols, review, today, snapshot=None):
    store = DailyStore(connection)
    forecast = ForecastStore(connection)
    book = load_book_inputs(connection)
    stamp = datetime.fromisoformat(review)
    since = stamp.astimezone().date()
    rows = []
    for symbol in symbols:
        prices = [price for price in book.get(symbol, ()) if price.day <= today]
        if prices:
            forecast.reconcile(symbol, prices)
        latest = prices[-1].day if prices else None
        move, volatility, change = price_signals(prices, since)
        latest_close = prices[-1].close if prices else None
        earlier = (snapshot or {}).get(symbol, {})
        if earlier and latest_close is not None:
            close = earlier["close"]
            earlier_day = earlier.get("date")
            current_enough = not earlier_day or str(latest) >= earlier_day
            change = (latest_close / close - 1) if close and current_enough and latest_close != close else None
        # Keep a short overlap so records which mature after review are still detected.
        completed, breaches = outcome_events(connection, symbol, since - timedelta(days=2) if earlier else since)
        prior_completed = set(earlier.get("complete", ()))
        prior_breaches = set(earlier.get("breaches", ()))
        rows.append(ScanRow(symbol, latest, move, volatility, change, store.recent_headlines(symbol, review),
                            len(set(completed) - prior_completed), len(set(breaches) - prior_breaches),
                            latest is None or latest < expected_close(symbol, today), latest_close,
                            completed, breaches))
    return rows


def matches(row, config):
    threshold, volatility = config["move"], config["volatility"]
    return ((not threshold or (row.move is not None and abs(row.move) >= threshold))
            and (not volatility or (row.volatility is not None and row.volatility >= volatility))
            and (not config["news"] or row.titles)
            and (not config["breach"] or row.breaches)
            and (not config["missing"] or row.missing))


@dataclass(frozen=True)
class Contribution:
    symbol: str
    price: Decimal
    fx: Decimal
    trades: Decimal
    fees: Decimal
    flows: Decimal

    @property
    def net(self):
        return self.price + self.fx + self.trades + self.fees + self.flows


def attribution(entries, book, base, start, end):
    """Apply local price changes before FX and value interval trades at the ending mark."""
    start_cash, _, start_positions = ledger(entry for entry in entries if entry.day <= start)
    end_cash, _, end_positions = ledger(entry for entry in entries if entry.day <= end)
    interval = [entry for entry in entries if start < entry.day <= end]
    traded = {entry.symbol for entry in interval if entry.symbol}
    opening = {symbol for symbol, position in start_positions.items() if position.quantity}
    symbols = opening | traded | {symbol for symbol, position in end_positions.items() if position.quantity}
    start_value, end_value = start_cash, end_cash
    missing = []
    rows = []
    for symbol in sorted(symbols):
        position = end_positions[symbol]
        currency = position.currency
        last_price, last_fx = book.close(symbol, end), book.fx(currency, base, end)
        first_price = book.close(symbol, start) if symbol in opening else None
        first_fx = book.fx(currency, base, start) if symbol in opening else None
        if not last_price or not last_fx or (symbol in opening and (not first_price or not first_fx)):
            missing.append(symbol)
            continue
        last = last_price[0] * last_fx[0]
        end_value += position.quantity * last
        price_change = fx_change = ZERO
        if symbol in opening:
            opening_units = start_positions[symbol].quantity
            start_value += opening_units * first_price[0] * first_fx[0]
            price_change = opening_units * (last_price[0] - first_price[0]) * first_fx[0]
            fx_change = opening_units * last_price[0] * (last_fx[0] - first_fx[0])
        trade_effect = fees = ZERO
        for entry in interval:
            if entry.symbol == symbol:
                quantity = entry.quantity if entry.kind == "Buy" else -entry.quantity
                trade_effect += quantity * (last - entry.price * entry.fx)
                fees -= entry.fee * entry.fx
        rows.append(Contribution(symbol, price_change, fx_change, trade_effect, fees, ZERO))
    cash_flow = sum((entry.price if entry.kind == "Deposit" else -entry.price
                     for entry in interval if entry.kind in {"Deposit", "Withdrawal"}), ZERO)
    if cash_flow:
        rows.append(Contribution("", ZERO, ZERO, ZERO, ZERO, cash_flow))
    return start_value, end_value, sorted(rows, key=lambda row: abs(row.net), reverse=True), missing
