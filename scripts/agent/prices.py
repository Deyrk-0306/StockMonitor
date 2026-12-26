"""Latest price with a deterministic cross-source check."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from .. import market_store, official_price_store

LABELS = {"match": "Yahoo 與證交所收盤價相符", "mismatch": "Yahoo 與證交所收盤價不符，不採用",
          "single": "只有 Yahoo 單一來源，未交叉核對", "unavailable": "查不到價格"}


def plain(value) -> str:
    """12345.67 as written; :g would round it to 12345.7 and turn a million into 1e+06."""
    return format(Decimal(str(round(value, 4))).normalize(), "f")


def compare(yahoo_rows, official_rows) -> dict:
    """Compare the latest trading day both sources published, at 2 decimals."""
    official = {row["date"]: row["close"] for row in official_rows or [] if row.get("close") is not None}
    if not yahoo_rows:
        return {"status": "unavailable", "checked_date": None}
    for row in reversed(yahoo_rows):
        if row["date"] in official:
            mine = Decimal(str(row["close"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            theirs = Decimal(str(official[row["date"]]))
            return {"status": "match" if mine == theirs else "mismatch", "checked_date": row["date"],
                    "yahoo_close": float(mine), "official_close": float(theirs)}
    return {"status": "single", "checked_date": None}


def daily_rows(payload) -> list[dict]:
    result = payload["chart"]["result"][0]
    zone = ZoneInfo(result.get("meta", {}).get("exchangeTimezoneName") or "UTC")
    quote = result["indicators"]["quote"][0]
    return [{"date": datetime.fromtimestamp(stamp, zone).date().isoformat(), "close": close,
             "volume": (quote.get("volume") or [None] * len(quote["close"]))[index]}
            for index, (stamp, close) in enumerate(zip(result.get("timestamp") or [], quote["close"]))
            if close is not None and math.isfinite(close) and close > 0]  # A zero is a missing price, never a crash.


def latest(symbol, fetch_yahoo, fetch_official, *, path=None, now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    empty = {"symbol": symbol, "status": "unavailable", "label": LABELS["unavailable"], "price": None, "change_pct": None, "as_of": None}
    try:
        payload = market_store.get_chart(symbol, "1mo", "1d", fetch_yahoo, path=path, now=now)
        rows = daily_rows(payload)
    except Exception:
        return empty
    if not rows:
        return empty
    official = None
    if re.fullmatch(r"\d{4}\.TW", symbol):
        month = rows[-1]["date"][:7]
        previous = (datetime.fromisoformat(month + "-01") - timedelta(days=1)).strftime("%Y-%m")
        for candidate in (month, previous):
            try:
                official = official_price_store.refresh(symbol, candidate, True, fetch_official, path=path)
            except Exception:
                try:
                    official = official_price_store.read(symbol, candidate, path=path)
                except Exception:
                    official = None
            if official and compare(rows, official.get("rows"))["status"] in {"match", "mismatch"}:
                break
    check = compare(rows, (official or {}).get("rows"))
    last, before = rows[-1], rows[-2] if len(rows) > 1 else None
    usable = check["status"] in {"match", "single"}
    meta, cache = payload["chart"]["result"][0].get("meta", {}), payload.get("cache", {})
    return {"symbol": symbol, "status": check["status"], "label": LABELS[check["status"]], "check": check,
            "price": round(last["close"], 4) if usable else None,
            "previous_close": round(before["close"], 4) if usable and before else None,
            "change_pct": round((last["close"] / before["close"] - 1) * 100, 2) if usable and before and before["close"] else None,
            "currency": meta.get("currency") or ("TWD" if symbol.endswith((".TW", ".TWO")) else "USD"),
            "as_of": last["date"], "fetched_at": cache.get("fetched_at"), "cached": cache.get("status") == "stale",
            "url": f"https://finance.yahoo.com/quote/{symbol}", "official_url": (official or {}).get("source_url")}
