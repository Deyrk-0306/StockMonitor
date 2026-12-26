"""Daily advice on current holdings.

Rules choose which holdings deserve attention and which actions are allowed.
The model only picks one of those actions and explains it, and every sentence
still has to pass the evidence gate. Nothing here can write or trade.
"""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date

from .. import institutional_store, state_store
from . import llm
from .evidence import EvidenceBook, gate
from .patrol import today
from .prices import plain
from .runner import parse
from .tools import ToolError

MAX_PICKS = 3
MIN_WEIGHT = 1      # Souvenir shares are not worth a model run.
HEAVY_WEIGHT = 40
ADD_WEIGHT = 20     # Above this, never suggest adding.
NEAR_STOP = 3
DEEP_LOSS = -20
MOVE = 5
READS = ("get_technicals", "get_fundamentals", "get_institutional")
SECTIONS = {"support": "advice", "against": "risk", "invalid_if": "risk"}
HOLD, WATCH, REDUCE, ADD = "續抱", "留意", "考慮減碼", "考慮加碼"

SYSTEM = """你是本機股票研究助理，使用繁體中文（台灣用語）。使用者持有{name}（{symbol}）。
只能使用下面提供的資料，不可憑記憶補充，不可提到其他公司。不保證報酬。
從這些選項選一個建議：{actions}。
輸出 JSON：{{"action":"選項","support":[{{"text":"一句話","evidence":["E1"]}}],"against":[…],"invalid_if":[…]}}
- support：支持這個建議的資料，1 到 3 條。
- against：不利於這個建議的資料，1 到 2 條。
- invalid_if：出現什麼情況就要重新考慮，1 條，只用資料裡已有的價位或指標數字。
- 只描述目前狀況，不推論之後會漲或會跌，例如不可寫「仍有上漲空間」。
- 200 日均線代表長期，50 日代表中期，20 日代表短期。invalid_if 要寫還沒發生的事：已經低於某條均線時，寫「若站回」那條均線，不寫「若跌破」。
- 每條都要附 evidence。數字照抄，可以四捨五入，不可自己計算或訂出新的價位。
- 提到數字時寫出公司名稱。pnl_pct 是未實現損益。vs_ma50_pct 是負數代表股價低於 50 日均線。
- text 不要寫欄位的英文名稱、網址或來源編號。用本益比、殖利率、停損、停利等台灣說法。"""
ENTRY = {"type": "array", "minItems": 1, "maxItems": 3, "items": {"type": "object", "properties": {
    "text": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}}}, "required": ["text", "evidence"]}}


def _schema(actions):
    return {"type": "object", "properties": {"action": {"type": "string", "enum": actions}, **{key: ENTRY for key in SECTIONS}},
            "required": ["action", *SECTIONS]}


def scope_of(state) -> str:
    return json.dumps([[[row["symbol"], row["qty"], row["cost"]] for row in state["holdings"]], state["sltp"]], sort_keys=True)


def selling_streak(symbol, *, path=None) -> int:
    """Consecutive stored reports with net selling. A gap in the record ends it."""
    count, later = 0, None
    for item in institutional_store.profile(symbol, path=path, limit=10)["history"]:
        day, total = date.fromisoformat(item["reported_date"]), (item["values"] or {}).get("total")
        if total is None or total >= 0 or (later and (later - day).days > 4):
            break
        count, later = count + 1, day
    return count


def gather(box, row, as_of) -> dict:
    """One holding, one evidence book: another company's numbers cannot leak in."""
    symbol, found, gaps = row["symbol"], {}, []
    fields = ("price", "change_pct", "weight_pct", "pnl_pct", "stop_loss", "take_profit")
    own = {"symbol": symbol, **{key: row[key] for key in fields if row.get(key) is not None}}
    if own.get("stop_loss") and own.get("price"):
        own["above_stop_pct"] = round((own["price"] / own["stop_loss"] - 1) * 100, 2)
    found["portfolio"] = box._evidence("portfolio", "本機持股＋Yahoo Finance 收盤價", None, as_of, state_store.now_iso(), own)
    for name in READS:
        if name != "get_technicals" and not symbol.endswith((".TW", ".TWO")):
            continue
        try:
            output = box.call(name, {"symbol": symbol})
        except ToolError as exc:
            gaps.append(str(exc))
            continue
        for item in output.get("results") or [output]:
            found[box.book.items[item["evidence_id"]]["kind"]] = item
    try:
        streak = selling_streak(symbol, path=box.research_path) if "institutional" in found else 0
    except (ValueError, KeyError, TypeError):
        streak = 0
    if streak >= 3:
        found["institutional"]["data"]["近期紀錄"] = f"最近 {streak} 份資料連續賣超"
    return {"found": found, "gaps": gaps, "streak": streak}


def signals(row, facts) -> list[dict]:
    """Fixed thresholds. Old data never raises a signal."""
    found, rows = facts["found"], []
    own = found["portfolio"]
    fresh = lambda kind: found[kind]["data"] if kind in found and not found[kind]["stale"] else {}

    def add(kind, tone, score, text, source):
        rows.append({"type": kind, "tone": tone, "score": score, "text": text, "evidence": [source["evidence_id"]]})

    data, weight = fresh("portfolio"), row.get("weight_pct")
    price, stop, target = data.get("price"), data.get("stop_loss"), data.get("take_profit")
    if price and stop and price <= stop:
        add("stop", "risk", 100, f"收盤 {plain(price)}，已到停損價 {plain(stop)}", own)
    elif price and stop and data["above_stop_pct"] <= NEAR_STOP:
        add("near_stop", "risk", 80, f"收盤 {plain(price)}，離停損價 {plain(stop)} 剩 {plain(data['above_stop_pct'])}%", own)
    if price and target and price >= target:
        add("target", "risk", 90, f"收盤 {plain(price)}，已到停利價 {plain(target)}", own)
    if data and weight is not None and weight >= HEAVY_WEIGHT:
        add("heavy", "risk", 60, f"占總持股 {plain(weight)}%", own)
    if data.get("pnl_pct") is not None and data["pnl_pct"] <= DEEP_LOSS:
        add("loss", "risk", 55, f"未實現虧損 {plain(abs(data['pnl_pct']))}%", own)
    if data.get("change_pct") is not None and abs(data["change_pct"]) >= MOVE:
        add("move", "risk" if data["change_pct"] < 0 else "neutral", 45, f"單日{'上漲' if data['change_pct'] > 0 else '下跌'} {plain(abs(data['change_pct']))}%", own)
    trend = fresh("technical")
    above = {n: trend.get(f"vs_ma{n}_pct") for n in (50, 200)}
    below = [n for n in (200, 50) if above[n] is not None and above[n] < 0]
    if below:
        add("trend", "risk", 50 if below[0] == 200 else 30, f"收盤低於 {below[0]} 日均線 {plain(abs(above[below[0]]))}%", found["technical"])
    if trend.get("rsi14", 50) >= 75:
        add("hot", "risk", 35, f"RSI {plain(trend['rsi14'])}，短線偏熱", found["technical"])
    chips = fresh("institutional")
    if chips and facts["streak"] >= 3:
        add("selling", "risk", 40, f"最近 {facts['streak']} 份法人資料都是賣超", found["institutional"])
    if not any(item["tone"] == "risk" for item in rows) and all(value is not None and value > 0 for value in above.values()) \
            and chips.get("三大法人當日合計買賣超", 0) > 0 and weight is not None and weight < ADD_WEIGHT:
        add("strong", "good", 20, "收盤高於 50 與 200 日均線，三大法人買超", found["technical"])
        rows[-1]["evidence"].append(found["institutional"]["evidence_id"])
    return sorted(rows, key=lambda item: -item["score"])


def lacking(symbol, found) -> str | None:
    """Why the data cannot carry advice today, or None."""
    usable = {kind for kind, item in found.items() if not item["stale"]}
    if "portfolio" not in usable:
        return "收盤價太舊"
    if "technical" not in usable:
        return "沒有可用的近期日線"
    if symbol.endswith((".TW", ".TWO")) and not usable & {"fundamental", "valuation", "institutional"}:
        return "財報、估值與法人資料都太舊或缺少"
    return None


def allowed(symbol, weight, found_signals) -> list[str]:
    """The model can only choose among actions the rules permit."""
    types, tones = {item["type"] for item in found_signals}, {item["tone"] for item in found_signals}
    actions = [WATCH] if "stop" in types else [HOLD, WATCH]
    if "risk" in tones:
        actions.append(REDUCE)
    elif "strong" in types and weight is not None and weight < ADD_WEIGHT:
        actions.append(ADD)
    return actions


def _wrong_side(text, trend) -> bool:
    """Catch 高於 50 日均線 when the close is below it."""
    for clause in re.split(r"[，。；,;]", text):
        if re.search(r"均線[^，。；]{0,6}(高於|低於)", clause):
            continue
        up, down = re.search(r"高於|站上|站穩|突破|之上", clause), re.search(r"低於|跌破|之下", clause)
        if bool(up) == bool(down):
            continue
        for n in re.findall(r"(?<!\d)(20|50|200)\s*日", clause) + re.findall(r"MA\s*(20|50|200)", clause, re.I):
            value = trend.get(f"vs_ma{n}_pct")
            if value and (value > 0) != bool(up):
                return True
    return False


def _checked(answer, book, trend, actions):
    result, removed = {}, []
    for key, kind in SECTIONS.items():
        entries = answer.get(key)
        outcome = gate({"claims": [{**entry, "kind": kind} for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []}, book)
        kept = []
        for claim in outcome["claims"]:
            # A condition describes the future, so it may name the other side.
            if key != "invalid_if" and _wrong_side(claim["text"], trend):
                removed.append({"text": claim["text"], "reason": "和均線的高低關係相反"})
            else:
                kept.append(claim)
        result[key] = kept[:3]
        removed += outcome["removed"]
    missing = [key for key in SECTIONS if not result[key]]
    if answer.get("action") not in actions:
        missing.insert(0, "action")
    return (None if missing else {"action": answer["action"], **result}), removed, missing


def explain(row, facts, found_signals, book, *, model, chat):
    actions = allowed(row["symbol"], row.get("weight_pct"), found_signals)
    material = [{"evidence_id": item["evidence_id"], "source": item["source"], "as_of": item["as_of"], "data": item["data"]}
                for item in facts["found"].values() if not item["stale"]]
    messages = [{"role": "system", "content": SYSTEM.format(name=row["name"], symbol=row["symbol"], actions="、".join(actions))},
                {"role": "user", "content": "今天的提醒：" + "；".join(item["text"] for item in found_signals) + "\n資料：" + json.dumps(material, ensure_ascii=False)}]
    # Stale items stay out of reach: the gate must not accept a guessed ID.
    usable = EvidenceBook(book.today)
    usable.items = {item["evidence_id"]: book.items[item["evidence_id"]] for item in material}
    usable.names, usable.asked = book.names, book.asked
    trend, withheld = (facts["found"].get("technical") or {}).get("data", {}), 0
    for _ in range(2):
        reply = chat(model, messages, schema=_schema(actions)).get("content") or "{}"
        result, removed, missing = _checked(parse(reply), usable, trend, actions)
        withheld = len(removed)
        if result:
            return result, withheld
        problems = [f"- {item['text']}（{item['reason']}）" for item in removed] + [f"- {key} 沒有可用內容" for key in missing]
        messages += [{"role": "assistant", "content": reply}, {"role": "user", "content": "以下內容未通過檢查：\n" + "\n".join(problems) + "\n請修正，重新輸出完整 JSON。"}]
    return None, withheld


def build(make, *, model=llm.DEFAULT_MODEL, chat=llm.chat, progress=lambda **_: None, wait=lambda: None) -> dict:
    """make(question, book) returns a read-only-by-use Toolbox."""
    main = make("我的持股", EvidenceBook())
    portfolio = main.call("get_portfolio", {})
    rows = portfolio["data"]["holdings"]
    missing = [{"name": row["name"], "reason": row["price_check"]} for row in rows if row.get("price") is None]
    small = [row["name"] for row in rows if row.get("price") is not None and row.get("weight_pct") is not None and row["weight_pct"] < MIN_WEIGHT]
    review = [row for row in rows if row.get("price") is not None and row["name"] not in small]
    progress(label="整理持股資料", done=0, total=0)

    def prepare(row):
        box = make(f"{row['name']} {row['symbol']}", EvidenceBook(main.book.today))
        box._prices = main._prices
        facts = gather(box, row, portfolio["as_of"])
        return row, box.book, facts, signals(row, facts)

    with ThreadPoolExecutor(4) as pool:
        prepared = list(pool.map(prepare, review))
    flagged = sorted((item for item in prepared if item[3]), key=lambda item: (-item[3][0]["score"], -(item[0].get("weight_pct") or 0)))
    picks, items, model_error = flagged[:MAX_PICKS], [], None
    for index, (row, book, facts, found_signals) in enumerate(picks):
        progress(label=f"分析{row['name']}", done=index, total=len(picks), items=list(items))
        item = {"symbol": row["symbol"], "name": row["name"], "weight_pct": row.get("weight_pct"), "action": None, "reason": None,
                "signals": [{key: signal[key] for key in ("type", "tone", "text", "evidence")} for signal in found_signals],
                **{key: [] for key in SECTIONS}, "withheld": 0, "gaps": facts["gaps"]}
        problem = lacking(row["symbol"], facts["found"])
        if problem:
            item["reason"] = f"{problem}，今天不給建議"
        elif model_error:
            item["reason"] = model_error
        else:
            wait()
            try:
                result, item["withheld"] = explain(row, facts, found_signals, book, model=model, chat=chat)
                item.update(result or {"reason": "AI 的理由沒有通過來源檢查，今天不給建議"})
            except llm.ModelError as exc:
                model_error = item["reason"] = str(exc)
        used = {i for signal in found_signals for i in signal["evidence"]} | {i for key in SECTIONS for claim in item[key] for i in claim["evidence"]}
        item["sources"] = book.public(used)
        items.append(item)
    # No signal from old data is not an all-clear.
    thin = [{"name": row["name"], "reason": problem} for row, _, facts, found_signals in prepared
            if not found_signals and (problem := lacking(row["symbol"], facts["found"]))]
    return {"items": items, "thin": thin, "others": [{"name": row["name"], "text": found_signals[0]["text"]} for row, _, _, found_signals in flagged[MAX_PICKS:]],
            "reviewed": len(review), "missing": missing, "small": small, "total": len(rows), "model": model, "model_error": model_error}


class Daily:
    """One background run a day, repeated when the holdings change."""

    def __init__(self):
        self.lock, self.running, self.state, self.error = threading.Lock(), False, {}, None

    @staticmethod
    def stored(scope, *, now=None, path=None):
        with closing(state_store.connect(path)) as db:
            row = db.execute("SELECT created_at, body FROM advice WHERE day=?", (today(now),)).fetchone()
        body = json.loads(row[1]) if row else {}
        return {"status": "done", "day": today(now), "created_at": row[0], **{k: v for k, v in body.items() if k != "scope"}} if body.get("scope") == scope else None

    def read(self, *, now=None, path=None) -> dict:
        with self.lock:
            if self.running:
                return {"status": "running", **self.state}
            error, last = self.error, self.state.get("last")
        state = state_store.read(path)
        if not state["holdings"]:
            return {"status": "empty"}
        scope = scope_of(state)
        found = self.stored(scope, now=now, path=path)
        if found:
            return found
        if last and last["scope"] == scope and last["day"] == today(now):  # Finished, but not good enough to keep.
            return {"status": "done", **{k: v for k, v in last.items() if k != "scope"}}
        return {"status": "error", "error": error} if error else {"status": "none"}

    def start(self, make, *, force=False, now=None, path=None, chat=llm.chat, wait=lambda: None) -> dict:
        state = state_store.read(path)
        if not state["holdings"]:
            return {"status": "empty"}
        if not force:
            found = self.stored(scope_of(state), now=now, path=path)
            if found:
                return found
        with self.lock:
            if self.running:
                return {"status": "running", **self.state}
            self.running, self.error, self.state = True, None, {"label": "整理持股資料", "done": 0, "total": 0, "items": []}
        threading.Thread(target=self._work, args=(make, now, path, chat, wait), daemon=True).start()
        return {"status": "running", **self.state}

    def _work(self, make, now, path, chat, wait):
        last = None
        try:
            for _ in range(3):
                scope = scope_of(state_store.read(path))
                body = {"scope": scope, **build(make, chat=chat, wait=wait, progress=lambda **step: self.state.update(step))}
                if scope_of(state_store.read(path)) == scope:
                    break
            created = state_store.now_iso()
            last = {"day": today(now), "created_at": created, **body}
            if body["reviewed"] and not body["model_error"]:  # An outage must not use up today's run.
                with closing(state_store.connect(path)) as db:
                    db.execute("INSERT OR REPLACE INTO advice VALUES(?,?,?)", (today(now), created, json.dumps(body, ensure_ascii=False)))
        except ToolError as exc:
            self.error = str(exc)
        except Exception:
            self.error = "今天的建議沒有完成，持股沒有被修改"
            raise
        finally:
            with self.lock:
                self.running, self.state = False, {"last": last} if last else {}


def wait_for(busy, *, limit=600, sleep=time.sleep):
    """The user's own question goes first."""
    def wait():
        for _ in range(limit):
            if not busy():
                return
            sleep(1)
    return wait
