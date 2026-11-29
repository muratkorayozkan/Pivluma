"""Portfolio journal, causal valuation, risk metrics and allocation simulation."""
import json
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from statistics import correlation, stdev

from pivluma.data import Price


CURRENCIES = ("USD", "EUR", "TRY", "GBP", "JPY", "CHF", "AUD", "CAD")
MAX_CLOSE_AGE = timedelta(days=4)
ZERO = Decimal(0)
ONE = Decimal(1)


class PortfolioError(ValueError):
    pass


def number(value, minimum=ZERO, *, positive=False):
    try:
        result = Decimal(str(value).strip().replace(",", "."))
    except InvalidOperation as error:
        raise PortfolioError("Enter a valid number.") from error
    if (not result.is_finite() or abs(result) > Decimal("1e15") or result < minimum
            or (positive and result == 0)):
        raise PortfolioError("Enter a valid number.")
    return result


@dataclass(frozen=True)
class Entry:
    day: date
    kind: str
    symbol: str = ""
    currency: str = ""
    quantity: Decimal = ZERO
    price: Decimal = ZERO
    fee: Decimal = ZERO
    fx: Decimal = ONE


@dataclass
class Position:
    currency: str
    lots: deque
    realized: Decimal = ZERO

    @property
    def quantity(self):
        return sum((units for units, _ in self.lots), ZERO)

    @property
    def basis(self):
        return sum((units * cost for units, cost in self.lots), ZERO)


def ledger(entries):
    cash, net_cash = ZERO, ZERO
    positions = {}
    for entry in entries:
        if entry.kind in {"Deposit", "Withdrawal"}:
            change = entry.price if entry.kind == "Deposit" else -entry.price
            cash += change
            net_cash += change
        else:
            position = positions.setdefault(entry.symbol, Position(entry.currency, deque()))
            if position.currency != entry.currency:
                raise PortfolioError("Use the existing quote currency for this symbol.")
            gross = entry.quantity * entry.price * entry.fx
            fee = entry.fee * entry.fx
            if entry.kind == "Buy":
                cash -= gross + fee
                position.lots.append((entry.quantity, (gross + fee) / entry.quantity))
            else:
                if entry.quantity > position.quantity:
                    raise PortfolioError("Sell quantity exceeds the position on this date.")
                left, basis = entry.quantity, ZERO
                while left:
                    units, unit_cost = position.lots.popleft()
                    used = min(left, units)
                    basis += used * unit_cost
                    left -= used
                    if units > used:
                        position.lots.appendleft((units - used, unit_cost))
                cash += gross - fee
                position.realized += gross - fee - basis
        if cash < 0:
            raise PortfolioError("Insufficient cash on the transaction date.")
    return cash, net_cash, positions


class PortfolioStore:
    def __init__(self, connection):
        self.connection = connection
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS portfolio_settings (id INTEGER PRIMARY KEY CHECK(id=1), base TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS portfolio_ledger (
                id INTEGER PRIMARY KEY, day TEXT NOT NULL, kind TEXT NOT NULL, symbol TEXT NOT NULL,
                currency TEXT NOT NULL, quantity TEXT NOT NULL, price TEXT NOT NULL, fee TEXT NOT NULL, fx TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS portfolio_history (
                symbol TEXT PRIMARY KEY, source TEXT NOT NULL, prices TEXT NOT NULL
            );
        """)

    def base(self):
        row = self.connection.execute("SELECT base FROM portfolio_settings WHERE id=1").fetchone()
        return row[0] if row else "USD"

    def set_base(self, base):
        if base not in CURRENCIES:
            raise PortfolioError("Choose a supported base currency.")
        with self.connection:
            self.connection.execute("INSERT OR IGNORE INTO portfolio_settings VALUES (1, 'USD')")
            row = self.connection.execute("SELECT 1 FROM portfolio_ledger LIMIT 1").fetchone()
            if row and base != self.base():
                raise PortfolioError("Base currency is locked while the journal has transactions.")
            self.connection.execute("UPDATE portfolio_settings SET base=? WHERE id=1", (base,))

    def entries(self):
        return [(key, Entry(date.fromisoformat(day), kind, symbol, currency, Decimal(quantity),
                            Decimal(price), Decimal(fee), Decimal(fx)))
                for key, day, kind, symbol, currency, quantity, price, fee, fx in self.connection.execute(
                    "SELECT * FROM portfolio_ledger ORDER BY day, id")]

    def add(self, entry):
        if entry.kind not in {"Buy", "Sell", "Deposit", "Withdrawal"}:
            raise PortfolioError("Choose a transaction type.")
        number(entry.price, positive=True)
        if entry.kind in {"Buy", "Sell"}:
            if not entry.symbol or entry.currency not in CURRENCIES:
                raise PortfolioError("Enter a symbol and choose a quote currency.")
            number(entry.quantity, positive=True)
            number(entry.fee)
            number(entry.fx, positive=True)
        with self.connection:
            self.connection.execute(
                "INSERT INTO portfolio_ledger(day,kind,symbol,currency,quantity,price,fee,fx) VALUES(?,?,?,?,?,?,?,?)",
                (entry.day.isoformat(), entry.kind, entry.symbol, entry.currency, str(entry.quantity),
                 str(entry.price), str(entry.fee), str(entry.fx)),
            )
            ledger(entry for _, entry in self.entries())

    def remove(self, key):
        with self.connection:
            self.connection.execute("DELETE FROM portfolio_ledger WHERE id=?", (key,))
            ledger(entry for _, entry in self.entries())

    def histories(self):
        return {symbol: (source, [Price(date.fromisoformat(day), close) for day, close in json.loads(values)])
                for symbol, source, values in self.connection.execute("SELECT * FROM portfolio_history")}

    def save_history(self, symbol, source, prices):
        if not prices:
            return
        data = json.dumps([(str(price.day), price.close) for price in prices], allow_nan=False)
        with self.connection:
            self.connection.execute("INSERT OR REPLACE INTO portfolio_history VALUES(?,?,?)", (symbol, source, data))


class PriceBook:
    def __init__(self, histories):
        self.series = {symbol: ([price.day for price in prices], prices) for symbol, prices in histories.items() if prices}

    def close(self, symbol, day, *, exact=False):
        if symbol not in self.series:
            return None
        dates, prices = self.series[symbol]
        index = bisect_right(dates, day) - 1
        if index < 0 or day - dates[index] > (timedelta() if exact else MAX_CLOSE_AGE):
            return None
        price = prices[index]
        return Decimal(str(price.close)), price.day

    def fx(self, currency, base, day):
        if currency == base:
            return ONE, day
        direct = self.close(f"{currency}/{base}", day)
        inverse = self.close(f"{base}/{currency}", day)
        if direct and (not inverse or direct[1] >= inverse[1]):
            return direct
        if inverse:
            return ONE / inverse[0], inverse[1]
        return None

    def mark(self, symbol, currency, base, day, *, exact=False):
        close, fx = self.close(symbol, day, exact=exact), self.fx(currency, base, day)
        return (close[0] * fx[0], close[1], fx[1]) if close and fx else None

    def common_marks(self, assets, base, start, end):
        if not assets or any(symbol not in self.series for symbol in assets):
            return []
        days = set.intersection(*(set(self.series[symbol][0]) for symbol in assets))
        result = []
        for day in sorted(day for day in days if start <= day <= end):
            marks = {symbol: self.mark(symbol, currency, base, day, exact=True)
                     for symbol, currency in assets.items()}
            if all(marks.values()):
                result.append((day, {name: float(mark[0]) for name, mark in marks.items()}))
        return result


def drawdown(values):
    high, worst = 0., 0.
    for value in values:
        high = max(high, value)
        if high:
            worst = max(worst, 1 - value / high)
    return worst


def risk_metrics(marks, quantities, cash):
    totals = [cash + sum(values[symbol] * quantity for symbol, quantity in quantities.items())
              for _, values in marks]
    returns = {symbol: [right[1][symbol] / left[1][symbol] - 1 for left, right in zip(marks, marks[1:])]
               for symbol in quantities}
    correlations = {}
    if len(totals) >= 3:
        for name, values in returns.items():
            for other, other_values in returns.items():
                correlations[name, other] = (correlation(values, other_values)
                                             if stdev(values) > 0 and stdev(other_values) > 0 else None)
    moves = [right / left - 1 for left, right in zip(totals, totals[1:])]
    return stdev(moves) if len(moves) >= 2 else None, drawdown(totals), correlations


def scenario(values, currencies, price_shocks, fx_shocks):
    return {symbol: value * ((ONE + price_shocks.get(symbol, ZERO)) *
                             (ONE + fx_shocks.get(currencies[symbol], ZERO)) - ONE)
            for symbol, value in values.items()}


def allocate(values, cash, weights, fee):
    """Solve for the investable amount after proportional fees, without borrowing."""
    total = cash + sum(values.values())
    low, high = 0., total
    for _ in range(54):
        target = (low + high) / 2
        cost = fee * sum(abs(target * weight - values[symbol]) for symbol, weight in weights.items())
        if target + cost > total:
            high = target
        else:
            low = target
    targets = {symbol: low * weight for symbol, weight in weights.items()}
    cost = fee * sum(abs(targets[symbol] - values[symbol]) for symbol in weights)
    return targets, max(0., total - sum(targets.values()) - cost), cost


def simulate(marks, weights, capital, fee, frequency):
    if len(marks) < 2:
        raise PortfolioError("At least two shared closing dates are needed.")
    if abs(sum(weights.values()) - 1.) > 1e-9 or any(weight <= 0 for weight in weights.values()):
        raise PortfolioError("Target weights must be positive and total 100%.")
    zero_values = dict.fromkeys(weights, 0.)
    initial, cash, initial_fee = allocate(zero_values, capital, weights, fee)
    first = marks[0][1]
    holdings = {symbol: initial[symbol] / first[symbol] for symbol in weights}
    fixed = holdings.copy()
    fixed_cash, cost, previous = cash, initial_fee, marks[0][0]
    rows = []
    for day, prices in marks:
        value = {symbol: units * prices[symbol] for symbol, units in holdings.items()}
        period_changed = (day.isocalendar()[:2] != previous.isocalendar()[:2] if frequency == "Weekly"
                          else (day.year, day.month) != (previous.year, previous.month))
        if period_changed:
            value, cash, charge = allocate(value, cash, weights, fee)
            holdings = {symbol: value[symbol] / prices[symbol] for symbol in weights}
            cost += charge
        rows.append((day, fixed_cash + sum(units * prices[symbol] for symbol, units in fixed.items()),
                     cash + sum(value.values())))
        previous = day
    return rows, initial_fee, cost
