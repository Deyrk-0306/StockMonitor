"""Opt-in TWSE monthly closes. Public snapshots only; never a private datafeed.

Scope is deliberately numeric four-digit TWSE codes, not TPEx, warrants,
foreign-currency ETFs, a corporate-action registry, or a full-market service.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

if __package__:
    from . import research_store
else:
    import research_store

MAX_BYTES = 256 * 1024
TAIPEI = timezone(timedelta(hours=8))
LOCKS = [threading.Lock() for _ in range(16)]
NOTE = ("僅證交所四位數上市代號的月成交收盤價，不涵蓋上櫃、外幣商品或所有ETF。"
        "缺列／無成交不補價，不用本表證明完整交易日或公司行動。"
        "註記非空時需人工核對，不能直接推算拆股比率。資料只存公開研究DB，未讀取或修改私人帳本。")


def key(symbol, month, *, now=None):
    if not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{4}\.TW", symbol):
        raise ValueError("目前只支援四位數上市代號，例如2330.TW；不支援上櫃或任意網址")
    if not isinstance(month, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        raise ValueError("月份須為YYYY-MM")
    try:
        selected = date.fromisoformat(month+"-01")
    except ValueError:
        raise ValueError("月份無效") from None
    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None:
        raise ValueError("clock must include timezone")
    if selected < date(2010, 1, 1) or month > clock.astimezone(TAIPEI).strftime("%Y-%m"):
        raise ValueError("月份須介於2010-01與台北本月，不接受未來月份")
    return symbol, month


def source_url(symbol, month, *, now=None):
    key(symbol, month, now=now)
    return "https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date="+month.replace("-", "")+"01&stockNo="+symbol[:-3]


def _stamp(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (AttributeError, ValueError, TypeError, OverflowError):
        return None


def normalize(symbol, month, payload, *, now=None):
    key(symbol, month, now=now)
    if not isinstance(payload, dict) or payload.get("stat") != "OK" or payload.get("date") != month.replace("-", "")+"01":
        raise ValueError("官方回應失敗、月份不符或沒有可驗證資料；不視為零價格")
    year, number = map(int, month.split("-"))
    title = payload.get("title")
    pattern = rf"{year-1911}年0?{number}月\s+{symbol[:-3]}\s+.+?\s*各日成交資訊"
    if not isinstance(title, str) or not re.fullmatch(pattern, title.strip()):
        raise ValueError("官方回應的代號、月份或資料類型不符")
    fields, data = payload.get("fields"), payload.get("data")
    required = ["日期", "收盤價", "註記"]
    if not isinstance(fields, list) or not all(isinstance(v, str) for v in fields) or len(set(fields)) != len(fields) or not all(k in fields for k in required):
        raise ValueError("官方欄位變更，暫不採用；不依固定欄位位置猜測")
    if not isinstance(data, list) or not 1 <= len(data) <= 31:
        raise ValueError("官方日期列數無效或沒有資料")
    if "total" in payload and (type(payload["total"]) is not int or payload["total"] != len(data)):
        raise ValueError("官方宣告列數與實際資料不符，未採用不完整回應")
    rows, previous = [], ""
    for raw in data:
        if not isinstance(raw, list) or len(raw) != len(fields):
            raise ValueError("官方資料列欄位不完整")
        stamp, close, annotation = (raw[fields.index(k)] for k in required)
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{3}/[0-9]{2}/[0-9]{2}", stamp):
            raise ValueError("官方日期格式無效")
        roc, mm, dd = map(int, stamp.split("/"))
        day = date(roc+1911, mm, dd).isoformat()
        if not day.startswith(month+"-") or day <= previous:
            raise ValueError("官方日期跨月、重複或順序無效")
        previous = day
        if not isinstance(close, str) or not isinstance(annotation, str) or len(annotation) > 40:
            raise ValueError("官方價格或註記格式無效")
        value = None
        if close.strip() not in {"--", "---", ""}:
            # Only well-formed grouping and <=2 decimal published closes.
            if not re.fullmatch(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?", close.strip()):
                raise ValueError("官方價格格式無效")
            try:
                price = Decimal(close.replace(",", "").strip())
            except InvalidOperation as exc:
                raise ValueError("官方價格格式無效") from exc
            if not 0 < price <= Decimal("1000000000000"):
                raise ValueError("官方價格必須為有效正數")
            value = format(price, "f")
        rows.append({"date": day, "close": value, "annotation": annotation.strip()})
    return rows


def _raw(payload):
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("官方回應超過單月大小上限")
    return text


def save_snapshot(symbol, month, payload, *, path=None, now=None):
    clock = now or datetime.now(timezone.utc)
    rows = normalize(symbol, month, payload, now=clock)
    if any(row["date"] > clock.astimezone(TAIPEI).date().isoformat() for row in rows):
        raise ValueError("官方回應含未來日期，未採用")
    url, raw = source_url(symbol, month, now=clock), _raw(payload)
    checksum = hashlib.sha256((url+"\n"+raw).encode()).hexdigest()
    stamp = clock.astimezone(timezone.utc).isoformat()
    with closing(research_store._connect(str(path or research_store.DB_PATH))) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS twse_price_snapshots (
            id INTEGER PRIMARY KEY,symbol TEXT NOT NULL,month TEXT NOT NULL,
            source_url TEXT NOT NULL,first_observed_at TEXT NOT NULL,checked_at TEXT NOT NULL,
            checksum TEXT NOT NULL,payload_json TEXT NOT NULL,UNIQUE(symbol,month,checksum))""")
        db.execute("CREATE INDEX IF NOT EXISTS twse_price_lookup ON twse_price_snapshots(symbol,month,checked_at)")
        old = db.execute("SELECT id FROM twse_price_snapshots WHERE symbol=? AND month=? AND checksum=?", (symbol, month, checksum)).fetchone()
        if old:
            snapshot_id = old["id"]
            db.execute("UPDATE twse_price_snapshots SET checked_at=? WHERE id=?", (stamp, snapshot_id))
        else:
            cursor = db.execute("INSERT INTO twse_price_snapshots(symbol,month,source_url,first_observed_at,checked_at,checksum,payload_json) VALUES(?,?,?,?,?,?,?)", (symbol, month, url, stamp, stamp, checksum, raw))
            snapshot_id = cursor.lastrowid
    return {"snapshot_id": snapshot_id, "symbol": symbol, "month": month, "source_url": url, "fetched_at": stamp, "checksum": checksum, "status": "saved_official_month", "rows": rows, "note": NOTE}


def read_months(symbols, months, *, path=None, now=None):
    """One public RO snapshot. Corrupt rows stay explicit, never false absences."""
    clock = now or datetime.now(timezone.utc)
    target = Path(path or research_store.DB_PATH).resolve()
    if not target.is_file():
        return {}
    result = {}
    with closing(sqlite3.connect(target.as_uri()+"?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='twse_price_snapshots'").fetchone():
            return {}
        for symbol in dict.fromkeys(symbols):
            if not re.fullmatch(r"[0-9]{4}\.TW", symbol):
                continue
            for month in dict.fromkeys(months):
                key(symbol, month, now=clock)
                row = db.execute("SELECT * FROM twse_price_snapshots WHERE symbol=? AND month=? ORDER BY checked_at DESC,id DESC LIMIT 1", (symbol, month)).fetchone()
                if row is None:
                    continue
                item = {"snapshot_id": row["id"], "symbol": symbol, "month": month, "source_url": None, "fetched_at": row["checked_at"], "checksum": row["checksum"], "status": "invalid_saved_source", "rows": []}
                try:
                    url = source_url(symbol, month, now=clock)
                    raw = row["payload_json"]
                    stamp = _stamp(row["checked_at"])
                    if stamp is None or stamp > clock or row["source_url"] != url or not isinstance(raw, str) or len(raw.encode()) > MAX_BYTES or hashlib.sha256((url+"\n"+raw).encode()).hexdigest() != row["checksum"]:
                        raise ValueError()
                    prices = normalize(symbol, month, json.loads(raw), now=clock)
                    if any(r["date"] > stamp.astimezone(TAIPEI).date().isoformat() for r in prices):
                        raise ValueError()
                    item.update(status="saved_official_month", source_url=url, rows=prices)
                except (ValueError, TypeError, AttributeError, json.JSONDecodeError, OverflowError):
                    pass
                result[(symbol, month)] = item
    return result


def read(symbol, month, *, path=None, now=None):
    key(symbol, month, now=now)
    result = read_months([symbol], [month], path=path, now=now).get((symbol, month))
    return result or {"symbol": symbol, "month": month, "status": "not_loaded", "rows": [], "source_url": None, "note": NOTE}


def refresh(symbol, month, consent, fetch, *, path=None, now=None):
    clock = now or datetime.now(timezone.utc)
    url = source_url(symbol, month, now=clock)
    if consent is not True:
        raise ValueError("需同意只向證交所查詢公開代號與月份")
    lock = LOCKS[sum(url.encode()) % len(LOCKS)]
    with lock:
        clock = now or datetime.now(timezone.utc)
        prior = read(symbol, month, path=path, now=clock)
        fetched = _stamp(prior.get("fetched_at"))
        if prior["status"] == "saved_official_month" and fetched and 0 <= (clock-fetched).total_seconds() < 60:
            return {**prior, "refresh_status": "recent_cache", "note": NOTE}
        # Invalid / empty responses fail before any INSERT and preserve old rows.
        payload = fetch(url)
        return {**save_snapshot(symbol, month, payload, path=path, now=now or datetime.now(timezone.utc)), "refresh_status": "updated"}


def compare_close(symbol, day, yahoo_price, snapshots, flagged_symbols):
    """Published 2dp comparison; a match never resolves share/action bookkeeping."""
    source = snapshots.get((symbol, day[:7]))
    result = {"symbol": symbol, "status": "not_loaded", "yahoo_close": format(yahoo_price, "f") if yahoo_price is not None else None,
              "official_close": None, "snapshot_id": source.get("snapshot_id") if source else None}
    if symbol in flagged_symbols:
        return None, {**result, "status": "official_action_annotation"}
    if source is None:
        return yahoo_price, result
    if source.get("status") != "saved_official_month":
        return None, {**result, "status": "official_source_invalid"}
    row = next((r for r in source["rows"] if r["date"] == day), None)
    if row is None or row["close"] is None:
        return None, {**result, "status": "official_close_missing"}
    published = Decimal(row["close"])
    result["official_close"] = row["close"]
    if yahoo_price is None:
        return None, {**result, "status": "yahoo_unavailable"}
    if yahoo_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) != published:
        return None, {**result, "status": "official_close_mismatch"}
    return published, {**result, "status": "matched_published_precision"}
