"""Versioned official Taiwan institutional daily flows, always in shares.

No credentials, portfolio information, trading, or inferred missing-day zeros.
TWSE historical date requests and TPEx latest-only public OpenAPI are distinct.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

if __package__:
    from . import research_store
else:
    import research_store

SOURCES = {
    "TWSE": "https://www.twse.com.tw/rwd/zh/fund/T86",
    "TPEx": "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading",
}
TWSE_FIELDS = {
    "foreign_ex_dealers": "外陸資買賣超股數(不含外資自營商)",
    "foreign_dealers": "外資自營商買賣超股數",
    "trust": "投信買賣超股數",
    "dealer": "自營商買賣超股數",
    "total": "三大法人買賣超股數",
}
TPEX_FIELDS = {
    "foreign_ex_dealers": "Foreign Investors include Mainland Area Investors (Foreign Dealers excluded)-Difference",
    "foreign_dealers": "ForeignDealers-Difference",
    "trust": "SecuritiesInvestmentTrustCompanies-Difference",
    "dealer": "Dealers-Difference",
    "total": "TotalDifference",
}
LABELS = {"foreign_ex_dealers": "外陸資（不含外資自營商）", "foreign_dealers": "外資自營商", "trust": "投信", "dealer": "自營商", "total": "三大法人合計（來源原值）"}
LIMITATIONS = "買賣超為每日股數，非持股比例、金額或盤中即時資料；外資不含外資自營商，另列分項。僅保留實際取得的交易日，缺日不補零、不宣稱連買。取得時間不是歷史可用時間；尚不供回測。TPEx 開放端點僅提供最新資料。"


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("date must be YYYY-MM-DD")
    return date.fromisoformat(value).isoformat()


def _shares(value):
    if value is None or str(value).strip() in {"", "--", "-", "N/A"}:
        return None
    text = str(value).strip().replace(",", "")
    if not re.fullmatch(r"-?\d+", text) or len(text) > 18:
        raise ValueError("invalid institutional share count")
    return int(text)


def normalize(market, payload):
    """Return (reported ISO day, normalized rows); schema errors fail closed."""
    if market not in SOURCES:
        raise ValueError("unknown institutional market")
    if market == "TWSE":
        if not isinstance(payload, dict) or payload.get("stat") != "OK" or payload.get("hints") != "單位：股":
            raise ValueError("TWSE institutional response or share unit unavailable")
        raw_day = str(payload.get("date", ""))
        if not re.fullmatch(r"\d{8}", raw_day):
            raise ValueError("invalid TWSE report date")
        reported = _day(raw_day[:4] + "-" + raw_day[4:6] + "-" + raw_day[6:])
        fields = payload.get("fields")
        if not isinstance(fields, list) or len(set(fields)) != len(fields):
            raise ValueError("invalid TWSE field schema")
        required = ["證券代號", "證券名稱", *TWSE_FIELDS.values()]
        if not all(key in fields for key in required):
            raise ValueError("TWSE required field missing")
        raw_rows = payload.get("data")
        if not isinstance(raw_rows, list) or not raw_rows:
            raise ValueError("empty TWSE trading day")
        items = []
        for row in raw_rows:
            if not isinstance(row, list) or len(row) != len(fields):
                raise ValueError("invalid TWSE row length")
            items.append(dict(zip(fields, row)))
        code_key, name_key, mapping, suffix = "證券代號", "證券名稱", TWSE_FIELDS, ".TW"
    else:
        if not isinstance(payload, list) or not payload:
            raise ValueError("empty TPEx trading day")
        items = payload
        reported = None
        code_key, name_key, mapping, suffix = "SecuritiesCompanyCode", "CompanyName", TPEX_FIELDS, ".TWO"
    rows, seen = [], set()
    for item in items:
        if not isinstance(item, dict) or not all(key in item for key in [code_key, name_key, *mapping.values()]):
            raise ValueError("institutional required field missing")
        if market == "TPEx":
            value = str(item.get("Date", ""))
            if not re.fullmatch(r"\d{7}", value):
                raise ValueError("invalid TPEx report date")
            item_day = _day(f"{int(value[:3]) + 1911:04d}-{value[3:5]}-{value[5:]}")
            if reported and item_day != reported:
                raise ValueError("mixed TPEx report dates")
            reported = item_day
        code, name = str(item[code_key]).strip(), str(item[name_key]).strip()
        if not re.fullmatch(r"[0-9A-Z]{4,8}", code) or code in seen or not name:
            raise ValueError("invalid or duplicate institutional security")
        seen.add(code)
        rows.append({"symbol": code + suffix, "name": name, "values": {key: _shares(item[field]) for key, field in mapping.items()}})
    return reported, sorted(rows, key=lambda row: row["symbol"])


def _schema(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS institutional_snapshots (
            id INTEGER PRIMARY KEY, market TEXT NOT NULL, reported_date TEXT NOT NULL,
            source_url TEXT NOT NULL, fetched_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,
            checksum TEXT NOT NULL, record_count INTEGER NOT NULL, raw_json TEXT NOT NULL,
            UNIQUE(market, reported_date, checksum)
        );
        CREATE TABLE IF NOT EXISTS institutional_rows (
            snapshot_id INTEGER NOT NULL REFERENCES institutional_snapshots(id),
            symbol TEXT NOT NULL, name TEXT NOT NULL, values_json TEXT NOT NULL,
            PRIMARY KEY(snapshot_id, symbol)
        );
        CREATE INDEX IF NOT EXISTS institutional_symbol ON institutional_rows(symbol);
        CREATE INDEX IF NOT EXISTS institutional_period ON institutional_snapshots(market,reported_date,last_checked_at);
    """)


def save_snapshot(market, payload, *, path=None, fetched_at=None, requested_date=None):
    reported, rows = normalize(market, payload)
    if requested_date is not None and reported != _day(requested_date):
        raise ValueError("reported date differs from requested trading day")
    observed = fetched_at or datetime.now(timezone.utc).isoformat()
    checksum = hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    with closing(research_store._connect(path or research_store.DB_PATH)) as connection, connection:
        _schema(connection)
        existing = connection.execute("SELECT id FROM institutional_snapshots WHERE market=? AND reported_date=? AND checksum=?", (market, reported, checksum)).fetchone()
        if existing:
            snapshot_id = existing["id"]
            connection.execute("UPDATE institutional_snapshots SET last_checked_at=? WHERE id=?", (observed, snapshot_id))
        else:
            cursor = connection.execute("INSERT INTO institutional_snapshots (market,reported_date,source_url,fetched_at,last_checked_at,checksum,record_count,raw_json) VALUES (?,?,?,?,?,?,?,?)", (market, reported, SOURCES[market], observed, observed, checksum, len(rows), json.dumps(payload, ensure_ascii=False, allow_nan=False)))
            snapshot_id = cursor.lastrowid
            connection.executemany("INSERT INTO institutional_rows VALUES (?,?,?,?)", [(snapshot_id, row["symbol"], row["name"], json.dumps(row["values"])) for row in rows])
    return {"market": market, "reported_date": reported, "snapshot_id": snapshot_id, "record_count": len(rows), "changed": existing is None}


def update_market(market, *, path=None, requested_date=None, session=None):
    """Fetch one market; returns explicit failure and never discards prior snapshots.

    TWSE defaults to the latest published day: weekends, holidays and days not yet
    published step back, up to two weeks. An explicitly requested day never moves.
    TPEx cannot request historical dates.
    """
    if market not in SOURCES:
        raise ValueError("unknown institutional market")
    if requested_date is not None:
        _day(requested_date)
    if market == "TPEx" and requested_date is not None:
        raise ValueError("TPEx public endpoint supports latest only")
    try:
        if session is None:
            import requests
            session = requests
        today = datetime.now(timezone(timedelta(hours=8))).date()
        days = [requested_date] if requested_date else [day.isoformat() for day in (today - timedelta(days=back) for back in range(15)) if day.weekday() < 5]
        for day in days if market == "TWSE" else [None]:
            params = {"response": "json", "date": day.replace("-", ""), "selectType": "ALLBUT0999"} if day else None
            response = session.get(SOURCES[market], params=params, timeout=25)
            response.raise_for_status()
            payload = response.json()
            if market == "TPEx" or payload.get("stat") == "OK":
                break
        result = save_snapshot(market, payload, path=path, requested_date=day if market == "TWSE" else None)
        return {"ok": True, **result}
    except Exception as exc:
        # External errors must not leak URLs with credentials or private context.
        return {"ok": False, "market": market, "error": "法人資料更新失敗；保留最近成功快照。", "error_type": type(exc).__name__}


def profile(symbol, *, path=None, limit=20):
    symbol = str(symbol).strip().upper()
    if not re.fullmatch(r"[0-9A-Z]{4,8}\.(TW|TWO)", symbol):
        raise ValueError("use Taiwan security .TW or .TWO")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 60:
        raise ValueError("history limit must be 1..60")
    market = "TPEx" if symbol.endswith(".TWO") else "TWSE"
    result = {"symbol": symbol, "market": market, "ready": False, "status": "snapshot_missing", "unit": "shares", "labels": LABELS.copy(), "current": None, "history": [], "backtest_eligible": False, "limitations": LIMITATIONS}
    path = path or research_store.DB_PATH
    if not os.path.exists(path):
        return result
    with closing(research_store._connect(path)) as connection:
        if not research_store._has_table(connection, "institutional_snapshots"):
            return result
        connection.execute("BEGIN")
        snapshots = connection.execute("""SELECT id AS snapshot_id,market,reported_date,source_url,fetched_at,last_checked_at,checksum,record_count
            FROM institutional_snapshots AS s WHERE market=? AND id=(SELECT id FROM institutional_snapshots AS v WHERE v.market=s.market AND v.reported_date=s.reported_date ORDER BY last_checked_at DESC,id DESC LIMIT 1)
            ORDER BY reported_date DESC LIMIT ?""", (market, limit)).fetchall()
        for snapshot in snapshots:
            row = connection.execute("SELECT name,values_json FROM institutional_rows WHERE snapshot_id=? AND symbol=?", (snapshot["snapshot_id"], symbol)).fetchone()
            result["history"].append({"reported_date": snapshot["reported_date"], "status": "available" if row else "company_not_in_source", "name": row["name"] if row else None, "values": json.loads(row["values_json"]) if row else None, "source": dict(snapshot)})
    if result["history"]:
        result["current"] = result["history"][0]
        result["status"] = result["current"]["status"]
        result["ready"] = result["status"] == "available"
    return result
