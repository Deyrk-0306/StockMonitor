"""Ten-year test of the monthly list, using the exact ranking code of the app.

    python scripts/momentum_backtest.py --cache DIR     (first run downloads about 3 minutes of public data)

Each month: revenue published by the 10th, list on the 11th, bought at the next close, held to
the next list. Universe: the 300 most traded companies known at that time. Methods are compared
on the earlier 60% of months; the later 40% is reported separately.
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
import random
import sys
import urllib.parse
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from statistics import mean, median, stdev

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from scripts.agent import momentum as rule  # noqa: E402
from scripts.agent.granville import TAIPEI  # noqa: E402
from scripts.web.market import MarketRoutes  # noqa: E402

OUTPUT = rule.BACKTEST
FIRST_YEAR, SPLIT = 2018, 0.6


def cached(folder, name, build):
    path = os.path.join(folder, name + ".pkl")
    if os.path.exists(path):
        with open(path, "rb") as handle:
            return pickle.load(handle)
    value = build()
    with open(path, "wb") as handle:
        pickle.dump(value, handle)
    return value


def load_prices():
    symbols = [symbol for symbol in rule._names() if symbol[0] in "123456789" and len(symbol.split(".")[0]) == 4] + ["0050.TW"]

    def one(symbol):
        try:
            result = MarketRoutes._fetch_yahoo_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=10y&interval=1d", 30)["chart"]["result"][0]
            quote, adjusted = result["indicators"]["quote"][0], result["indicators"]["adjclose"][0]["adjclose"]
            return symbol, [(datetime.fromtimestamp(t, TAIPEI).date().isoformat(), a, c * (v or 0), (o or c) * a / c, (h or c) * a / c, (l or c) * a / c)
                            for t, o, h, l, c, v, a in zip(result["timestamp"], quote["open"], quote["high"], quote["low"], quote["close"], quote["volume"], adjusted) if c and a]
        except Exception:
            return symbol, []
    with ThreadPoolExecutor(8) as workers:
        return {symbol: rows for symbol, rows in workers.map(one, symbols) if rows}


def load_revenue():
    today = date.today()
    keys = [(month, market) for month in rule.months_to(rule.period_of(today), (today.year - FIRST_YEAR + 3) * 12) for market in ("sii", "otc")]

    def one(key):
        month, market = key
        rows = rule.parse_revenue(rule._get(rule.REVENUE_URL.format(market=market, year=int(month[:4]) - 1911, month=int(month[5:]))).decode("cp950", "ignore"))
        if len(rows) < 300:
            raise SystemExit(f"incomplete revenue file {key}")
        return key, rows
    with ThreadPoolExecutor(3) as workers:
        return dict(workers.map(one, keys))


# --- chart signals people commonly use, for comparison only ------------------

def ema(values, span):
    out, weight = [values[0]], 2 / (span + 1)
    for value in values[1:]:
        out.append(out[-1] + weight * (value - out[-1]))
    return out


def chart_signals(rows) -> dict:
    closes = [row[1] for row in rows]
    line = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    bars = [a - b for a, b in zip(line, ema(line, 9))]
    k = d = 50.0
    ks, ds = [], []
    for i in range(len(rows) - 60, len(rows)):
        high, low = max(row[4] for row in rows[i - 8:i + 1]), min(row[5] for row in rows[i - 8:i + 1])
        k = k * 2 / 3 + (100 * (closes[i] - low) / (high - low) if high > low else 50) / 3
        d = d * 2 / 3 + k / 3
        ks.append(k)
        ds.append(d)
    recent = range(-5, 0)
    engulf = any(rows[i - 1][1] < rows[i - 1][3] and rows[i][1] > rows[i][3] and rows[i][3] <= rows[i - 1][1] and rows[i][1] >= rows[i - 1][3] for i in recent)
    hammer = any((body := abs(rows[i][1] - rows[i][3])) > 0 and min(rows[i][1], rows[i][3]) - rows[i][5] >= 2 * body and rows[i][4] - max(rows[i][1], rows[i][3]) <= body for i in recent)
    return {"macd_cross": float(any(bars[i] > 0 >= bars[i - 1] for i in recent)), "macd_strength": bars[-1] / closes[-1], "macd_above_zero": float(line[-1] > 0 and bars[-1] > 0),
            "kd_cross": float(any(ks[i] > ds[i] and ks[i - 1] <= ds[i - 1] for i in recent)), "engulfing": float(engulf), "hammer": float(hammer)}


def sections(prices, revenue):
    counts = {}
    for rows in prices.values():
        for row in rows:
            counts[row[0]] = counts.get(row[0], 0) + 1
    days = sorted(day for day, count in counts.items() if count > len(prices) * 0.2)
    index = {symbol: [row[0] for row in rows] for symbol, rows in prices.items()}
    starts = []
    for year in range(FIRST_YEAR, date.today().year + 1):
        for month in range(1, 13):
            day = next((item for item in days if item >= f"{year}-{month:02d}-{rule.RELEASE_DAY:02d}" and item[:7] == f"{year}-{month:02d}"), None)
            if day and days.index(day) + 1 < len(days):
                starts.append((day, days[days.index(day) + 1]))
    result = []
    for (day, entry), (_, leave) in zip(starts, starts[1:]):
        months = rule.months_to(rule.period_of(date.fromisoformat(day)))
        table = {}
        for position, month in enumerate(months):
            for market in ("sii", "otc"):
                for code, value in revenue[month, market].items():
                    table.setdefault(code, [None] * rule.MONTHS)[position] = value

        def gain(symbol):
            rows, end = prices[symbol], bisect_right(index[symbol], entry)
            if not end or index[symbol][end - 1] != entry:
                return None, False
            last = rows[bisect_right(index[symbol], leave) - 1][1]  # A suspended stock keeps its last price.
            return last / rows[end - 1][1] - 1, end > 1 and rows[end - 1][1] / rows[end - 2][1] - 1 > 0.095
        pool = []
        for symbol in prices:
            end = bisect_right(index[symbol], day)
            if symbol == "0050.TW" or end < rule.BARS or index[symbol][end - 1] != day:
                continue
            rows = prices[symbol][end - rule.BARS:end]
            found = rule.features([row[1] for row in rows], table.get(symbol.split(".")[0]) or [])
            value, locked = gain(symbol)
            if found and value is not None:
                pool.append((median(row[2] for row in rows[-60:]), {"symbol": symbol, "gain": value, "locked": locked, "rows": rows, **found}))
        pool.sort(key=lambda item: -item[0])
        chosen = [{**{key: value for key, value in row.items() if key != "rows"}, **chart_signals(row["rows"])} for _, row in pool[:rule.UNIVERSE]]
        result.append({"day": day, "stocks": rule.rank(chosen), "etf": gain("0050.TW")[0]})
    return result


def simulate(periods, order, picks=rule.PICKS):
    held, rows = set(), []
    for period in periods:
        stocks = period["stocks"]
        average = mean(row["gain"] for row in stocks)
        ordered = order(stocks)
        every = isinstance(ordered, tuple)  # A yes/no signal has no order: buy every stock that shows it.
        chosen = [row for row in ordered if not row["locked"]][:None if every else picks]
        if not chosen:
            continue
        now = {row["symbol"] for row in chosen}
        cost, held = rule.COST * (1 - len(now & held) / len(now)), now
        rows.append({"day": period["day"], "net": mean(row["gain"] for row in chosen) - cost, "average": average, "etf": period["etf"], "beat": mean(row["gain"] > average for row in chosen)})
    return rows


def summary(rows) -> dict:
    def versus(key):
        gaps = [row["net"] - row[key] for row in rows]
        return {"monthly_pct": round(mean(gaps) * 100, 2), "t": round(mean(gaps) / stdev(gaps) * len(gaps) ** 0.5, 2), "months_won_pct": round(mean(gap > 0 for gap in gaps) * 100)}
    worth = peak = 1.0
    fall = 0.0
    for row in rows:
        worth *= 1 + row["net"]
        peak = max(peak, worth)
        fall = min(fall, worth / peak - 1)
    return {"months": len(rows), "vs_average": versus("average"), "vs_0050": versus("etf"), "pick_beats_average_pct": round(mean(row["beat"] for row in rows) * 100, 1), "worst_fall_pct": round(fall * 100)}


def yearly(rows) -> dict:
    years = {}
    for row in rows:
        total = years.setdefault(row["day"][:4], {"list": 1.0, "average": 1.0, "etf": 1.0})
        for key, source in (("list", "net"), ("average", "average"), ("etf", "etf")):
            total[key] *= 1 + row[source]
    return {year: {key: round((value - 1) * 100) for key, value in total.items()} for year, total in years.items()}


def by(key):
    return lambda rows: sorted(rows, key=lambda row: (-row[key], -row["score"]))


def tilt(key):
    """The rule plus a chart signal as an equal-sized bonus."""
    return lambda rows: sorted(rows, key=lambda row: (-(row["score"] + 10 * row[key]), row["symbol"]))


def signal(key):
    return lambda rows: tuple(row for row in rows if row[key] > 0)


def only(key):
    return lambda rows: [row for row in rows if row[key] > 0]


METHODS = {"營收動能＋接近一年新高": lambda rows: rows, "只看營收動能": lambda rows: sorted(rows, key=lambda row: -(row["score"] - 50 * _place(rows, "high")[row["symbol"]])),
           "只看接近一年新高": by("high"), "MACD 黃金交叉": signal("macd_cross"), "MACD 柱狀體強度": by("macd_strength"), "KD 黃金交叉": signal("kd_cross"), "紅 K 吞噬": signal("engulfing"), "錘子線": signal("hammer"),
           "本方法＋MACD 黃金交叉": tilt("macd_cross"), "本方法，只留 MACD 多頭": only("macd_above_zero"), "本方法＋KD 黃金交叉": tilt("kd_cross"), "本方法＋紅 K 吞噬": tilt("engulfing")}


def _place(rows, key):
    return {row["symbol"]: place / max(len(rows) - 1, 1) for place, row in enumerate(sorted(rows, key=lambda row: (row[key], row["symbol"])))}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", required=True)
    folder = parser.parse_args().cache
    os.makedirs(folder, exist_ok=True)
    prices, revenue = cached(folder, "prices", load_prices), cached(folder, "revenue", load_revenue)
    periods = sections(prices, revenue)
    split = int(len(periods) * SPLIT)
    # The last early month ends where the later part starts, so nothing overlaps.
    methods = {name: {"early": summary(simulate(periods[:split], order)), "late": summary(simulate(periods[split:], order))} for name, order in METHODS.items()}
    draw = random.Random(0)
    lucky = [mean(row["net"] - row["average"] for row in simulate(periods[split:], lambda rows: draw.sample(rows, len(rows)))) * 100 for _ in range(200)]
    main_rows = simulate(periods, METHODS["營收動能＋接近一年新高"])
    late = methods["營收動能＋接近一年新高"]["late"]
    report = {"run_at": datetime.now(TAIPEI).isoformat(timespec="seconds"),
              "summary": {"from": periods[0]["day"], "split": periods[split]["day"], "to": prices["0050.TW"][-1][0], "late": late, "yearly": yearly(main_rows),
                          "random_monthly_pct": round(mean(lucky), 2), "random_range_pct": [round(sorted(lucky)[4], 2), round(sorted(lucky)[-5], 2)]},
              "methods": methods, "sizes": {str(size): summary(simulate(periods[split:], METHODS["營收動能＋接近一年新高"], size)) for size in (3, 5, 10, 20, 30, 50)},
              "limits": ["已下市公司可能沒有完整納入，結果可能偏樂觀", "選定組合前已看過「接近新高」在後段的表現，後段不算完全沒看過", "每檔等權重，扣約 0.6% 來回成本，未計滑價", "公開資訊觀測站的歷史營收可能含事後更正"]}
    with open(OUTPUT, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=1)
    print(json.dumps(report["summary"], ensure_ascii=False))
    for name, row in methods.items():
        print(f"{name:14s}", " | ".join(f"{part} {row[part]['vs_average']} pick={row[part]['pick_beats_average_pct']}" for part in ("early", "late")))
    for size, row in report["sizes"].items():
        print("top", size, row)


if __name__ == "__main__":
    main()
