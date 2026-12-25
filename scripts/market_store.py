"""Local versioned chart responses, normalized bars and honest offline fallback."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import urllib.parse
from contextlib import closing
from datetime import datetime, timezone

if __package__:
    from . import research_store
else:
    import research_store

SYMBOL_RE = re.compile(r"^[A-Z0-9^.=_:-]{1,32}$")
RANGES = {"1d", "5d", "1wk", "1mo", "3mo", "6mo", "1y", "2y", "5y"}
INTERVALS = {"1m", "5m", "15m", "30m", "60m", "1h", "1d", "1wk"}
TTL_SECONDS = 300
_LOCKS = [threading.Lock() for _ in range(16)]
log = logging.getLogger("stockmonitor.market")


def source_url(symbol, range_value, interval):
    if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or range_value not in RANGES or interval not in INTERVALS:
        raise ValueError("invalid chart key")
    return "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol, safe="") + "?range=" + range_value + "&interval=" + interval + "&events=div%2Csplits"


def normalize(symbol, payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("chart"), dict) or payload["chart"].get("error"):
        raise ValueError("chart source returned an error")
    results = payload["chart"].get("result")
    if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
        raise ValueError("chart source has no result")
    result = results[0]
    meta = result.get("meta") or {}
    if not isinstance(meta, dict) or str(meta.get("symbol") or symbol).upper() != symbol:
        raise ValueError("chart source returned another symbol")
    times, indicators = result.get("timestamp"), result.get("indicators")
    quote = indicators.get("quote") if isinstance(indicators, dict) else None
    if not isinstance(times, list) or not 1 <= len(times) <= 250000 or not isinstance(quote, list) or len(quote) != 1 or not isinstance(quote[0], dict):
        raise ValueError("invalid chart arrays")
    quote = quote[0]
    for field in ("open", "high", "low", "close", "volume"):
        if not isinstance(quote.get(field), list) or len(quote[field]) != len(times):
            raise ValueError("chart fields have different lengths")
    adjusted = indicators.get("adjclose")
    adjusted = adjusted[0].get("adjclose") if isinstance(adjusted, list) and adjusted and isinstance(adjusted[0], dict) else None
    if adjusted is not None and (not isinstance(adjusted, list) or len(adjusted) != len(times)):
        raise ValueError("adjusted close has different length")
    rows, previous, valid_closes = [], -1, 0
    for index, stamp in enumerate(times):
        if isinstance(stamp, bool) or not isinstance(stamp, int) or not 0 < stamp < 100000000000 or stamp <= previous:
            raise ValueError("chart timestamps are invalid or unordered")
        previous = stamp
        values = [quote[field][index] for field in ("open", "high", "low", "close", "volume")] + [adjusted[index] if adjusted is not None else None]
        if any(value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0) for value in values):
            raise ValueError("invalid chart number")
        if values[3] is not None and values[3] > 0:
            valid_closes += 1
        rows.append((stamp, *values))
    if not valid_closes:
        raise ValueError("chart contains no usable close")
    normalize_events(payload)
    return rows


def normalize_events(payload):
    result = payload["chart"]["result"][0]
    events = result.get("events", {})
    if not isinstance(events, dict):
        raise ValueError("invalid corporate action collection")
    rows = []
    for kind in ("dividends", "splits"):
        collection = events.get(kind, {})
        if not isinstance(collection, dict) or len(collection) > 50000:
            raise ValueError("invalid corporate action collection")
        for event_id, event in collection.items():
            stamp = event.get("date") if isinstance(event, dict) else None
            if isinstance(stamp, bool) or not isinstance(stamp, int) or not 0 < stamp < 100000000000:
                raise ValueError("invalid corporate action date")
            fields = ("amount",) if kind == "dividends" else ("numerator", "denominator")
            values = [event.get(field) for field in fields]
            if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or (value < 0 if kind == "dividends" else value <= 0) for value in values):
                raise ValueError("invalid corporate action value")
            rows.append({"event_id": str(event_id), "kind": kind, "timestamp": stamp,
                         **dict(zip(fields, values)), "currency": (result.get("meta") or {}).get("currency") if kind == "dividends" else None})
    return sorted(rows, key=lambda row: (row["timestamp"], row["kind"], row["event_id"]))


def _schema(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS market_snapshots (
            id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, range_value TEXT NOT NULL,
            interval TEXT NOT NULL, source_url TEXT NOT NULL, first_observed_at TEXT NOT NULL,
            checked_at TEXT NOT NULL, checksum TEXT NOT NULL, bar_count INTEGER NOT NULL,
            payload_json TEXT NOT NULL, UNIQUE(symbol, range_value, interval, checksum)
        );
        CREATE TABLE IF NOT EXISTS market_bars (
            snapshot_id INTEGER NOT NULL REFERENCES market_snapshots(id), timestamp INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL, volume REAL, adjclose REAL,
            PRIMARY KEY(snapshot_id, timestamp)
        );
        CREATE TABLE IF NOT EXISTS market_events (
            snapshot_id INTEGER NOT NULL REFERENCES market_snapshots(id),
            event_id TEXT NOT NULL, kind TEXT NOT NULL, timestamp INTEGER NOT NULL,
            amount REAL, numerator REAL, denominator REAL, currency TEXT,
            PRIMARY KEY(snapshot_id, kind, event_id)
        );
        CREATE INDEX IF NOT EXISTS market_lookup ON market_snapshots(symbol, range_value, interval, checked_at);
    """)


def save_snapshot(symbol, range_value, interval, payload, *, path=None, observed_at=None):
    url = source_url(symbol, range_value, interval)
    rows = normalize(symbol, payload)
    # Store the provider's response, not cache annotations added by this application.
    raw = json.dumps({key: value for key, value in payload.items() if key != "cache"}, ensure_ascii=False, sort_keys=True, allow_nan=False)
    if len(raw.encode()) > 20_000_000:
        raise ValueError("chart response too large")
    checksum = hashlib.sha256((url + "\n" + raw).encode()).hexdigest()
    observed = observed_at or datetime.now(timezone.utc).isoformat()
    with closing(research_store._connect(path or research_store.DB_PATH)) as connection, connection:
        _schema(connection)
        existing = connection.execute("SELECT id FROM market_snapshots WHERE symbol=? AND range_value=? AND interval=? AND checksum=?", (symbol, range_value, interval, checksum)).fetchone()
        if existing:
            snapshot_id = existing["id"]
            connection.execute("UPDATE market_snapshots SET checked_at=? WHERE id=?", (observed, snapshot_id))
        else:
            cursor = connection.execute("INSERT INTO market_snapshots (symbol, range_value, interval, source_url, first_observed_at, checked_at, checksum, bar_count, payload_json) VALUES (?,?,?,?,?,?,?,?,?)", (symbol, range_value, interval, url, observed, observed, checksum, len(rows), raw))
            snapshot_id = cursor.lastrowid
            connection.executemany("INSERT INTO market_bars VALUES (?,?,?,?,?,?,?,?)", [(snapshot_id, *row) for row in rows])
        connection.executemany("INSERT OR REPLACE INTO market_events VALUES (?,?,?,?,?,?,?,?)", [(snapshot_id, row["event_id"], row["kind"], row["timestamp"], row.get("amount"), row.get("numerator"), row.get("denominator"), row["currency"]) for row in normalize_events(payload)])
    return read_latest(symbol, range_value, interval, path=path)


def read_latest(symbol, range_value, interval, *, path=None):
    source_url(symbol, range_value, interval)
    path = path or research_store.DB_PATH
    if not os.path.exists(path):
        return None
    with closing(research_store._connect(path)) as connection:
        if not research_store._has_table(connection, "market_snapshots"):
            return None
        row = connection.execute("SELECT * FROM market_snapshots WHERE symbol=? AND range_value=? AND interval=? AND source_url=? ORDER BY checked_at DESC, id DESC LIMIT 1", (symbol, range_value, interval, source_url(symbol, range_value, interval))).fetchone()
    if not row:
        return None
    result = dict(row)
    result["payload"] = json.loads(result.pop("payload_json"))
    normalize(symbol, result["payload"])
    return result


def _response(snapshot, status, attempted_at, *, storage="saved"):
    payload = json.loads(json.dumps(snapshot["payload"], allow_nan=False))
    payload["cache"] = {"status": status, "storage": storage, "snapshot_id": snapshot.get("id"),
                        "source_url": snapshot["source_url"], "fetched_at": snapshot["checked_at"],
                        "first_observed_at": snapshot["first_observed_at"], "attempted_at": attempted_at,
                        "ttl_seconds": TTL_SECONDS, "bar_count": snapshot["bar_count"],
                        "adjustment_policy": "來源 OHLC 與 adjclose 原樣保存，不另行復權；尚未核對公司行動。",
                        "backtest_eligible": False}
    return payload


def get_chart(symbol, range_value, interval, fetch, *, path=None, force=False, now=None):
    url = source_url(symbol, range_value, interval)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("chart clock needs a timezone")
    observed = now.astimezone(timezone.utc).isoformat()
    lock_key = int(hashlib.sha256((symbol + range_value + interval).encode()).hexdigest()[:8], 16) % len(_LOCKS)
    with _LOCKS[lock_key]:
        try:
            cached = read_latest(symbol, range_value, interval, path=path)
        except (OSError, sqlite3.DatabaseError, ValueError, TypeError) as exc:
            log.warning("Chart cache read unavailable: %s", exc)
            cached = None
        if cached and not force:
            try:
                age = (now - datetime.fromisoformat(cached["checked_at"])).total_seconds()
            except (ValueError, TypeError):
                age = -1
            if 0 <= age < TTL_SECONDS:
                return _response(cached, "cache", observed)
        try:
            payload = fetch(url)
            rows = normalize(symbol, payload)
            if len(json.dumps(payload, allow_nan=False).encode()) > 20_000_000:
                raise ValueError("chart response too large")
        except Exception:
            if cached:
                return _response(cached, "stale", observed)
            raise
        try:
            snapshot = save_snapshot(symbol, range_value, interval, payload, path=path, observed_at=observed)
            return _response(snapshot, "live", observed)
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Chart cache write unavailable: %s", exc)
            snapshot = {"payload": payload, "source_url": url, "checked_at": observed,
                        "first_observed_at": observed, "bar_count": len(rows)}
            return _response(snapshot, "live", observed, storage="unavailable")
