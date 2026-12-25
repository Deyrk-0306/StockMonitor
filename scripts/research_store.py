"""Versioned, public security-universe snapshots for the local research API.

This database contains public company metadata only. Portfolio quantities and
costs must never be written here or sent to a market-data provider.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from typing import Any


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(PROJECT_ROOT, "research.sqlite3")
SOURCES = {
    "TWSE": ("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", ".TW", "TWD"),
    "TPEx": ("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O", ".TWO", "TWD"),
}
REVENUE_SOURCES = {
    "TWSE": "https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
    "TPEx": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O",
}
CODE_RE = re.compile(r"^[0-9A-Z]{4,8}$")


def _roc_date(raw: Any) -> str:
    value = str(raw or "").strip()
    if not re.fullmatch(r"\d{7}", value):
        raise ValueError("invalid ROC source date")
    return date(int(value[:3]) + 1911, int(value[3:5]), int(value[5:])).isoformat()


def _roc_month(raw: Any) -> str:
    value = str(raw or "").strip()
    if not re.fullmatch(r"\d{5}", value) or not 1 <= int(value[3:]) <= 12:
        raise ValueError("invalid ROC revenue period")
    return f"{int(value[:3]) + 1911:04d}-{value[3:]}"


def _optional_percent(raw: Any) -> float | None:
    value = str(raw if raw is not None else "").strip().replace(",", "")
    if value in {"", "-", "--", "－", "不適用", "N/A"}:
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def normalize_revenue_rows(market: str, payload: Any) -> tuple[str, str, list[dict[str, Any]]]:
    """Retain official growth percentages without converting missing values to 0."""
    if market not in REVENUE_SOURCES or not isinstance(payload, list) or not payload:
        raise ValueError("unknown market or empty revenue list")
    suffix = SOURCES[market][1]
    dates: set[str] = set()
    periods: set[str] = set()
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("revenue row is not an object")
        code = str(item.get("公司代號") or "").strip().upper()
        if not CODE_RE.fullmatch(code) or code in seen:
            raise ValueError("invalid or duplicate revenue company code")
        seen.add(code)
        dates.add(_roc_date(item.get("出表日期")))
        periods.add(_roc_month(item.get("資料年月")))
        rows.append({
            "symbol": code + suffix,
            "yoy_pct": _optional_percent(item.get("營業收入-去年同月增減(%)")),
            "mom_pct": _optional_percent(item.get("營業收入-上月比較增減(%)")),
            "ytd_pct": _optional_percent(item.get("累計營業收入-前期比較增減(%)")),
        })
    if len(dates) != 1 or len(periods) != 1:
        raise ValueError("mixed dates or periods in revenue snapshot")
    return dates.pop(), periods.pop(), sorted(rows, key=lambda item: item["symbol"])


def normalize_company_rows(market: str, payload: Any) -> tuple[str, list[dict[str, str]]]:
    """Convert TWSE/TPEx company lists without inventing missing metadata."""
    if market not in SOURCES or not isinstance(payload, list) or not payload:
        raise ValueError("unknown market or empty company list")
    _, suffix, currency = SOURCES[market]
    fields = ("公司代號", "公司簡稱", "公司名稱", "產業別", "出表日期") if market == "TWSE" else (
        "SecuritiesCompanyCode", "CompanyAbbreviation", "CompanyName", "SecuritiesIndustryCode", "Date"
    )
    members: list[dict[str, str]] = []
    dates: set[str] = set()
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("company row is not an object")
        code = str(item.get(fields[0]) or "").strip().upper()
        name = str(item.get(fields[1]) or item.get(fields[2]) or "").strip()
        if not CODE_RE.fullmatch(code) or not name or code in seen:
            raise ValueError("invalid or duplicate company code")
        reported_date = _roc_date(item.get(fields[4]))
        dates.add(reported_date)
        seen.add(code)
        members.append({
            "symbol": code + suffix,
            "name": name,
            "market": market,
            "currency": currency,
            "sector_code": str(item.get(fields[3]) or "").strip(),
            "security_type": "company",
        })
    if len(dates) != 1:
        raise ValueError("mixed source dates in one snapshot")
    return dates.pop(), sorted(members, key=lambda item: item["symbol"])


def _connect(path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _init_schema(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS universe_snapshots (
            id INTEGER PRIMARY KEY,
            market TEXT NOT NULL CHECK (market IN ('TWSE', 'TPEx')),
            source_url TEXT NOT NULL,
            source_reported_date TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            last_checked_at TEXT NOT NULL,
            record_count INTEGER NOT NULL CHECK (record_count > 0),
            checksum TEXT NOT NULL,
            UNIQUE (market, checksum)
        );
        CREATE TABLE IF NOT EXISTS universe_members (
            snapshot_id INTEGER NOT NULL REFERENCES universe_snapshots(id),
            symbol TEXT NOT NULL,
            name TEXT NOT NULL,
            market TEXT NOT NULL,
            currency TEXT NOT NULL,
            sector_code TEXT NOT NULL,
            security_type TEXT NOT NULL,
            PRIMARY KEY (snapshot_id, symbol)
        );
        CREATE INDEX IF NOT EXISTS universe_members_symbol ON universe_members(symbol);
        CREATE TABLE IF NOT EXISTS revenue_snapshots (
            id INTEGER PRIMARY KEY,
            market TEXT NOT NULL CHECK (market IN ('TWSE', 'TPEx')),
            source_url TEXT NOT NULL,
            source_reported_date TEXT NOT NULL,
            period TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            last_checked_at TEXT NOT NULL,
            record_count INTEGER NOT NULL CHECK (record_count > 0),
            checksum TEXT NOT NULL,
            UNIQUE (market, checksum)
        );
        CREATE TABLE IF NOT EXISTS revenue_members (
            snapshot_id INTEGER NOT NULL REFERENCES revenue_snapshots(id),
            symbol TEXT NOT NULL,
            yoy_pct REAL,
            mom_pct REAL,
            ytd_pct REAL,
            PRIMARY KEY (snapshot_id, symbol)
        );
        CREATE INDEX IF NOT EXISTS revenue_members_symbol ON revenue_members(symbol);
    """)


def save_universe_snapshot(market: str, payload: Any, *, path: str | None = None,
                           fetched_at: str | None = None) -> dict[str, Any]:
    path = path or DB_PATH
    reported_date, members = normalize_company_rows(market, payload)
    observed = fetched_at or datetime.now(timezone.utc).isoformat()
    checksum = hashlib.sha256(json.dumps({"reported_date": reported_date, "members": members}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    with closing(_connect(path)) as connection, connection:
        _init_schema(connection)
        existing = connection.execute(
            "SELECT id FROM universe_snapshots WHERE market = ? AND checksum = ?", (market, checksum)
        ).fetchone()
        if existing:
            connection.execute("UPDATE universe_snapshots SET last_checked_at = ? WHERE id = ?", (observed, existing["id"]))
            snapshot_id = existing["id"]
            changed = False
        else:
            cursor = connection.execute(
                "INSERT INTO universe_snapshots (market, source_url, source_reported_date, fetched_at, last_checked_at, record_count, checksum) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (market, SOURCES[market][0], reported_date, observed, observed, len(members), checksum),
            )
            snapshot_id = cursor.lastrowid
            connection.executemany(
                "INSERT INTO universe_members (snapshot_id, symbol, name, market, currency, sector_code, security_type) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(snapshot_id, row["symbol"], row["name"], row["market"], row["currency"], row["sector_code"], row["security_type"]) for row in members],
            )
            changed = True
    return {"market": market, "snapshot_id": snapshot_id, "record_count": len(members),
            "source_reported_date": reported_date, "changed": changed}


def save_revenue_snapshot(market: str, payload: Any, *, path: str | None = None,
                          fetched_at: str | None = None) -> dict[str, Any]:
    path = path or DB_PATH
    reported_date, period, rows = normalize_revenue_rows(market, payload)
    observed = fetched_at or datetime.now(timezone.utc).isoformat()
    checksum = hashlib.sha256(json.dumps({"reported_date": reported_date, "period": period, "rows": rows}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    with closing(_connect(path)) as connection, connection:
        _init_schema(connection)
        existing = connection.execute(
            "SELECT id FROM revenue_snapshots WHERE market = ? AND checksum = ?", (market, checksum)
        ).fetchone()
        if existing:
            connection.execute("UPDATE revenue_snapshots SET last_checked_at = ? WHERE id = ?", (observed, existing["id"]))
            snapshot_id = existing["id"]
            changed = False
        else:
            cursor = connection.execute(
                "INSERT INTO revenue_snapshots (market, source_url, source_reported_date, period, fetched_at, last_checked_at, record_count, checksum) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (market, REVENUE_SOURCES[market], reported_date, period, observed, observed, len(rows), checksum),
            )
            snapshot_id = cursor.lastrowid
            connection.executemany(
                "INSERT INTO revenue_members (snapshot_id, symbol, yoy_pct, mom_pct, ytd_pct) VALUES (?, ?, ?, ?, ?)",
                [(snapshot_id, row["symbol"], row["yoy_pct"], row["mom_pct"], row["ytd_pct"]) for row in rows],
            )
            changed = True
    return {"market": market, "snapshot_id": snapshot_id, "record_count": len(rows),
            "source_reported_date": reported_date, "period": period, "changed": changed}


def _latest_ids(connection: sqlite3.Connection, table: str = "universe_snapshots") -> dict[str, int]:
    if table not in {"universe_snapshots", "revenue_snapshots"}:
        raise ValueError("invalid snapshot table")
    ordering = "period DESC, source_reported_date DESC, id DESC" if table == "revenue_snapshots" else "source_reported_date DESC, id DESC"
    rows = connection.execute(f"SELECT market, id FROM {table} ORDER BY market, {ordering}").fetchall()
    latest: dict[str, int] = {}
    for row in rows:
        latest.setdefault(row["market"], row["id"])
    return latest


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def universe_coverage(*, path: str | None = None) -> dict[str, Any]:
    path = path or DB_PATH
    if not os.path.exists(path):
        return {"ready": False, "markets": {market: {"record_count": 0, "status": "not_loaded"} for market in ("TWSE", "TPEx", "US")}}
    with closing(_connect(path)) as connection:
        if not _has_table(connection, "universe_snapshots"):
            return {"ready": False, "markets": {market: {"record_count": 0, "status": "not_loaded"} for market in ("TWSE", "TPEx", "US")}}
        ids = _latest_ids(connection)
        markets: dict[str, dict[str, Any]] = {}
        for market in ("TWSE", "TPEx", "US"):
            if market not in ids:
                markets[market] = {"record_count": 0, "status": "not_loaded"}
                continue
            row = connection.execute(
                "SELECT source_url, source_reported_date, fetched_at, last_checked_at, record_count FROM universe_snapshots WHERE id = ?", (ids[market],)
            ).fetchone()
            markets[market] = {**dict(row), "status": "loaded"}
    return {"ready": bool(ids), "markets": markets}


def list_universe(*, path: str | None = None, market: str = "", query: str = "",
                  limit: int = 50, offset: int = 0) -> dict[str, Any]:
    path = path or DB_PATH
    if market and market not in ("TWSE", "TPEx", "US"):
        raise ValueError("invalid market")
    if not 1 <= limit <= 100 or not 0 <= offset <= 100000 or len(query) > 64:
        raise ValueError("invalid pagination or query")
    if not os.path.exists(path):
        return {"total": 0, "items": [], "limit": limit, "offset": offset}
    with closing(_connect(path)) as connection:
        if not _has_table(connection, "universe_snapshots"):
            return {"total": 0, "items": [], "limit": limit, "offset": offset}
        ids = _latest_ids(connection)
        selected = [snapshot_id for key, snapshot_id in ids.items() if not market or key == market]
        if not selected:
            return {"total": 0, "items": [], "limit": limit, "offset": offset}
        placeholders = ",".join("?" for _ in selected)
        escaped = query.strip().upper().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clause = f"snapshot_id IN ({placeholders}) AND (UPPER(symbol) LIKE ? ESCAPE '\\' OR UPPER(name) LIKE ? ESCAPE '\\')"
        params = (*selected, f"%{escaped}%", f"%{escaped}%")
        total = connection.execute(f"SELECT COUNT(*) FROM universe_members WHERE {clause}", params).fetchone()[0]
        rows = connection.execute(
            f"SELECT symbol, name, market, currency, sector_code, security_type FROM universe_members WHERE {clause} ORDER BY market, symbol LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    return {"total": total, "items": [dict(row) for row in rows], "limit": limit, "offset": offset}


def companies_in(text: str, *, path: str | None = None) -> dict[str, str]:
    """Listed companies whose name appears in the text, as {symbol: name}."""
    path = path or DB_PATH
    if not os.path.exists(path):
        return {}
    with closing(_connect(path)) as connection:
        if not _has_table(connection, "universe_snapshots"):
            return {}
        ids = list(_latest_ids(connection).values())
        rows = connection.execute(
            f"SELECT DISTINCT symbol, name FROM universe_members WHERE snapshot_id IN ({','.join('?' for _ in ids)}) AND length(name) >= 2 AND instr(?, name) > 0",
            (*ids, text)).fetchall() if ids else []
    found = {row["symbol"]: row["name"] for row in rows}
    return {code: name for code, name in found.items() if not any(name != other and name in other for other in found.values())}


def screen_revenue(*, path: str | None = None, market: str = "", query: str = "",
                   min_yoy: float | None = None, min_ytd: float | None = None,
                   limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """Transparent current-month growth screen, not a scored recommendation.

    The source's output date is not assumed to be the historical publication
    timestamp. These snapshots must not be used for point-in-time backtests.
    """
    path = path or DB_PATH
    if market and market not in ("TWSE", "TPEx"):
        raise ValueError("invalid market")
    if not 1 <= limit <= 100 or not 0 <= offset <= 100000 or len(query) > 64:
        raise ValueError("invalid pagination or query")
    for threshold in (min_yoy, min_ytd):
        if threshold is not None:
            try:
                valid = not isinstance(threshold, bool) and math.isfinite(float(threshold))
            except (TypeError, ValueError, OverflowError):
                valid = False
            if not valid:
                raise ValueError("invalid revenue threshold")
    min_yoy = float(min_yoy) if min_yoy is not None else None
    min_ytd = float(min_ytd) if min_ytd is not None else None
    empty = {"universe_total": 0, "screened_total": 0, "items": [], "excluded": {},
             "snapshots": {}, "limit": limit, "offset": offset, "backtest_eligible": False}
    if not os.path.exists(path):
        return empty
    with closing(_connect(path)) as connection:
        if not _has_table(connection, "universe_snapshots") or not _has_table(connection, "revenue_snapshots"):
            return empty
        universe_ids = _latest_ids(connection)
        revenue_ids = _latest_ids(connection, "revenue_snapshots")
        candidates: list[dict[str, Any]] = []
        snapshots: dict[str, dict[str, Any]] = {}
        for key in ("TWSE", "TPEx"):
            if (market and market != key) or key not in universe_ids:
                continue
            revenue_id = revenue_ids.get(key)
            snapshot = connection.execute(
                "SELECT period, source_reported_date, source_url, fetched_at FROM revenue_snapshots WHERE id = ?", (revenue_id,)
            ).fetchone() if revenue_id else None
            snapshots[key] = {"universe_snapshot_id": universe_ids[key], "revenue_snapshot_id": revenue_id,
                              "period": snapshot["period"] if snapshot else None,
                              "source_reported_date": snapshot["source_reported_date"] if snapshot else None,
                              "source_url": snapshot["source_url"] if snapshot else None,
                              "fetched_at": snapshot["fetched_at"] if snapshot else None}
            rows = connection.execute(
                "SELECT u.symbol, u.name, u.market, u.sector_code, r.yoy_pct, r.mom_pct, r.ytd_pct, r.symbol AS revenue_symbol "
                "FROM universe_members AS u LEFT JOIN revenue_members AS r ON r.snapshot_id = ? AND r.symbol = u.symbol "
                "WHERE u.snapshot_id = ? ORDER BY u.symbol", (revenue_id or -1, universe_ids[key])
            ).fetchall()
            for row in rows:
                item = dict(row)
                item["has_revenue_row"] = item.pop("revenue_symbol") is not None
                item["period"] = snapshot["period"] if item["has_revenue_row"] and snapshot else None
                item["source_reported_date"] = snapshot["source_reported_date"] if item["has_revenue_row"] and snapshot else None
                candidates.append(item)
    query_upper = query.strip().upper()
    if query_upper:
        candidates = [item for item in candidates if query_upper in item["symbol"].upper() or query_upper in item["name"].upper()]
    excluded = {"missing_revenue": 0, "missing_yoy": 0, "below_yoy": 0, "missing_ytd": 0, "below_ytd": 0}
    included = []
    for item in candidates:
        reason = None
        if not item["has_revenue_row"]:
            reason = "missing_revenue" if min_yoy is not None or min_ytd is not None else None
        if reason is None and min_yoy is not None:
            reason = "missing_yoy" if item["yoy_pct"] is None else "below_yoy" if item["yoy_pct"] < min_yoy else None
        if reason is None and min_ytd is not None:
            reason = "missing_ytd" if item["ytd_pct"] is None else "below_ytd" if item["ytd_pct"] < min_ytd else None
        if reason:
            excluded[reason] += 1
        else:
            included.append(item)
    included.sort(key=lambda item: (item["market"], item["symbol"]))
    return {"universe_total": len(candidates), "screened_total": len(included),
            "items": included[offset:offset + limit], "excluded": excluded, "snapshots": snapshots,
            "limit": limit, "offset": offset, "backtest_eligible": False}
