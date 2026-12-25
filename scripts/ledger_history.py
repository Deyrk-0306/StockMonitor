"""Local, retrospective TWD asset reconstruction, never performance or a datafeed.

Only exact-date closes from one saved daily snapshot per symbol are used. No
carry-forward, adjusted close, FX conversion, network, or private persistence.
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path

if __package__:
    from . import ledger_store, ledger_valuation, market_store, research_store, ledger_action_review, official_price_store
else:
    import ledger_store, ledger_valuation, market_store, research_store, ledger_action_review, official_price_store

TAIPEI = timezone(timedelta(hours=8))
MAX_DAYS = 90
MAX_SYMBOLS = 40
NOTE = ("僅重建本帳本已記錄的TWD資產，非券商總資產、正式NAV或報酬率。"
        "使用事後保存的Yahoo日線close，不是當時已可取得的資訊；不使用adjclose或成本補價。"
        "近90個已結束日曆日，缺當日價格就留空，不推定休市或以前價補值。"
        "來源或帳本有拆併股時停用該股票估值，避免調整價格與原股數混用；"
        "未驗證所有股票股利、減資或配息完整度。入出金與換匯分列，資產增加不等於獲利。"
        "USD等非TWD紀錄不合併；不計歷史匯率、TWR、IRR或含息基準。")


def read_sources(symbols, *, path=None):
    """Read all selected public payloads in one transaction without creating DBs."""
    target = Path(path or research_store.DB_PATH).resolve()
    if not symbols or not target.is_file():
        return {}
    results = {}
    with closing(sqlite3.connect(target.as_uri()+"?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_snapshots'").fetchone():
            return {}
        for symbol in symbols[:MAX_SYMBOLS]:
            row = db.execute("""SELECT id,symbol,range_value,source_url,checked_at,payload_json
                FROM market_snapshots WHERE symbol=? AND interval='1d'
                ORDER BY checked_at DESC,id DESC LIMIT 1""", (symbol,)).fetchone()
            if row:
                value = dict(row)
                raw = value.pop("payload_json")
                try:
                    value["payload"] = json.loads(raw) if len(raw.encode()) <= 20_000_000 else None
                except (json.JSONDecodeError, AttributeError):
                    value["payload"] = None
                results[symbol] = value
    return results


def _series(symbol, source, now):
    if not re.fullmatch(r"[0-9A-Z]{4,8}\.(TW|TWO)", symbol):
        return {}, "unsupported_taiwan_symbol", None
    if source is None:
        return {}, "source_missing", None
    info = {"symbol": symbol, "snapshot_id": source.get("id"), "source_url": None,
            "fetched_at": source.get("checked_at"), "status": "source_invalid"}
    try:
        expected = market_store.source_url(symbol, source.get("range_value"), "1d")
        if source.get("symbol") != symbol or source.get("source_url") != expected:
            raise ValueError()
        fetched = ledger_valuation._stamp(source.get("checked_at"))
        if fetched is None or fetched > now:
            raise ValueError()
        info["source_url"] = expected
        payload = source["payload"]
        if payload["chart"].get("error") is not None or len(payload["chart"]["result"]) != 1:
            raise ValueError()
        meta = payload["chart"]["result"][0]["meta"]
        if meta.get("symbol") != symbol or meta.get("currency") != "TWD" or meta.get("exchangeTimezoneName") != "Asia/Taipei" or meta.get("dataGranularity") != "1d":
            raise ValueError()
        bars = market_store.normalize(symbol, payload)
        if len(bars) > 2000:
            raise ValueError()
        events = market_store.normalize_events(payload)
        prices = {}
        for stamp, _open, _high, _low, close, _volume, _adj in bars:
            moment = datetime.fromtimestamp(stamp, timezone.utc)
            # Never admit a bar whose timestamp is after the source was fetched.
            if moment > fetched:
                raise ValueError()
            day = moment.astimezone(TAIPEI).date().isoformat()
            if day in prices:
                raise ValueError()
            prices[day] = Decimal(str(close)) if close is not None and 0 < close <= 1e12 else None
        splits = [event for event in events if event["kind"] == "splits"]
        info["split_events_total"] = len(splits)
        info["split_events_truncated"] = len(splits) > 80
        info["split_events"] = splits[:80]
        if info["split_events"]:
            info["status"] = "split_adjustment_unresolved"
            return {}, info["status"], info
        info.update(status="saved_daily_close", first_date=min(prices, default=None), last_date=max(prices, default=None))
        return prices, info["status"], info
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, OverflowError, OSError):
        return {}, "source_invalid", info


def build(profile, sources, *, now=None, official=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("history clock must include timezone")
    official = official or {}
    annotations = [{"symbol": snapshot["symbol"], "date": row["date"], "annotation": row["annotation"], "snapshot_id": snapshot["snapshot_id"]}
                   for snapshot in official.values() if snapshot["status"] == "saved_official_month" for row in snapshot["rows"] if row["annotation"]]
    flagged_symbols = {r["symbol"] for r in annotations}
    check_counts = {}
    records = [r for r in profile["records"] if not r["voided"]]
    symbols = sorted({r["symbol"] for r in records if r["currency"] == "TWD" and r["kind"] in {"opening_position", "buy", "sell", "split"}})
    split_symbols = {r["symbol"] for r in records if r["kind"] == "split" and r["currency"] == "TWD"}
    prices, statuses, evidence = {}, {}, []
    for index, symbol in enumerate(symbols):
        if index >= MAX_SYMBOLS:
            prices[symbol], statuses[symbol] = {}, "symbol_limit"
            continue
        series, status, info = _series(symbol, sources.get(symbol), now)
        prices[symbol], statuses[symbol] = series, status
        if symbol in split_symbols:
            prices[symbol], statuses[symbol] = {}, "ledger_split_unresolved"
            if info:
                info["status"] = statuses[symbol]
        if info:
            evidence.append(info)
    end = now.astimezone(TAIPEI).date()-timedelta(days=1)
    first = min((r["date"] for r in records), default=None)
    start = max(end-timedelta(days=MAX_DAYS-1), datetime.fromisoformat(first).date()) if first else end
    days = []
    has_twd = any(r["currency"] == "TWD" or r.get("to_currency") == "TWD" for r in records)
    with localcontext() as ctx:
        ctx.prec = 60
        for offset in range((end-start).days+1 if first and has_twd else 0):
            day = (start+timedelta(days=offset)).isoformat()
            subset = [r for r in records if r["date"] <= day]
            state = ledger_store.summarize(subset)
            balance = state["balances"].get("TWD")
            # A TWD book may begin later than an excluded USD record.
            if balance is None:
                continue
            opening = state["history_scope"]
            unknown_cash = opening["mode"] == "from_opening_snapshot" and "TWD" not in opening["opening_cash_currencies"]
            missing, value, price_checks = [], Decimal(0), []
            for position in state["positions"]:
                if position["currency"] != "TWD" or Decimal(position["quantity"]) == 0:
                    continue
                symbol = position["symbol"]
                price = prices.get(symbol, {}).get(day)
                reason = statuses.get(symbol) if statuses.get(symbol) != "saved_daily_close" else "daily_close_missing"
                checked_price, check = official_price_store.compare_close(symbol, day, price, official, flagged_symbols)
                price_checks.append(check)
                check_counts[check["status"]] = check_counts.get(check["status"], 0)+1
                if price is not None:
                    price = checked_price
                    if price is None:
                        reason = check["status"]
                if price is None:
                    missing.append({"symbol": symbol, "reason": reason})
                else:
                    value += Decimal(position["quantity"])*price
            cash = Decimal(balance["cash"])
            flow = sum((Decimal(r["amount"])*(1 if r["kind"] == "deposit" else -1) for r in subset if r["date"] == day and r["currency"] == "TWD" and r["kind"] in {"deposit", "withdraw"}), Decimal(0))
            fx_in = sum((Decimal(r["to_amount"]) for r in subset if r["date"] == day and r["kind"] == "fx" and r["to_currency"] == "TWD"), Decimal(0))
            fx_out = sum((Decimal(r["amount"]) for r in subset if r["date"] == day and r["kind"] == "fx" and r["currency"] == "TWD"), Decimal(0))
            activity = {}
            for record in subset:
                if record["date"] == day and (record["currency"] == "TWD" or record.get("to_currency") == "TWD"):
                    activity[record["kind"]] = activity.get(record["kind"], 0)+1
            days.append({"date": day, "cash": ledger_store._format(cash) if not unknown_cash else None,
                         "known_market_value": ledger_store._format(value), "assets": ledger_store._format(cash+value) if not missing and not unknown_cash else None,
                         "net_external_flow": ledger_store._format(flow), "fx_in": ledger_store._format(fx_in), "fx_out": ledger_store._format(fx_out),
                         "missing": missing, "opening_cash_unknown": unknown_cash, "activity_counts": activity, "price_checks": price_checks})
        flows = {key: ledger_store._format(sum((Decimal(day[key]) for day in days), Decimal(0))) for key in ["net_external_flow", "fx_in", "fx_out"]}
    return {"version": "ledger-history-v1", "ledger_revision": profile["revision"], "generated_at": now.isoformat(), "currency": "TWD",
            "status": "empty_ledger" if not records else "no_completed_days" if not days else "reconstructed_subset",
            "first_record_date": first, "start_date": days[0]["date"] if days else None, "end_date": days[-1]["date"] if days else None,
            "day_count": len(days), "priced_day_count": sum(d["assets"] is not None for d in days), "days": days,
            "excluded_currencies": sorted({r["currency"] for r in records if r["currency"] != "TWD"} | {r["to_currency"] for r in records if r.get("to_currency") and r["to_currency"] != "TWD"}),
            "sources": [{k: v for k, v in source.items() if k != "split_events"} for source in evidence],
            "price_crosscheck": {"version": "twse-close-crosscheck-v1", "counts": check_counts, "annotations": annotations,
                                 "sources": [{k: v for k, v in snapshot.items() if k not in {"rows", "note"}} for snapshot in official.values()],
                                 "note": "只讀本機已保存官方月資料，未自動抓取。已載入月份需有同日有效官方價；Yahoo四捨五入至官方公布的2位小數後比較，相符者採官方價，差異／缺官方價留空。有非空註記的股票整段待核對。相符不代表公司行動、股數、配息或整體績效已驗證；未載入官方月份仍是未交叉核對的Yahoo估計。"},
            "action_review": ledger_action_review.compare(records, evidence, today=now.astimezone(TAIPEI).date().isoformat()),
            "symbol_statuses": statuses, "period_flows": flows, "note": NOTE}


def read(*, path=None, market_path=None, now=None):
    clock = now or datetime.now(timezone.utc)
    profile = ledger_store.profile(path=path)
    symbols = sorted({r["symbol"] for r in profile["records"] if not r["voided"] and r["currency"] == "TWD" and r["kind"] in {"opening_position", "buy", "sell", "split"}})[:MAX_SYMBOLS]
    end = clock.astimezone(TAIPEI).date()-timedelta(days=1)
    months = sorted({(end-timedelta(days=d)).strftime("%Y-%m") for d in range(MAX_DAYS)})
    official = official_price_store.read_months(symbols, months, path=market_path, now=clock)
    result = build(profile, read_sources(symbols, path=market_path), now=clock, official=official)
    if ledger_store.profile(path=path)["revision"] != profile["revision"]:
        raise ledger_store.Conflict("帳本在歷史重建期間已變更，請重新讀取")
    return result
