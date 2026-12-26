"""Revenue momentum near a one-year high: a monthly list of 30, and how each list really did.

The rule came from scripts/momentum_backtest.py, which ranks with the same `features` and `rank`
below. The lists are recorded when they are made, so later results are a genuine forward test.
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.parse
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta
from statistics import median

import requests

from .. import research_store, state_store
from .granville import TAIPEI, finished

PICKS, UNIVERSE, PREFILTER = 30, 300, 600
MONTHS, BARS = 24, 251
RELEASE_DAY = 11  # Companies must publish the previous month's revenue by the 10th.
CHECK_DAYS = 7
LIMIT = 0.115  # Above the 10% daily limit: a data error or a corporate action.
COST = 0.006
REVENUE_URL = "https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{year}_{month}_0.html"
REVENUE_PAGE = "https://mopsov.twse.com.tw/mops/web/t21sc04_ifrs"
QUOTES = {".TW": ("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "Code", "TradeValue"),
          ".TWO": ("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes", "SecuritiesCompanyCode", "TransactionAmount")}
BACKTEST = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "docs", "momentum-backtest.json")


class SourceError(Exception):
    """User-safe source failure."""


# --- rule -----------------------------------------------------------------

def features(closes, revenue) -> dict | None:
    """closes: 251 adjusted closes; revenue: 24 months. Both oldest first and gap free."""
    if len(closes) < BARS or len(revenue) < MONTHS:
        return None
    closes, revenue = closes[-BARS:], revenue[-MONTHS:]
    if any(not value or value <= 0 for value in closes) or any(not value or value <= 0 for value in revenue):
        return None
    if any(abs(b / a - 1) > LIMIT for a, b in zip(closes, closes[1:])):
        return None
    quarter = lambda back: sum(revenue[MONTHS - back - 3:MONTHS - back])
    growth = quarter(0) / quarter(12) - 1
    return {"growth": growth, "peak": quarter(0) / max(quarter(back) for back in range(1, 14)),
            "speedup": growth - (quarter(3) / quarter(15) - 1), "high": closes[-1] / max(closes)}


def rank(rows) -> list[dict]:
    """Average rank: half revenue (three measures), half closeness to the high."""
    size = max(len(rows) - 1, 1)
    scores = {row["symbol"]: 0.0 for row in rows}
    for key, weight in (("growth", 1), ("peak", 1), ("speedup", 1), ("high", 3)):
        values = sorted(row[key] for row in rows)
        for row in rows:  # Equal values share the middle of their places.
            scores[row["symbol"]] += weight * (bisect_left(values, row[key]) + bisect_right(values, row[key]) - 1) / 2 / size
    return [{**row, "score": round(scores[row["symbol"]] / 6 * 100, 1)} for row in sorted(rows, key=lambda item: (-scores[item["symbol"]], item["symbol"]))]


# --- sources --------------------------------------------------------------

def _get(url, timeout=30) -> bytes:
    with requests.get(url, headers={"User-Agent": "StockMonitor/1.4"}, timeout=timeout, allow_redirects=False) as response:
        if response.status_code != 200:
            raise SourceError("官方來源暫時無法讀取")
        return response.content


def parse_revenue(html) -> dict[str, float]:
    rows = {}
    for body in re.findall(r"<tr[^>]*>\s*(<td[^>]*>\s*\d{4}\s*</td>.*?)</tr>", html, re.S | re.I):
        cells = [re.sub(r"<[^>]+>|&nbsp;", "", cell).strip() for cell in re.findall(r"<td[^>]*>(.*?)</td>", body, re.S | re.I)]
        if len(cells) >= 7 and re.fullmatch(r"-?[\d,]+", cells[2]):
            rows[cells[0]] = float(cells[2].replace(",", ""))
    return rows


def period_of(today: date) -> str:
    """Latest month whose revenue every company must already have published."""
    first = today.replace(day=1)
    last = first - timedelta(days=1)
    if today.day < RELEASE_DAY:
        last = last.replace(day=1) - timedelta(days=1)
    return last.strftime("%Y-%m")


def months_to(period, count=MONTHS) -> list[str]:
    year, month = map(int, period.split("-"))
    index = year * 12 + month - 1
    return [f"{value // 12}-{value % 12 + 1:02d}" for value in range(index - count + 1, index + 1)]


def revenue_history(period, *, path=None, get=_get) -> dict[str, list]:
    """24 months per company code. Published months are stored, so only new ones are requested."""
    wanted = [(month, market) for month in months_to(period) for market in ("sii", "otc")]
    with closing(research_store._connect(path or research_store.DB_PATH)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS revenue_history(month TEXT, market TEXT, code TEXT, revenue REAL NOT NULL, PRIMARY KEY(month, market, code))")
        have = {(row[0], row[1]) for row in db.execute("SELECT DISTINCT month, market FROM revenue_history")}

    def load(key):
        month, market = key
        try:
            return key, parse_revenue(get(REVENUE_URL.format(market=market, year=int(month[:4]) - 1911, month=int(month[5:]))).decode("cp950", "ignore"))
        except (SourceError, requests.RequestException):
            return key, {}
    # The newest month is read again: late filers and corrections still arrive.
    missing = [key for key in wanted if key not in have or key[0] == period]
    with ThreadPoolExecutor(3) as workers:
        loaded = list(workers.map(load, missing))
    with closing(research_store._connect(path or research_store.DB_PATH)) as db, db:
        for (month, market), rows in loaded:
            if len(rows) >= 300:
                db.executemany("INSERT OR REPLACE INTO revenue_history VALUES(?,?,?,?)", [(month, market, code, value) for code, value in rows.items()])
        found = {}
        for month, code, value in db.execute("SELECT month, code, revenue FROM revenue_history WHERE month BETWEEN ? AND ?", (wanted[0][0], period)):
            found.setdefault(code, {})[month] = value
        have = {(row[0], row[1]) for row in db.execute("SELECT DISTINCT month, market FROM revenue_history")}
    if any(key not in have for key in wanted):
        raise SourceError("月營收歷史資料不完整，這次不產生名單")
    return {code: [values.get(month) for month in months_to(period)] for code, values in found.items()}


def busiest(limit=PREFILTER, *, get=_get) -> list[str]:
    """Listed companies with the highest trading value on the last session."""
    rows = []
    for suffix, (url, code, value) in QUOTES.items():
        try:
            data = json.loads(get(url))
        except (ValueError, SourceError, requests.RequestException) as exc:
            raise SourceError("交易所成交資料暫時無法讀取") from exc
        for row in data:
            amount = str(row.get(value) or "").replace(",", "")
            if re.fullmatch(r"[1-9]\d{3}", str(row.get(code) or "")) and re.fullmatch(r"\d+(\.\d+)?", amount):
                rows.append((float(amount), row[code] + suffix))
    if len(rows) < 1000:
        raise SourceError("交易所成交資料不完整")
    return [symbol for _, symbol in sorted(rows, reverse=True)[:limit]]


def price_history(symbols, fetch, now=None) -> dict[str, list[dict]]:
    """Daily rows with the adjusted close. Only public tickers are sent."""
    def load(symbol):
        try:
            result = fetch(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol, safe='')}?range=2y&interval=1d")["chart"]["result"][0]
            quote, adjusted = result["indicators"]["quote"][0], result["indicators"]["adjclose"][0]["adjclose"]
            rows = [{"date": datetime.fromtimestamp(stamp, TAIPEI).date().isoformat(), "close": close, "adjusted": adj, "value": close * (volume or 0)}
                    for stamp, close, adj, volume in zip(result["timestamp"], quote["close"], adjusted, quote["volume"], strict=True) if close and adj]
            return symbol, finished(rows, now)
        except Exception:
            return symbol, []
    with ThreadPoolExecutor(6) as workers:
        return {symbol: rows for symbol, rows in workers.map(load, symbols) if rows}


# --- list and forward record ----------------------------------------------

def select(prices, revenue, names) -> tuple[str, list[dict]]:
    """The most traded companies of the last 60 sessions, ranked."""
    latest = max(rows[-1]["date"] for rows in prices.values())
    pool = []
    for symbol, rows in prices.items():
        found = features([row["adjusted"] for row in rows], revenue.get(symbol.split(".")[0]) or []) if rows[-1]["date"] == latest else None
        if found:
            pool.append((median(row["value"] for row in rows[-60:]), {"symbol": symbol, "name": names.get(symbol, symbol), "close": rows[-1]["close"], **found}))
    pool.sort(key=lambda item: (-item[0], item[1]["symbol"]))
    return latest, rank([row for _, row in pool[:UNIVERSE]])


def outcome(record, prices, *, final=False) -> dict | None:
    """Return of the list against its own universe and 0050, bought at the first close after the list."""
    def gain(symbol):
        rows = prices.get(symbol) or []
        start = next((index for index, row in enumerate(rows) if row["date"] > record["as_of"]), None)
        if not start or start >= len(rows) - 1:
            return None
        if rows[start]["adjusted"] / rows[start - 1]["adjusted"] - 1 > 0.095:
            return "locked"  # Limit up: it could not realistically be bought.
        return rows[-1]["adjusted"] / rows[start]["adjusted"] - 1
    everyone = {symbol: gain(symbol) for symbol in record["universe"]}
    values = [value for value in everyone.values() if isinstance(value, float)]
    mine = [everyone[row["symbol"]] for row in record["items"] if isinstance(everyone.get(row["symbol"]), float)]
    fund = gain("0050.TW")
    if len(values) < len(everyone) * 0.8 or not mine or not isinstance(fund, float):
        return None
    average = sum(values) / len(values)
    percent = lambda value: round(value * 100, 2)
    return {"through": max(rows[-1]["date"] for rows in prices.values()), "final": final, "list_pct": percent(sum(mine) / len(mine) - COST), "average_pct": percent(average),
            "etf_pct": percent(fund), "beat_average": sum(value > average for value in mine), "counted": len(mine), "locked": sum(everyone.get(row["symbol"]) == "locked" for row in record["items"])}


def backtest_summary(path=BACKTEST) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)["summary"]
    except (OSError, ValueError, KeyError):
        return None


def records(path=None) -> list[dict]:
    with closing(state_store.connect(path)) as db:
        return [{"period": row[0], "created_at": row[1], **json.loads(row[2])} for row in db.execute("SELECT period, created_at, body FROM momentum ORDER BY period DESC")]


def public(rows) -> dict:
    """What the page and the agent may see: the current list and past results."""
    current = {key: value for key, value in rows[0].items() if key != "universe"}
    return {"status": "done", **current, "history": [{"period": row["period"], "as_of": row["as_of"], "outcome": row.get("outcome")} for row in rows], "backtest": backtest_summary()}


class Monthly:
    """Makes one list a month in the background and checks the recorded ones weekly."""

    def __init__(self):
        self.lock, self.running, self.label, self.error = threading.Lock(), False, "", None

    def read(self, *, path=None, now=None) -> dict:
        rows = records(path)
        with self.lock:
            extra = {"updating": self.running, "label": self.label, "error": self.error}
        if not rows:
            return {"status": "running" if extra["updating"] else "error" if extra["error"] else "none", **extra, "backtest": backtest_summary()}
        return {**public(rows), **extra, "outdated": rows[0]["period"] != period_of(self._today(now))}

    @staticmethod
    def _today(now=None):
        return (now or datetime.now(TAIPEI)).astimezone(TAIPEI).date()

    def due(self, rows, now=None) -> bool:
        today = self._today(now)
        if not rows or rows[0]["period"] != period_of(today):
            return True
        checked = rows[0].get("checked_on") or rows[0]["created_at"][:10]
        return (today - date.fromisoformat(checked)).days >= CHECK_DAYS

    def start(self, fetch, *, path=None, research_path=None, now=None, get=_get, wait=False) -> dict:
        with self.lock:
            if self.running or not self.due(records(path), now):
                begin = False
            else:
                begin = self.running = True
                self.error, self.label = None, "讀取月營收"
        if begin:
            worker = threading.Thread(target=self._work, args=(fetch, path, research_path, now, get), daemon=True)
            worker.start()
            if wait:
                worker.join()
        return self.read(path=path, now=now)

    def _work(self, fetch, path, research_path, now, get):
        try:
            self.update(fetch, path=path, research_path=research_path, now=now, get=get)
        except SourceError as exc:
            self.error = str(exc)
        except Exception:
            self.error = "名單沒有更新完成，之前的紀錄沒有變動"
            raise
        finally:
            with self.lock:
                self.running, self.label = False, ""

    def update(self, fetch, *, path=None, research_path=None, now=None, get=_get) -> None:
        today, rows = self._today(now), records(path)
        period = period_of(today)
        fresh = not rows or rows[0]["period"] != period
        revenue = revenue_history(period, path=research_path, get=get) if fresh else {}
        self.label = "讀取成交與股價"
        wanted = busiest(get=get) if fresh else []
        open_row = next((row for row in rows if not (row.get("outcome") or {}).get("final")), None)
        tracked = open_row["universe"] + ["0050.TW"] if open_row else []
        prices = price_history(list(dict.fromkeys(wanted + tracked)), fetch, now)
        if fresh and sum(symbol in prices for symbol in wanted) < len(wanted) * 0.9:
            raise SourceError("行情來源暫時無法讀取，這次不產生名單")
        if open_row:
            result = outcome(open_row, prices, final=fresh)
            if result:
                open_row["outcome"] = result
            open_row["checked_on"] = today.isoformat()
            self._save(open_row, path)
        if fresh:
            self.label = "排名"
            names = _names(research_path)
            as_of, ranked = select({symbol: prices[symbol] for symbol in wanted if symbol in prices}, revenue, names)
            if len(ranked) < UNIVERSE * 0.8:
                raise SourceError("資料完整的公司太少，這次不產生名單")
            self._save({"period": period, "created_at": state_store.now_iso(), "as_of": as_of, "items": ranked[:PICKS], "universe": [row["symbol"] for row in ranked]}, path)

    @staticmethod
    def _save(row, path):
        body = {key: value for key, value in row.items() if key not in ("period", "created_at")}
        with closing(state_store.connect(path)) as db:
            db.execute("INSERT OR REPLACE INTO momentum VALUES(?,?,?)", (row["period"], row["created_at"], json.dumps(body, ensure_ascii=False)))


def _names(path=None) -> dict[str, str]:
    with closing(research_store._connect(path or research_store.DB_PATH)) as db:
        if not research_store._has_table(db, "universe_members"):
            return {}
        return {row[0]: row[1] for row in db.execute("SELECT symbol, name FROM universe_members WHERE snapshot_id IN (SELECT MAX(id) FROM universe_snapshots GROUP BY market)")}
