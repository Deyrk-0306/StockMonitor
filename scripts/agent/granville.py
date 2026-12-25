"""Granville's eight moving-average rules, the same ones the page shows.

`signals` mirrors granvilleSignals() in index.html; a test compares the two.
"""

from __future__ import annotations

import json
import os
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone

from .. import research_store

TAIPEI = timezone(timedelta(hours=8))
RULES = ("買 1 均線止跌後向上突破", "買 2 上升趨勢中跌破再收復", "買 3 回測上升均線後反彈", "買 4 負乖離過大",
         "賣 5 均線轉弱後向下跌破", "賣 6 下降趨勢中突破再跌回", "賣 7 反彈下降均線後受阻", "賣 8 正乖離過大")
# Buy 4 is a falling price far below its average, so a scan for candidates leaves it out.
ENTRY_RULES = (2, 1, 3)
POOL = 300
BACKTEST = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "docs", "granville-backtest.json")


def signals(closes, period=200, *, extreme=10.0, touch=1.0) -> dict | None:
    span, flat, need = 5, 0.2, period + 10
    if len(closes) < need or any(value is None or value <= 0 for value in closes[-need:]):
        return None
    average = lambda back: sum(closes[len(closes) - back - period:len(closes) - back]) / period
    ma = [average(back) for back in range(11)]  # ma[0] is today
    c, prev, before = closes[-1], closes[-2], closes[-3]
    m, mp, mb = ma[:3]
    slope, prior, bias = (m / ma[5] - 1) * 100, (ma[5] / ma[10] - 1) * 100, (c / m - 1) * 100
    up, down = slope > flat, slope < -flat
    cross_up, cross_down = prev <= mp and c > m, prev >= mp and c < m
    recent = [(closes[-1 - back], ma[back]) for back in range(2, span + 1)]
    had_above, had_below = any(x > y for x, y in recent), any(x < y for x, y in recent)
    matches = (cross_up and prior < -flat and slope >= -flat, cross_up and up and prior > flat and had_above,
               up and before > mb and prev > mp and c > m and prev < before and c > prev and (prev / mp - 1) * 100 <= touch, bias <= -extreme,
               cross_down and prior > flat and slope <= flat, cross_down and down and prior < -flat and had_below,
               down and before < mb and prev < mp and c < m and prev > before and c < prev and (1 - prev / mp) * 100 <= touch, bias >= extreme)
    return {"rules": [index + 1 for index, hit in enumerate(matches) if hit], "close": c, "ma": m, "slope_pct": slope, "bias_pct": bias,
            "direction": "上升" if up else "下降" if down else "走平"}


def track_record(rule, period, horizon=60, *, path=BACKTEST) -> dict | None:
    """Out-of-sample result of this signal, from scripts/granville_backtest.py."""
    try:
        with open(path, encoding="utf-8") as handle:
            report = json.load(handle)
        row = next(row for row in report["all"] if (row["rule"], row["period"], row["horizon"]) == (rule, period, horizon))
        return {"期間": f"{report['split']} 到 {report['to']}", "訊號次數": row["late"]["signals"], "持有交易日": horizon,
                "贏過同批股票平均的比例百分比": row["late"]["beat_rate_pct"]}
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return None


def pool(limit=POOL, *, path=None) -> list[dict]:
    """Largest profitable listed companies in the latest stored statements."""
    path = path or research_store.DB_PATH
    if not os.path.exists(path):
        return []
    found = {}
    with closing(research_store._connect(path)) as db:
        if not all(research_store._has_table(db, table) for table in ("fundamental_rows", "universe_members")):
            return []
        names = {row["symbol"]: row["name"] for row in db.execute("SELECT symbol, name FROM universe_members WHERE snapshot_id IN (SELECT MAX(id) FROM universe_snapshots GROUP BY market)")}
        rows = db.execute("""SELECT symbol, values_json FROM fundamental_rows WHERE snapshot_id IN
            (SELECT MAX(id) FROM fundamental_snapshots WHERE dataset LIKE 'income%' AND record_count > 0 GROUP BY market, dataset)""")
        for row in rows:
            profit = json.loads(row["values_json"]).get("net_profit")
            if profit and profit > 0 and row["symbol"] in names:
                found[row["symbol"]] = max(profit, found.get(row["symbol"], 0))
    return [{"symbol": symbol, "name": names[symbol]} for symbol in sorted(found, key=lambda key: -found[key])[:limit]]


def finished(rows, now=None) -> list[dict]:
    """Drop today's bar until the Taiwan close is final."""
    now = (now or datetime.now(TAIPEI)).astimezone(TAIPEI)
    cutoff = now.date().isoformat() if (now.hour, now.minute) < (14, 0) else (now.date() + timedelta(days=1)).isoformat()
    return [row for row in rows if row["date"] < cutoff]


def history(symbols, fetch, range_value="2y", now=None) -> dict[str, list[dict]]:
    """Daily closes, one request per ticker, from the same endpoint the page uses.

    Yahoo's multi-ticker endpoint silently omits trading days, which corrupts the averages.
    """
    def load(symbol):
        try:
            result = fetch(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol, safe='')}?range={range_value}&interval=1d")["chart"]["result"][0]
            stamps, closes = result["timestamp"], result["indicators"]["quote"][0]["close"]
        except Exception:
            return symbol, []
        if len(stamps) != len(closes):
            return symbol, []
        return symbol, finished([{"date": datetime.fromtimestamp(stamp, TAIPEI).date().isoformat(), "close": close} for stamp, close in zip(stamps, closes)], now)
    with ThreadPoolExecutor(6) as workers:
        return {symbol: rows for symbol, rows in workers.map(load, symbols) if rows}


def scan(companies, closes, period, *, wanted=3) -> dict:
    """Never pads: fewer than `wanted` results means fewer signals. A gap in the closes is not judged."""
    latest = max((rows[-1]["date"] for rows in closes.values() if rows), default=None)
    checked, hits = 0, []
    for row in companies:
        days = closes.get(row["symbol"]) or []
        result = signals([day["close"] for day in days], period) if days and days[-1]["date"] == latest else None
        if result is None:
            continue
        checked += 1
        entry = next((rule for rule in ENTRY_RULES if rule in result["rules"]), None)
        if entry and not any(rule > 4 for rule in result["rules"]):
            hits.append({**row, **result, "rule": entry, "as_of": latest})
    hits.sort(key=lambda item: (ENTRY_RULES.index(item["rule"]), abs(item["bias_pct"])))
    return {"items": hits[:wanted], "checked": checked, "matched": len(hits), "as_of": latest, "period": period}
