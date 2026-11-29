"""Audit snapshots, paired forecast evaluation, and portfolio history."""
import json
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from statistics import mean, pstdev

from pivluma.data import Price
from pivluma.forecast import analyze
from pivluma.llama_forecast import forecast_input, forecast_path
from pivluma.news import align_scores
from pivluma.portfolio import PriceBook, ZERO, ledger, simulate

HORIZONS = (1, 5, 10)
TOURNAMENT_SAMPLE = 4


def price_rows(prices):
    return [(str(price.day), price.close) for price in prices]


def prices_from(rows):
    return [Price(date.fromisoformat(day), close) for day, close in rows]


def source_name(source):
    if source == "ECB daily reference rates":
        return "ECB"
    if source == "Stored CSV":
        return "Imported CSV"
    return source.removesuffix(" daily history")


class AuditStore:
    def __init__(self, connection):
        self.connection = connection
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS audit_records (
                id INTEGER PRIMARY KEY, created TEXT NOT NULL, kind TEXT NOT NULL,
                label TEXT NOT NULL, inputs TEXT NOT NULL, outputs TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit_series (
                symbol TEXT NOT NULL, source TEXT NOT NULL, updated TEXT NOT NULL, prices TEXT NOT NULL,
                PRIMARY KEY(symbol, source)
            );
        """)

    def save(self, kind, label, inputs, outputs):
        with self.connection:
            cursor = self.connection.execute(
                "INSERT INTO audit_records(created,kind,label,inputs,outputs) VALUES(?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), kind, label,
                 json.dumps(inputs, allow_nan=False, sort_keys=True), json.dumps(outputs, allow_nan=False)),
            )
        return cursor.lastrowid

    def records(self):
        return self.connection.execute(
            "SELECT id, created, kind, label FROM audit_records ORDER BY id DESC LIMIT 150"
        ).fetchall()

    def load(self, key):
        kind, label, inputs, output = self.connection.execute(
            "SELECT kind,label,inputs,outputs FROM audit_records WHERE id=?", (key,)
        ).fetchone()
        return kind, label, json.loads(inputs), json.loads(output)

    def track(self, symbol, source, prices):
        if symbol and prices:
            with self.connection:
                self.connection.execute(
                    "INSERT OR REPLACE INTO audit_series VALUES(?,?,?,?)",
                    (symbol, source_name(source), datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     json.dumps(price_rows(prices), allow_nan=False)),
                )

    def series(self):
        return [(symbol, source, stamp, prices_from(json.loads(rows)))
                for symbol, source, stamp, rows in self.connection.execute(
                    "SELECT symbol,source,updated,prices FROM audit_series ORDER BY symbol,source")]


# Published full-day NYSE closures. Half-days are sessions.
NYSE = {
    2026: "01-01 01-19 02-16 04-03 05-25 06-19 07-03 09-07 11-26 12-25",
    2027: "01-01 01-18 02-15 03-26 05-31 06-18 07-05 09-06 11-25 12-24",
    2028: "01-17 02-21 04-14 05-29 06-19 07-04 09-04 11-23 12-25",
}


def session_state(day, kind):
    if kind == "24/7":
        return "Session"
    if kind == "NYSE":
        if day.weekday() >= 5:
            return "Weekend"
        if day.year in NYSE:
            return "Holiday" if day.strftime("%m-%d") in NYSE[day.year].split() else "Session"
    return "Calendar unknown"


def inspect_series(prices, kind, through, window=30):
    if not prices:
        return []
    observed = {price.day for price in prices}
    result = []
    for offset in reversed(range(window)):
        day = through - timedelta(days=offset)
        if day < prices[0].day:
            continue
        state = session_state(day, kind)
        if day not in observed:
            result.append((day, "Missing close" if state == "Session" else state))
    return result


def close_conflicts(series, threshold=.005):
    values = defaultdict(list)
    for source, prices in series:
        for price in prices:
            values[price.day].append((source, price.close))
    return [(day, entries) for day, entries in sorted(values.items(), reverse=True)
            if len(entries) > 1 and max(price for _, price in entries) / min(price for _, price in entries) - 1 >= threshold]


def tournament_cases(symbol, prices, horizons, get_scores):
    """Prepare a bounded set of comparable tests. All inputs precede the outcome."""
    closes = [price.close for price in prices]
    cases = []
    for horizon in horizons:
        if len(prices) < 29 + 2 * horizon:
            continue
        last = len(prices) - horizon
        first = max(29 + horizon, last - 80)
        origins = sorted({round(first + (last - first) * index / (TOURNAMENT_SAMPLE - 1))
                          for index in range(TOURNAMENT_SAMPLE)})
        for origin in origins:
            history = prices[:origin]
            source, scores = get_scores(symbol, history[-1].day)
            recent = closes[origin - 21:origin]
            returns = [right / left - 1 for left, right in zip(recent, recent[1:])]
            regime = "Higher volatility" if pstdev(returns) >= .02 else "Lower volatility"
            stats = analyze(closes[:origin], horizon, align_scores(history, scores) if scores else None)
            facts = forecast_input(history, horizon, scores, source)
            cases.append({"symbol": symbol, "origin": str(history[-1].day), "horizon": horizon,
                          "regime": regime, "close": recent[-1], "actual": closes[origin + horizon - 1],
                          "statistical": stats.forecast[-1], "facts": facts, "news_source": source,
                          "news_scores": {str(day): score for day, score in scores.items()}})
    return cases


def tournament_metrics(cases):
    groups = defaultdict(list)
    for case in cases:
        if case.get("llama") is None:
            continue
        for symbol in (case["symbol"], "All symbols"):
            for regime in ("All regimes", case["regime"]):
                groups[symbol, case["horizon"], regime].append(case)
    return [(symbol, horizon, regime, len(rows),
             *(mean(abs(row[engine] - row["actual"]) / row["close"] for row in rows)
               for engine in ("llama", "statistical", "close")))
            for (symbol, horizon, regime), rows in sorted(groups.items())]


def replay_record(kind, inputs):
    if kind == "Portfolio backtest":
        book = PriceBook({symbol: prices_from(rows) for symbol, rows in inputs["series"].items()})
        marks = book.common_marks(inputs["assets"], inputs["base"], date.fromisoformat(inputs["start"]),
                                  date.fromisoformat(inputs["end"]))
        rows, initial_fee, fees = simulate(marks, inputs["weights"], inputs["capital"], inputs["fee"], inputs["frequency"])
        return {"rows": [[str(day), hold, adjusted] for day, hold, adjusted in rows],
                "initial_fee": initial_fee, "fees": fees}
    if kind == "Statistical forecast":
        prices = prices_from(inputs["prices"])
        scores = {date.fromisoformat(day): score for day, score in inputs["news_scores"].items()}
        model = analyze([price.close for price in prices], inputs["horizon"], align_scores(prices, scores) if scores else None)
        return {"path": list(model.forecast)}
    if kind == "llama.cpp forecast":
        facts = inputs["facts"]
        path = forecast_path(inputs["response"], facts["last_close"], inputs["horizon"],
                             facts["research_evidence"]["bounded_adjustment_percent"], facts["historical_patterns"])
        return {"path": list(path)}
    if kind == "Forecast tournament":
        series = {symbol: prices_from(rows) for symbol, rows in inputs["series"].items()}
        cases = []
        for saved in inputs["cases"]:
            if saved.get("llama") is None:
                continue
            case = saved.copy()
            history = [price for price in series[case["symbol"]] if str(price.day) <= case["origin"]]
            scores = {date.fromisoformat(day): score for day, score in case["news_scores"].items()}
            horizon, facts = case["horizon"], case["facts"]
            stats = analyze([price.close for price in history], horizon,
                            align_scores(history, scores) if scores else None)
            case["statistical"] = stats.forecast[-1]
            case["llama"] = forecast_path(case["response"], case["close"], horizon,
                                          facts["research_evidence"]["bounded_adjustment_percent"],
                                          facts["historical_patterns"])[-1]
            cases.append(case)
        return {"metrics": [list(row) for row in tournament_metrics(cases)]}
    raise ValueError("Unsupported audit record.")


def portfolio_history(entries, book, base, start, end, benchmark=None):
    """End-of-day marks with external deposits and withdrawals treated as start-of-day flows."""
    rows = []
    previous = None
    index = 100.
    segment = 0
    reference = None
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        dated = [entry for entry in entries if entry.day <= day]
        cash, _, positions = ledger(dated)
        flow = sum((entry.price if entry.kind == "Deposit" else -entry.price
                    for entry in dated if entry.day == day and entry.kind in {"Deposit", "Withdrawal"}), ZERO)
        marks = {symbol: book.mark(symbol, position.currency, base, day)
                 for symbol, position in positions.items() if position.quantity}
        missing = [symbol for symbol, mark in marks.items() if mark is None]
        value = None if missing else cash + sum((positions[symbol].quantity * mark[0]
                                                for symbol, mark in marks.items()), ZERO)
        bench = book.mark(*benchmark, base, day) if benchmark else None
        if value is not None and value > 0:
            if previous is None or previous + flow <= 0:
                index, segment = 100., segment + 1
                reference = bench[0] if bench else None
            else:
                index *= float(value / (previous + flow))
            result = index
            benchmark_index = float(bench[0] / reference) * 100 if bench and reference else None
            previous = value
        else:
            result = benchmark_index = None
            previous = None
        rows.append((day, value, flow, result, benchmark_index, missing, segment))
    return rows
