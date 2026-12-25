"""Versioned official Taiwan major announcements; no PTT scraping or trading.

Only explicit request_update performs network IO. profile reads public local
data and returns short excerpts, never private holdings or article HTML.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from . import research_store
except ImportError:
    import research_store


SOURCES = {"TWSE": "https://mopsfin.twse.com.tw/opendata/t187ap04_L.csv",
           "TPEx": "https://mopsfin.twse.com.tw/opendata/t187ap04_O.csv"}
LICENSE_URL = "https://data.gov.tw/license"
DATASETS = {"TWSE": "https://data.gov.tw/en/datasets/18415", "TPEx": "https://data.gov.tw/dataset/18418"}
FIELDS = ("出表日期", "發言日期", "發言時間", "公司代號", "公司名稱", "主旨", "符合條款", "事實發生日", "說明")
MAX_BYTES = 10 * 1024 * 1024


def _date(value: str) -> str:
    raw = value.strip()
    if not re.fullmatch(r"\d{7}", raw):
        raise ValueError("invalid announcement date")
    return datetime(int(raw[:3]) + 1911, int(raw[3:5]), int(raw[5:7])).date().isoformat()


def normalize(market: str, csv_text: str) -> tuple[str, list[dict[str, Any]]]:
    if market not in SOURCES:
        raise ValueError("unsupported announcement market")
    if not isinstance(csv_text, str) or len(csv_text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("invalid announcement payload")
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"), newline=""))
    if not reader.fieldnames or not set(FIELDS).issubset(reader.fieldnames):
        raise ValueError("announcement schema changed")
    rows, dates, seen = [], set(), set()
    for item in reader:
        if None in item or any(item.get(key) is None for key in FIELDS):
            raise ValueError("invalid announcement row")
        values = {key: item[key].strip() for key in FIELDS}
        code = values["公司代號"]
        if not re.fullmatch(r"[0-9A-Z]{4,8}", code) or not values["主旨"]:
            raise ValueError("invalid announcement company or title")
        report_date = _date(values["出表日期"])
        statement_date = _date(values["發言日期"])
        time_raw = values["發言時間"]
        if not re.fullmatch(r"\d{1,6}", time_raw):
            raise ValueError("invalid announcement time")
        clock = datetime.strptime(time_raw.zfill(6), "%H%M%S").time().isoformat()
        # Some sources omit a fact date. Preserve unknown, never replace it by
        # statement date or fetched_at (they represent different events).
        fact_date = _date(values["事實發生日"]) if values["事實發生日"] else None
        identity = hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        dates.add(report_date)
        if identity in seen:
            continue
        seen.add(identity)
        rows.append({"row_id": identity, "symbol": code + (".TW" if market == "TWSE" else ".TWO"),
                     "name": values["公司名稱"], "title": values["主旨"],
                     "statement_at": f"{statement_date}T{clock}+08:00", "fact_date": fact_date,
                     "clause": values["符合條款"], "description": values["說明"]})
    if not rows or len(dates) != 1:
        raise ValueError("empty or mixed-date announcement source")
    return next(iter(dates)), rows


def _schema(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS announcement_snapshots (
            id INTEGER PRIMARY KEY, market TEXT NOT NULL, source_url TEXT NOT NULL,
            source_reported_date TEXT NOT NULL, fetched_at TEXT NOT NULL,
            last_checked_at TEXT NOT NULL, checksum TEXT NOT NULL,
            raw_csv TEXT NOT NULL, record_count INTEGER NOT NULL,
            UNIQUE(market, checksum)
        );
        CREATE TABLE IF NOT EXISTS announcement_rows (
            snapshot_id INTEGER NOT NULL REFERENCES announcement_snapshots(id),
            row_id TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT NOT NULL,
            title TEXT NOT NULL, statement_at TEXT NOT NULL, fact_date TEXT,
            clause TEXT NOT NULL, description TEXT NOT NULL,
            PRIMARY KEY(snapshot_id, row_id)
        );
        CREATE INDEX IF NOT EXISTS announcement_symbol ON announcement_rows(symbol, statement_at);
        CREATE TABLE IF NOT EXISTS announcement_attempts (
            market TEXT PRIMARY KEY, attempted_at TEXT NOT NULL, status TEXT NOT NULL
        );
    """)


def save_snapshot(market: str, csv_text: str, *, path: str | None = None, observed_at: str | None = None) -> dict:
    report_date, rows = normalize(market, csv_text)
    observed = observed_at or datetime.now(timezone.utc).isoformat()
    checksum = hashlib.sha256(csv_text.encode("utf-8")).hexdigest()
    with closing(research_store._connect(path or research_store.DB_PATH)) as connection:
        _schema(connection)
        with connection:
            old = connection.execute("SELECT id,fetched_at FROM announcement_snapshots WHERE market=? AND checksum=?", (market, checksum)).fetchone()
            if old:
                snapshot_id = old[0]
                connection.execute("UPDATE announcement_snapshots SET last_checked_at=? WHERE id=?", (observed, snapshot_id))
            else:
                cursor = connection.execute("INSERT INTO announcement_snapshots (market,source_url,source_reported_date,fetched_at,last_checked_at,checksum,raw_csv,record_count) VALUES(?,?,?,?,?,?,?,?)",
                                            (market, SOURCES[market], report_date, observed, observed, checksum, csv_text, len(rows)))
                snapshot_id = cursor.lastrowid
                connection.executemany("INSERT INTO announcement_rows VALUES(?,?,?,?,?,?,?,?,?)",
                                       [(snapshot_id, row["row_id"], row["symbol"], row["name"], row["title"], row["statement_at"], row["fact_date"], row["clause"], row["description"]) for row in rows])
            connection.execute("INSERT OR REPLACE INTO announcement_attempts VALUES(?,?,?)", (market, observed, "success"))
    return {"market": market, "snapshot_id": snapshot_id, "changed": old is None,
            "record_count": len(rows), "source_reported_date": report_date,
            "fetched_at": old[1] if old else observed, "last_checked_at": observed,
            "source_url": SOURCES[market], "checksum": checksum}


def _download(url: str) -> str:
    import requests
    with requests.get(url, timeout=(5, 20), stream=True) as response:
        response.raise_for_status()
        content = bytearray()
        for chunk in response.iter_content(65536):
            content.extend(chunk)
            if len(content) > MAX_BYTES:
                raise ValueError("announcement payload too large")
    return bytes(content).decode("utf-8-sig")


def request_update(*, path: str | None = None, markets=None, fetch=None) -> dict:
    """Explicit public-data refresh. One source failure never deletes its cache."""
    selected = list(SOURCES) if markets is None else list(markets)
    if not selected or any(market not in SOURCES for market in selected):
        raise ValueError("unsupported announcement market")
    results = {}
    for market in dict.fromkeys(selected):
        observed = datetime.now(timezone.utc).isoformat()
        try:
            results[market] = {"status": "success", **save_snapshot(market, (fetch or _download)(SOURCES[market]), path=path, observed_at=observed)}
        except Exception:
            # External errors must not expose tokens, paths, source HTML or erase
            # existing snapshots; record only a bounded machine status.
            results[market] = {"market": market, "status": "failed", "source_url": SOURCES[market], "attempted_at": observed}
            try:
                with closing(research_store._connect(path or research_store.DB_PATH)) as connection:
                    _schema(connection)
                    with connection:
                        connection.execute("INSERT OR REPLACE INTO announcement_attempts VALUES(?,?,?)", (market, observed, "failed"))
            except sqlite3.Error:
                results[market]["storage"] = "unavailable"
    return {"status": "success" if all(item["status"] == "success" for item in results.values()) else "partial_or_failed", "markets": results}


def profile(symbol: str, *, path: str | None = None, limit=10) -> dict:
    """Latest observed daily snapshot only; not a complete news/history feed."""
    if not isinstance(symbol, str) or not re.fullmatch(r"[0-9A-Z]{4,8}\.(TW|TWO)", symbol):
        raise ValueError("Taiwan symbol required")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
        raise ValueError("invalid announcement limit")
    market = "TWSE" if symbol.endswith(".TW") else "TPEx"
    result = {"symbol": symbol, "status": "missing", "items": [], "total": 0,
              "source": {"market": market, "source_url": SOURCES[market], "dataset_url": DATASETS[market],
                         "license_url": LICENSE_URL, "provider": "金融監督管理委員會證券期貨局／公開資訊觀測站"},
              "last_attempt": None, "coverage": "latest_observed_daily_snapshot_only", "backtest_eligible": False,
              "note": "僅查本機最近觀測的官方每日重大訊息，非完整歷史或即時新聞；公告內容是公司陳述，不等於獨立查證。沒有列出不代表沒有消息。"}
    database = Path(path or research_store.DB_PATH).resolve()
    if not database.is_file():
        return result
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "announcement_attempts" in tables:
                attempt = connection.execute("SELECT attempted_at,status FROM announcement_attempts WHERE market=?", (market,)).fetchone()
                result["last_attempt"] = dict(attempt) if attempt else None
            if not {"announcement_snapshots", "announcement_rows"}.issubset(tables):
                return result
            source = connection.execute("SELECT id AS snapshot_id,source_reported_date,fetched_at,last_checked_at,checksum,record_count FROM announcement_snapshots WHERE market=? AND source_url=? ORDER BY last_checked_at DESC,id DESC LIMIT 1", (market, SOURCES[market])).fetchone()
            if source is None:
                return result
            result["source"].update(dict(source))
            result["status"] = "cached_after_failure" if result["last_attempt"] and result["last_attempt"]["status"] == "failed" else "available"
            result["total"] = connection.execute("SELECT COUNT(*) FROM announcement_rows WHERE snapshot_id=? AND symbol=?", (source["snapshot_id"], symbol)).fetchone()[0]
            for row in connection.execute("SELECT row_id,name,title,statement_at,fact_date,clause,description FROM announcement_rows WHERE snapshot_id=? AND symbol=? ORDER BY statement_at DESC,row_id LIMIT ?", (source["snapshot_id"], symbol, limit)):
                item = dict(row)
                description = item.pop("description")
                item.update(excerpt=description[:300], excerpt_truncated=len(description) > 300, title=item["title"][:300])
                result["items"].append(item)
    except (sqlite3.Error, OSError, ValueError):
        result.update(status="unavailable", items=[], total=0)
    return result
