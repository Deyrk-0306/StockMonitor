"""Read-only private ledger estimates from public, already-stored quote metadata.

No network, market refresh, FX conversion, historical NAV, or persisted private
valuation. Missing/stale/mismatched quotes never become zero-valued assets.
"""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path

if __package__:
    from . import ledger_store, market_store, research_store
else:
    import ledger_store, market_store, research_store

MAX_POSITIONS = 40
MAX_FETCH_AGE = 300
MAX_PRICE_AGE = 7 * 86400


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def read_quotes(symbols, *, path=None):
    """Read a single SQLite snapshot transaction; never initialize a source DB."""
    target = Path(path or research_store.DB_PATH).resolve()
    if not symbols or not target.is_file():
        return {}
    results = {}
    with closing(sqlite3.connect(target.as_uri()+"?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_snapshots'").fetchone():
            return {}
        for symbol in dict.fromkeys(symbols):
            row = db.execute("""SELECT id,symbol,range_value,source_url,checked_at,
                json_extract(payload_json,'$.chart.result[0].meta') AS meta_json,
                json_extract(payload_json,'$.chart.error') AS chart_error,
                json_array_length(json_extract(payload_json,'$.chart.result')) AS result_count
                FROM market_snapshots WHERE symbol=? AND interval='1d'
                ORDER BY checked_at DESC,id DESC LIMIT 1""", (symbol,)).fetchone()
            if row:
                item = dict(row)
                raw_meta = item.pop("meta_json")
                try:
                    item["meta"] = json.loads(raw_meta) if isinstance(raw_meta, str) else None
                except json.JSONDecodeError:
                    item["meta"] = None
                if item.pop("chart_error") is not None or item.pop("result_count") != 1:
                    item["meta"] = None
                results[symbol] = item
    return results


def _price(symbol, currency, quote, last_event_date, now):
    if quote is None:
        return {"status": "quote_missing", "price": None}
    if not isinstance(quote, dict):
        return {"status": "symbol_or_metadata_invalid", "price": None}
    meta = quote.get("meta")
    source = {"snapshot_id": quote.get("id"), "fetched_at": quote.get("checked_at"), "source_url": None, "price_asof": None}
    def result(status, price=None):
        return {"status": status, "price": price, "source": source}
    if not isinstance(meta, dict) or meta.get("symbol") != symbol or quote.get("symbol") != symbol:
        return result("symbol_or_metadata_invalid")
    try:
        expected = market_store.source_url(symbol, quote.get("range_value"), "1d")
    except (ValueError, TypeError):
        return result("source_invalid")
    if quote.get("source_url") != expected:
        return result("source_invalid")
    source["source_url"] = expected
    if meta.get("currency") != currency:
        return result("currency_missing_or_mismatch")
    raw, stamp = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0.000001 <= raw <= 1e12 or not math.isfinite(raw):
        return result("price_invalid")
    if isinstance(stamp, bool) or not isinstance(stamp, int):
        return result("price_date_missing")
    try:
        price_at = datetime.fromtimestamp(stamp, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return result("price_date_missing")
    source["price_asof"] = price_at.isoformat()
    fetched = _stamp(quote.get("checked_at"))
    if fetched is None:
        return result("fetch_date_missing")
    fetch_age, price_age = (now-fetched).total_seconds(), (now-price_at).total_seconds()
    if fetch_age < 0 or price_age < 0 or price_at > fetched:
        return result("future_or_inconsistent_date")
    if fetch_age > MAX_FETCH_AGE:
        return result("stale_snapshot")
    if price_age > MAX_PRICE_AGE:
        return result("stale_price")
    if last_event_date and price_at.astimezone(timezone(timedelta(hours=8))).date().isoformat() < last_event_date:
        return result("price_before_position_event")
    return result("usable_snapshot", format(Decimal(str(raw)), "f"))


def build(profile, quotes, *, now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("valuation clock must include timezone")
    rows, totals, exact_values = [], {}, []
    open_positions = [p for p in profile["positions"] if Decimal(p["quantity"]) > 0]
    last_dates = {}
    for record in profile["records"]:
        if not record["voided"] and record["kind"] in {"opening_position", "buy", "sell", "split"}:
            key = record["currency"], record["symbol"]
            last_dates[key] = max(last_dates.get(key, ""), record["date"])
    with localcontext() as ctx:
        ctx.prec = 60
        for index, position in enumerate(open_positions):
            symbol, currency = position["symbol"], position["currency"]
            quote = _price(symbol, currency, quotes.get(symbol), last_dates.get((currency, symbol)), now) if index < MAX_POSITIONS else {"status": "position_limit", "price": None}
            market_value = Decimal(position["quantity"])*Decimal(quote["price"]) if quote["price"] is not None else None
            rows.append({**position, **quote, "market_value": ledger_store._format(market_value) if market_value is not None else None})
            exact_values.append((currency, market_value))
        for currency, balance in profile["balances"].items():
            relevant = [r for r in rows if r["currency"] == currency]
            missing = sum(r["market_value"] is None for r in relevant)
            known = sum((value for cur, value in exact_values if cur == currency and value is not None), Decimal(0))
            cash = Decimal(balance["cash"])
            totals[currency] = {"cash": ledger_store._format(cash), "known_market_value": ledger_store._format(known),
                                "unpriced_count": missing, "position_count": len(relevant), "coverage_complete": missing == 0,
                                "estimated_assets": ledger_store._format(cash+known) if missing == 0 else None}
    return {"version": "ledger-snapshot-valuation-v1", "ledger_revision": profile["revision"], "generated_at": now.isoformat(),
            "status": "empty_ledger" if profile["active_count"] == 0 else "incomplete_snapshot" if any(r["market_value"] is None for r in rows) else "complete_snapshot",
            "positions": rows, "currencies": totals, "position_count": len(rows), "priced_count": sum(r["market_value"] is not None for r in rows),
            "note": "只估已記帳部位與現金，不是券商對帳、即時總資產或歷史NAV／投組報酬。行情僅用既有日線快照中的regularMarketPrice，非adjclose；取得須在5分鐘內，報價時間最多7日，這不是交易日曆或停牌判定。幣別不明／不符、缺價、過期、未來時間、早於部位異動均不計入；缺一檔就不顯示該幣別完整估值。不同幣別不相加，不計外匯損益；公司行動與帳本完整度仍需人工核對。最多讀前40個部位，不會自動抓行情或儲存私人估值。"}


def read(*, path=None, market_path=None, now=None):
    profile = ledger_store.profile(path=path)
    symbols = [p["symbol"] for p in profile["positions"] if Decimal(p["quantity"]) > 0][:MAX_POSITIONS]
    result = build(profile, read_quotes(symbols, path=market_path), now=now)
    if ledger_store.profile(path=path)["revision"] != profile["revision"]:
        raise ledger_store.Conflict("帳本在估值期間已變更，請重新讀取與估值")
    return result
