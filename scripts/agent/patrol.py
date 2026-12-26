"""Once-a-day portfolio check. Deterministic, so it works without the model."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime

from .. import state_store
from .evidence import TAIPEI
from .prices import plain

MOVE_PCT = 5
_LOCK = threading.Lock()


def inspect(state, prices, announcements) -> dict:
    alerts, missing = [], []
    for holding in state["holdings"]:
        symbol, name = holding["symbol"], holding["name"]
        price = prices.get(symbol) or {}
        if price.get("price") is None:
            missing.append({"symbol": symbol, "name": name, "reason": price.get("label") or "查不到價格"})
        else:
            source = {"name": price["label"], "url": price.get("official_url") if price["status"] == "match" else price.get("url"), "as_of": price["as_of"]}
            levels, value = state["sltp"].get(symbol, {}), price["price"]
            base = {"symbol": symbol, "name": name, "source": source}
            if levels.get("slPrice") and value <= levels["slPrice"]:
                alerts.append({**base, "level": "high", "type": "stop_loss", "text": f"收盤 {plain(value)}，已到停損價 {plain(levels['slPrice'])}"})
            if levels.get("tpPrice") and value >= levels["tpPrice"]:
                alerts.append({**base, "level": "high", "type": "take_profit", "text": f"收盤 {plain(value)}，已到停利價 {plain(levels['tpPrice'])}"})
            change = price.get("change_pct")
            if change is not None and abs(change) >= MOVE_PCT:
                alerts.append({**base, "level": "medium", "type": "move", "text": f"單日{'上漲' if change > 0 else '下跌'} {plain(abs(change))}%，收盤 {plain(value)}"})
        for item in announcements.get(symbol, []):
            alerts.append({"symbol": symbol, "name": name, "level": "info", "type": "announcement", "text": item["title"], "source": item["source"]})
    order = {"high": 0, "medium": 1, "info": 2}
    alerts.sort(key=lambda row: order[row["level"]])
    return {"alerts": alerts, "missing": missing, "checked": len(state["holdings"]) - len(missing), "total": len(state["holdings"]),
            "levels_set": sum(1 for h in state["holdings"] if state["sltp"].get(h["symbol"]))}


def today(now=None) -> str:
    return (now or datetime.now(TAIPEI)).astimezone(TAIPEI).date().isoformat()


def stored(*, now=None, path=None):
    with closing(state_store.connect(path)) as db:
        row = db.execute("SELECT created_at, body FROM patrols WHERE day=?", (today(now),)).fetchone()
    return {"day": today(now), "created_at": row[0], **json.loads(row[1])} if row else None


def run(price, announcements, *, force=False, now=None, path=None) -> dict:
    with _LOCK:
        state = state_store.read(path)
        scope = json.dumps([[row["symbol"] for row in state["holdings"]], state["sltp"]], sort_keys=True)
        existing = stored(now=now, path=path)
        if existing and existing.get("scope") == scope and state["holdings"] and not force:
            return {**existing, "reused": True}
        if not state["holdings"]:
            return {"day": today(now), "status": "empty", "alerts": [], "missing": [], "checked": 0, "total": 0, "levels_set": 0}
        symbols = [row["symbol"] for row in state["holdings"]]
        with ThreadPoolExecutor(4) as pool:
            found = dict(zip(symbols, pool.map(price, symbols)))
        try:
            notices, notice_error = announcements(symbols), None
        except Exception:
            notices, notice_error = {}, "官方公告暫時無法讀取"
        body = {"status": "ok", "scope": scope, "announcement_error": notice_error, **inspect(state, found, notices)}
        created = state_store.now_iso()
        if body["checked"]:  # A total outage must not use up today's check.
            with closing(state_store.connect(path)) as db:
                db.execute("INSERT OR REPLACE INTO patrols VALUES(?,?,?)", (today(now), created, json.dumps(body, ensure_ascii=False)))
        return {"day": today(now), "created_at": created, **body}
