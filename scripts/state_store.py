"""Private local state: holdings, stop levels and watchlist.

Every write appends a full revision, so any change can be undone. Nothing here
is sent to an external service.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

SYMBOL_RE = re.compile(r"^[A-Z0-9^.=_:-]{1,32}$")
MAX_HOLDINGS = 200
MAX_WATCH = 100
KEEP_REVISIONS = 200
KINDS = ("holdings", "sltp", "watchlist")


class Conflict(Exception):
    """The stored revision moved since the caller read it."""


def private_dir() -> str:
    """Outside the project, which may be a synced or shared folder."""
    return os.environ.get("STOCKMONITOR_STATE_DIR") or os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "StockMonitor")


def default_path() -> str:
    return os.path.join(private_dir(), "state.sqlite3")


def connect(path=None) -> sqlite3.Connection:
    path = path or default_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path, timeout=5, isolation_level=None)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS revisions(revision INTEGER PRIMARY KEY, created_at TEXT NOT NULL, reason TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS drafts(id TEXT PRIMARY KEY, created_at TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS agent_runs(id TEXT PRIMARY KEY, created_at TEXT NOT NULL, question TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS patrols(day TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS advice(day TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS momentum(period TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL);
    """)
    return db


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def symbol(value) -> str:
    text = str(value or "").strip().upper()
    if not SYMBOL_RE.fullmatch(text):
        raise ValueError("股票代號無效")
    return text


def number(value, label, *, positive=False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{label}必須是有限數字")
    if value < 0 or (positive and value == 0) or value > 1e12:
        raise ValueError(f"{label}超出允許範圍")
    return value


def clean(kind, value):
    if kind == "holdings":
        if not isinstance(value, list) or len(value) > MAX_HOLDINGS:
            raise ValueError("持股格式無效或超過 200 檔")
        rows = []
        for item in value:
            if not isinstance(item, dict):
                raise ValueError("持股格式無效")
            code = symbol(item.get("symbol"))
            rows.append({"symbol": code, "name": str(item.get("name") or code)[:80],
                         "qty": number(item.get("qty"), "股數"), "cost": number(item.get("cost"), "成本"),
                         "note": str(item.get("note") or "")[:500]})
        if len({row["symbol"] for row in rows}) != len(rows):
            raise ValueError("股票代號不可重複")
        return rows
    if kind == "sltp":
        if not isinstance(value, dict) or len(value) > MAX_HOLDINGS:
            raise ValueError("停損停利格式無效")
        result = {}
        for code, levels in value.items():
            if not isinstance(levels, dict) or set(levels) - {"slPrice", "tpPrice"}:
                raise ValueError("停損停利格式無效")
            kept = {key: number(levels[key], "價格", positive=True) for key in levels if levels[key] is not None}
            if "slPrice" in kept and "tpPrice" in kept and kept["slPrice"] >= kept["tpPrice"]:
                raise ValueError("停損價必須低於停利價")
            if kept:
                result[symbol(code)] = kept
        return result
    if kind == "watchlist":
        if not isinstance(value, list) or len(value) > MAX_WATCH:
            raise ValueError("觀察清單格式無效或超過 100 檔")
        return list(dict.fromkeys(symbol(item) for item in value))
    raise ValueError("不支援的資料類型")


def _latest(db):
    row = db.execute("SELECT revision, body FROM revisions ORDER BY revision DESC LIMIT 1").fetchone()
    return (row[0], json.loads(row[1])) if row else (0, {"holdings": [], "sltp": {}, "watchlist": []})


def _append(db, revision, reason, body):
    db.execute("INSERT INTO revisions VALUES(?,?,?,?)", (revision + 1, now_iso(), reason, json.dumps(body, ensure_ascii=False)))
    db.execute("DELETE FROM revisions WHERE revision <= ?", (revision + 1 - KEEP_REVISIONS,))


def _result(db):
    revision, body = _latest(db)
    count = db.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
    return {"revision": revision, "initialized": revision > 0, "can_undo": count > 1, **body}


def read(path=None) -> dict:
    with closing(connect(path)) as db:
        return _result(db)


def _write(path, revision, reason, change):
    with closing(connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            current, body = _latest(db)
            if current != revision:
                raise Conflict("資料已在其他地方更新，請重新整理後再試")
            _append(db, current, reason, change(db, current, body))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return _result(db)


def import_browser(payload, path=None) -> dict:
    """First run only: take over what the browser had."""
    if not isinstance(payload, dict) or set(payload) - set(KINDS):
        raise ValueError("匯入欄位無效")
    body = {"holdings": clean("holdings", payload.get("holdings", [])), "sltp": clean("sltp", payload.get("sltp", {})),
            "watchlist": clean("watchlist", payload.get("watchlist", []))}
    held = {row["symbol"] for row in body["holdings"]}
    body["sltp"] = {code: levels for code, levels in body["sltp"].items() if code in held}
    return _write(path, 0, "browser-import", lambda *_: body)


def replace(kind, value, revision, *, reason="edit", path=None) -> dict:
    value = clean(kind, value)

    def change(db, current, body):
        updated = {**body, kind: value}
        held = {row["symbol"] for row in updated["holdings"]}
        return {**updated, "sltp": {code: levels for code, levels in updated["sltp"].items() if code in held}}
    return _write(path, revision, reason, change)


def undo(revision, path=None) -> dict:
    def previous(db, current, body):
        row = db.execute("SELECT body FROM revisions WHERE revision < ? ORDER BY revision DESC LIMIT 1", (current,)).fetchone()
        if not row:
            raise ValueError("沒有可復原的變更")
        return json.loads(row[0])
    return _write(path, revision, "undo", previous)
