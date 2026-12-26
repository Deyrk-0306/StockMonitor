"""Whitelisted read tools plus a draft-only change tool."""

from __future__ import annotations

import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from .. import (announcement_store, cashflow_store, fundamentals_store, institutional_store, market_store,
                research_store, screening_store, state_store, war_room)
from . import evidence, granville, momentum, prices, questions

SCREEN_KEYS = ("min_yoy", "min_ytd", "min_eps", "min_op_margin", "max_pe", "max_pb", "min_yield", "max_liabilities")
CHANGE_WORDS = re.compile(r"改|設|加入|加進|新增|移除|刪|更新|調整|記錄|買了|賣了|幫我.*(停損|停利|觀察)")


TAIWAN_ONLY = "這項資料目前只支援台股"
ACTIONS = ("set_holding", "remove_holding", "set_levels", "add_watch", "remove_watch")


class ToolError(Exception):
    """Safe message returned to the model and shown as a data gap."""


def _spec(name, description, properties=None, required=()):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties or {}, "required": list(required)}}}


SYMBOL = {"symbol": {"type": "string", "description": "台股上市 2330.TW、上櫃 3680.TWO、美股 NVDA"}}
SPECS = [
    _spec("get_portfolio", "使用者的持股、成本、損益、權重、停損停利與觀察清單"),
    _spec("find_company", "用公司名稱或代號查台股代號", {"query": {"type": "string"}}, ["query"]),
    _spec("get_price", "最新收盤價與漲跌，已由程式比對來源", SYMBOL, ["symbol"]),
    _spec("get_technicals", "均線、RSI、近期報酬、一年高低點", SYMBOL, ["symbol"]),
    _spec("get_fundamentals", "台股獲利、毛利率、負債比、本益比、殖利率", SYMBOL, ["symbol"]),
    _spec("get_cashflow", "台股營業、投資、籌資現金流", SYMBOL, ["symbol"]),
    _spec("get_institutional", "台股三大法人買賣超", SYMBOL, ["symbol"]),
    _spec("get_announcements", "台股官方重大訊息", SYMBOL, ["symbol"]),
    _spec("get_news", "與股票相關的新聞標題", SYMBOL, ["symbol"]),
    _spec("get_dividends", "近年配息紀錄", SYMBOL, ["symbol"]),
    _spec("run_screener", "依條件篩選台股一般業", {key: {"type": "number"} for key in SCREEN_KEYS}),
    _spec("run_strategy", "執行使用者自己在股票池儲存的選股策略；不知道名稱時可省略 name", {"name": {"type": "string"}}),
    _spec("scan_granville", "用葛蘭碧法則掃描台股，找出出現買進訊號的公司。period 是均線天數，預設 200，可選 20、50、200", {"period": {"type": "integer", "enum": [20, 50, 200]}}),
    _spec("monthly_list", "本月選股名單：全台股營收動能強、股價又接近一年新高的 30 檔，附歷史回測與實際成績。使用者要找或推薦新股票、又沒指定條件時用這個"),
    _spec("propose_change", "只建立修改草稿，使用者確認後才會寫入。只有使用者明確要求修改時才能用", {
        "action": {"type": "string", "enum": list(ACTIONS), "description": "停損停利用 set_levels"},
        **SYMBOL, "qty": {"type": "number"}, "cost": {"type": "number"},
        "stop_loss": {"type": "number", "description": "停損價"}, "take_profit": {"type": "number", "description": "停利價"}}, ["action", "symbol"]),
]
LABELS = {"get_portfolio": "讀取持股", "find_company": "查公司代號", "get_price": "查價並比對來源", "get_technicals": "計算技術指標",
          "get_fundamentals": "查財報與估值", "get_cashflow": "查現金流", "get_institutional": "查法人買賣超", "get_announcements": "查官方公告",
          "get_news": "查新聞標題", "get_dividends": "查配息", "run_screener": "執行選股", "run_strategy": "執行你存的策略", "scan_granville": "葛蘭碧法則掃描", "monthly_list": "讀取本月選股名單", "propose_change": "建立修改草稿"}


def money(value) -> str | None:
    """Readable text so the model copies a figure instead of converting it."""
    if value is None:
        return None
    for unit, size in (("兆", 1e12), ("億", 1e8), ("萬", 1e4)):
        if abs(value) >= size:
            return f"{value / size:,.2f} {unit}"
    return f"{value:,.2f}"


def rounded(values, digits=2):
    return {key: round(value, digits) if isinstance(value, float) else value for key, value in values.items() if value is not None}


def technicals(rows) -> dict:
    closes = [row["close"] for row in rows]
    if len(closes) < 21:
        raise ToolError("日線不足 21 筆，無法計算技術指標")
    average = lambda n: round(sum(closes[-n:]) / n, 2) if len(closes) >= n else None
    gains = losses = 0.0
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gains, losses = sum(max(c, 0) for c in changes[:14]) / 14, sum(max(-c, 0) for c in changes[:14]) / 14
    for change in changes[14:]:
        gains, losses = (gains * 13 + max(change, 0)) / 14, (losses * 13 + max(-change, 0)) / 14
    last = closes[-1]
    result = {"close": round(last, 2), "ma20": average(20), "ma50": average(50), "ma200": average(200),
              "rsi14": round(100 - 100 / (1 + gains / losses), 1) if losses else 100.0 if gains else 50.0,
              "return_20d_pct": round((last / closes[-21] - 1) * 100, 2), "period_high": round(max(closes), 2), "period_low": round(min(closes), 2),
              "from_high_pct": round((last / max(closes) - 1) * 100, 2)}
    for key in ("ma20", "ma50", "ma200"):
        if result[key]:
            result["vs_" + key + "_pct"] = round((last / result[key] - 1) * 100, 2)
    return {key: value for key, value in result.items() if value is not None}


class Toolbox:
    def __init__(self, book, question, fetch_yahoo, fetch_official, *, state_path=None, research_path=None, data_dir=None, strategies=()):
        self.companies = questions.companies(research_path)
        question, self.assumed = questions.understand(question, self.companies)
        self.book, self.question = book, question
        self.fetch_yahoo, self.fetch_official = fetch_yahoo, fetch_official
        self.state_path, self.research_path, self.strategies = state_path, research_path, list(strategies)
        self.data_dir = data_dir or state_store.private_dir()
        self.drafts, self._prices, self.change_requested = [], {}, False
        self.list_only, self.clarify = set(), None  # stocks known only from the monthly list; a question back to the user
        self.findings = []  # claims the program states itself, so the model cannot leave them out
        self.read_outside_text, self._names = False, {}
        held = {row["symbol"]: row["name"] for row in state_store.read(state_path)["holdings"]}
        in_question = {**research_store.companies_in(question, path=research_path), **{code: name for code, name in held.items() if evidence.named(question, {code: name})}}
        book.names.update({**in_question, **held})
        book.asked |= set(in_question)

    def call(self, name, arguments) -> dict:
        handler = getattr(self, "_" + name, None) if name in LABELS else None
        if handler is None:
            raise ToolError("沒有這個工具")
        if not isinstance(arguments, dict):
            raise ToolError("工具參數格式錯誤")
        allowed = next(spec["function"]["parameters"]["properties"] for spec in SPECS if spec["function"]["name"] == name)
        arguments = {key: value for key, value in arguments.items() if key in allowed}
        try:
            if "symbol" in allowed:
                arguments["symbol"] = state_store.symbol(questions.lookup(arguments.get("symbol"), self.companies) or arguments.get("symbol"))
                if re.fullmatch(r"\d{4,6}[A-Z]?", arguments["symbol"]):
                    raise ToolError("台股代號要加 .TW 或 .TWO，可先用 find_company 查")
            return handler(**arguments)
        except ToolError:
            raise
        except (ValueError, TypeError) as exc:
            raise ToolError(str(exc)[:200] if isinstance(exc, ValueError) else "工具參數不完整") from exc
        except Exception as exc:
            raise ToolError("資料來源暫時無法讀取") from exc

    def _evidence(self, kind, source, url, as_of, fetched_at, data):
        if data.get("symbol"):
            name = self._company_name(data["symbol"])
            data, source = {"company": name, **data}, f"{name} · {source}"
        key = self.book.add(kind, source, url, as_of, fetched_at, data)
        return {"evidence_id": key, "source": source, "as_of": self.book.items[key]["as_of"], "stale": self.book.items[key]["stale"], "data": data}

    def _company_name(self, symbol):
        """The model must see whose data it got; a guessed code can be another company."""
        if symbol not in self.book.names:
            rows = research_store.list_universe(query=symbol, limit=5, path=self.research_path)["items"]
            self.book.names[symbol] = questions.INDEXES.get(symbol) or next((row["name"] for row in rows if row["symbol"] == symbol), symbol)
        return self.book.names[symbol]

    def price(self, symbol):
        if symbol not in self._prices:
            self._prices[symbol] = prices.latest(symbol, self.fetch_yahoo, self.fetch_official, path=self.research_path)
        return self._prices[symbol]

    def _taiwan(self, symbol):
        if not symbol.endswith((".TW", ".TWO")):
            raise ToolError(TAIWAN_ONLY)

    def _get_portfolio(self):
        state = state_store.read(self.state_path)
        if not state["holdings"]:
            raise ToolError("還沒有持股資料")
        with ThreadPoolExecutor(4) as pool:
            found = dict(zip([h["symbol"] for h in state["holdings"]], pool.map(self.price, [h["symbol"] for h in state["holdings"]])))
        fx = self.price("TWD=X")["price"] if any(p["currency"] == "USD" for p in found.values() if p["price"]) else 1
        rows, dates = [], []
        for item in state["holdings"]:
            price = found[item["symbol"]]
            row = {"symbol": item["symbol"], "name": item["name"], "qty": item["qty"], "cost": item["cost"], "price_check": price["label"]}
            if price["price"]:
                rate = fx if price["currency"] == "USD" else 1
                row.update(price=price["price"], change_pct=price["change_pct"], pnl_pct=round((price["price"] / item["cost"] - 1) * 100, 2) if item["cost"] else None,
                           value_twd=round(price["price"] * item["qty"] * rate) if rate else None,
                           pnl_twd=round((price["price"] - item["cost"]) * item["qty"] * rate) if rate else None)
                dates.append(price["as_of"])
            levels = state["sltp"].get(item["symbol"], {})
            row.update({key: levels[field] for key, field in (("stop_loss", "slPrice"), ("take_profit", "tpPrice")) if field in levels})
            rows.append(row)
        complete = all(row.get("value_twd") is not None for row in rows)
        total = sum(row.get("value_twd") or 0 for row in rows)
        if complete and total:
            for row in rows:
                row["weight_pct"] = round(row["value_twd"] / total * 100, 1)
        data = {"holdings": rows, "watchlist": state["watchlist"], "complete": complete}
        if complete:
            pnl = sum(row["pnl_twd"] for row in rows)
            data.update(total_value_twd=total, total_value=money(total), total_pnl_twd=pnl, total_pnl=money(pnl))
        return self._evidence("portfolio", "本機持股＋Yahoo Finance 收盤價", None, min(dates) if dates else None, state_store.now_iso(), data)

    def _find_company(self, query):
        code = questions.lookup(query, self.companies)
        if code in questions.INDEXES:
            self.book.names[code] = questions.INDEXES[code]
            return {"matches": [{"symbol": code, "name": questions.INDEXES[code], "market": "指數"}], "note": "只供查代號，不能當作建議來源"}
        items = research_store.list_universe(query=str(query)[:40], limit=5, path=self.research_path)["items"]
        if not items:
            close = [code] if code in self.companies else questions.similar(query, self.companies)
            if len(close) != 1:
                if close:
                    self.clarify = f"找不到「{str(query)[:20]}」。你是指" + "、".join(f"{self.companies[item]}（{item.split('.')[0]}）" for item in close[:4]) + "嗎？"
                raise ToolError(self.clarify if close else "找不到這家台股公司")
            name = self.companies[close[0]]
            if name not in self.question:
                self.assumed.append(f"把「{str(query)[:20]}」當成{name}（{close[0].split('.')[0]}）")
            items = [{"symbol": close[0], "name": name, "market": "TWSE" if close[0].endswith(".TW") else "TPEx"}]
        self._names.update({row["symbol"]: row["name"] for row in items})
        self.book.names.update(self._names)
        return {"matches": [{"symbol": row["symbol"], "name": row["name"], "market": row["market"]} for row in items],
                "note": "只供查代號，不能當作建議來源"}

    def _get_price(self, symbol):
        result = self.price(symbol)
        if result["price"] is None:
            raise ToolError(result["label"])
        data = {key: result[key] for key in ("symbol", "price", "previous_close", "change_pct", "currency") if result[key] is not None}
        data["check"] = result["label"] + (f"（{result['check']['checked_date']}）" if result["check"].get("checked_date") else "")
        source = "Yahoo Finance＋證交所" if result["status"] == "match" else "Yahoo Finance（單一來源）"
        return self._evidence("price", source, result["official_url"] if result["status"] == "match" else result["url"], result["as_of"], result["fetched_at"], data)

    def _get_technicals(self, symbol):
        if self.price(symbol)["status"] == "mismatch":
            raise ToolError(prices.LABELS["mismatch"])
        payload = market_store.get_chart(symbol, "1y", "1d", self.fetch_yahoo, path=self.research_path)
        rows = prices.daily_rows(payload)
        return self._evidence("technical", "依 Yahoo Finance 日線計算", f"https://finance.yahoo.com/quote/{symbol}", rows[-1]["date"] if rows else None,
                              payload.get("cache", {}).get("fetched_at"), {"symbol": symbol, **technicals(rows)})

    def _get_fundamentals(self, symbol):
        self._taiwan(symbol)
        profile = fundamentals_store.profile(symbol, path=self.research_path)
        results = []
        income = profile["sections"].get("income") or {}
        if income.get("status") == "available":
            values = income["values"]
            data = {"symbol": symbol, "period_end": income["period_end"], "basis": "年初至期末累計", "eps": values.get("eps"),
                    "revenue_twd": money(values["revenue"] * 1000) if values.get("revenue") is not None else None,
                    "net_profit_twd": money(values["net_profit"] * 1000) if values.get("net_profit") is not None else None, **rounded(profile.get("metrics") or {})}
            results.append(self._evidence("fundamental", "公開資訊觀測站財報", income["source"]["source_url"], income["period_end"], income["source"]["fetched_at"],
                                          {key: value for key, value in data.items() if value is not None}))
        value = profile["sections"].get("valuation") or {}
        if value.get("status") == "available":
            results.append(self._evidence("valuation", "交易所公布估值", value["source"]["source_url"], value["period_end"], value["source"]["fetched_at"],
                                          {"symbol": symbol, **rounded(value["values"])}))
        if not results:
            raise ToolError("本機沒有這檔的財報，可到股票池更新研究資料")
        return {"results": results}

    def _get_cashflow(self, symbol):
        self._taiwan(symbol)
        current = cashflow_store.profile(symbol, path=self.research_path).get("current") or {}
        if current.get("status") != "available":
            raise ToolError("本機沒有這檔的現金流資料")
        names = {"operating": "營業現金流", "investing": "投資現金流", "financing": "籌資現金流", "cash_end": "期末現金"}
        return self._evidence("cashflow", "公開資訊觀測站現金流量表", "https://mopsov.twse.com.tw/mops/web/t163sb20", current["period_end"], current["source"]["fetched_at"],
                              {"symbol": symbol, "period_end": current["period_end"], "basis": "年初至期末累計",
                               **{label: money(current["values"][key] * 1000) for key, label in names.items() if current["values"].get(key) is not None}})

    def _get_institutional(self, symbol):
        self._taiwan(symbol)
        current = institutional_store.profile(symbol, path=self.research_path, limit=1).get("current") or {}
        if current.get("status") != "available":
            raise ToolError("本機沒有這檔的法人資料，可到個股研究更新")
        names = {"foreign_ex_dealers": "外資當日買賣超", "trust": "投信當日買賣超", "dealer": "自營商當日買賣超", "total": "三大法人當日合計買賣超"}
        return self._evidence("institutional", "交易所三大法人買賣超", current["source"]["source_url"], current["reported_date"], current["source"]["fetched_at"],
                              {"symbol": symbol, "unit": "張，正數買超、負數賣超",
                               **{label: round(current["values"][key] / 1000) for key, label in names.items() if current["values"].get(key) is not None}})

    def _get_announcements(self, symbol):
        self._taiwan(symbol)
        profile = announcement_store.profile(symbol, path=self.research_path, limit=5)
        source = profile.get("source")
        if not source:
            raise ToolError("本機還沒有官方公告資料")
        self.read_outside_text = True
        items = [{"title": row.get("title"), "time": row.get("statement_at")} for row in profile["items"]]
        return self._evidence("announcement", "公開資訊觀測站重大訊息", source.get("dataset_url") or source["source_url"], source["source_reported_date"], source["fetched_at"],
                              {"symbol": symbol, "items": items, "note": None if items else "這份公告清單中沒有這家公司；不代表沒有其他消息"})

    def _get_news(self, symbol):
        self._taiwan(symbol)
        items = [row for row in war_room.profile([symbol], path=self.research_path)["items"] if symbol in (row.get("related_symbols") or [])][:4]
        if not items:
            raise ToolError("本機快照沒有相關新聞標題")
        self.read_outside_text = True
        return {"results": [self._evidence("news", row["provider"] + "（標題，未查證）", row["url"], row["published_at"], row["fetched_at"],
                                           {"symbol": symbol, "title": row["title"]}) for row in items]}

    def _get_dividends(self, symbol):
        with open(os.path.join(self.data_dir, "dividend.json"), encoding="utf-8") as handle:
            stored = json.load(handle)
        rows = ((stored.get("data") or {}).get(symbol) or {}).get("dividends") or []
        if not rows:
            raise ToolError("本機沒有這檔的配息紀錄")
        return self._evidence("dividend", "Yahoo Finance 配息紀錄", f"https://finance.yahoo.com/quote/{symbol}/history?filter=div", stored.get("fetched_at"), stored.get("fetched_at"),
                              {"symbol": symbol, "dividends": [{"date": row["date_str"], "amount": row["amount"]} for row in rows[:6]]})

    def _run_screener(self, **criteria):
        criteria = {key: value for key, value in criteria.items() if value is not None}
        if not criteria:
            raise ToolError("請至少給一個篩選條件")
        return self._screen(criteria, "本機選股器")

    def _run_strategy(self, name=None):
        """The user's own rules, exactly as saved; the model cannot loosen them."""
        if not self.strategies:
            raise ToolError("還沒有儲存選股策略，請先到「股票池」設定條件並儲存，或直接說出條件")
        name = str(name or "").strip()
        found = [item for item in self.strategies if item["name"] == name] or [item for item in self.strategies if name and name in item["name"]]
        if not name and len(self.strategies) == 1:
            found = self.strategies
        if len(found) != 1:
            raise ToolError("請指定要用哪個策略：" + "、".join(item["name"] for item in self.strategies))
        return self._screen(found[0]["criteria"], f"你的策略「{found[0]['name']}」")

    def _scan_granville(self, period=None):
        chosen = period in (20, 50, 200)
        held = {row["symbol"] for row in state_store.read(self.state_path)["holdings"]}
        companies = [row for row in granville.pool(path=self.research_path) if row["symbol"] not in held]
        if not companies:
            raise ToolError("本機沒有台股財報，請先到股票池更新研究資料")
        closes = granville.history([row["symbol"] for row in companies], self.fetch_yahoo)
        items, notes = [], []
        for days in ([period] if chosen else [200, 50]):
            found = granville.scan(companies, closes, days, wanted=3 - len(items))
            if not found["checked"]:
                raise ToolError("行情來源暫時無法讀取")
            seen = {row["symbol"] for row in items}
            items += [{**row, "period": days} for row in found["items"] if row["symbol"] not in seen]
            notes.append({"均線天數": days, "可判讀家數": found["checked"], "出現買進訊號家數": found["matched"], "as_of": found["as_of"]})
            if len(items) >= 3:
                break
        return self._granville_report(items, notes, len(companies))

    def _granville_report(self, items, notes, pool_size):
        self.book.names.update({row["symbol"]: row["name"] for row in items})
        results = [self._evidence("technical", "葛蘭碧法則（依 Yahoo Finance 日線計算）", f"https://finance.yahoo.com/quote/{row['symbol']}", row["as_of"], state_store.now_iso(),
                                  {"symbol": row["symbol"], "葛蘭碧訊號": granville.RULES[row["rule"] - 1], "close": round(row["close"], 2), f"ma{row['period']}": round(row["ma"], 2),
                                   f"vs_ma{row['period']}_pct": round(row["bias_pct"], 2), "均線方向": row["direction"], "均線近 5 日變化百分比": round(row["slope_pct"], 2), "這個訊號的歷史回測": granville.track_record(row["rule"], row["period"]) or "沒有回測資料"}) for row in items]
        results.append(self._evidence("technical", "葛蘭碧法則掃描範圍", None, notes[0]["as_of"], state_store.now_iso(),
                                      {"範圍": f"獲利最高的 {pool_size} 家上市櫃公司，不含已持有", "掃描": [{key: value for key, value in note.items() if key != "as_of"} for note in notes], "列出的公司": [row["name"] for row in items], "列出家數": len(items), "目標家數": 3}))
        self.findings = []
        for result, row in zip(results, items):
            self.findings.append({"kind": "fact", "text": f"{row['name']}收盤 {round(row['close'], 2)}，出現「{granville.RULES[row['rule'] - 1]}」，高於 {row['period']} 日均線 {row['bias_pct']:.2f}%", "evidence": [result["evidence_id"]]})
        for rule, period in dict.fromkeys((row["rule"], row["period"]) for row in items):
            record = granville.track_record(rule, period)
            source = next(result["evidence_id"] for result, row in zip(results, items) if (row["rule"], row["period"]) == (rule, period))
            if record:
                rate = record["贏過同批股票平均的比例百分比"]
                self.findings.append({"kind": "risk", "text": f"歷史回測：「{granville.RULES[rule - 1]}」（{period} 日均線）出現 {record['訊號次數']} 次，持有 {record['持有交易日']} 個交易日後有 {rate}% 贏過同批股票平均" + ("，過去沒有優勢" if rate < 50 else ""), "evidence": [source]})
        if len(items) < 3:
            self.findings.append({"kind": "fact", "text": f"這次只找到 {len(items)} 檔符合葛蘭碧買進訊號，沒有湊滿 3 檔", "evidence": [results[-1]["evidence_id"]]})
        return {"results": results, "note": "只代表收盤價與均線的型態，不代表一定會漲。訊號、均線與歷史回測會由程式列在答案最前面，不用重複；你只要補充基本面的支持與反對理由。不可湊數"}

    def _monthly_list(self):
        rows = momentum.records(self.state_path)
        if not rows:
            raise ToolError("本月名單還在準備，完成後會出現在「股票池」")
        current, held = rows[0], {row["symbol"] for row in state_store.read(self.state_path)["holdings"]}
        items = current["items"]
        self.book.names.update({row["symbol"]: row["name"] for row in items})
        self.list_only = {row["symbol"] for row in items} - held - self.book.asked
        source, now = "本月選股名單（公開資訊觀測站月營收、Yahoo Finance 日線計算）", state_store.now_iso()
        results = [self._evidence("screener", source, momentum.REVENUE_PAGE, current["as_of"], current["created_at"], {
            "symbol": row["symbol"], "名次": place, "收盤價": round(row["close"], 2), "近三個月營收年增百分比": round(row["growth"] * 100, 1), "股價是一年最高的百分比": round(row["high"] * 100, 1),
            "已持有": row["symbol"] in held}) for place, row in enumerate(items[:5], 1)]
        self.findings = [{"kind": "fact", "text": f"{row['name']}是名單第 {place} 名：近三個月營收年增 {row['growth'] * 100:.1f}%，股價是一年最高的 {row['high'] * 100:.1f}%" + ("（你已持有）" if row["symbol"] in held else ""),
                          "evidence": [result["evidence_id"]]} for place, (row, result) in enumerate(zip(items[:5], results), 1)]
        test = momentum.backtest_summary()
        if test:
            late = test["late"]
            key = self.book.add("screener", "本月選股法的歷史回測", None, now, now, {
                "期間": f"{test['split']} 到 {test['to']}", "月數": late["months"], "每月比同批股票平均多賺的百分比": late["vs_average"]["monthly_pct"], "贏過平均的月份百分比": late["vs_average"]["months_won_pct"],
                "贏過0050的月份百分比": late["vs_0050"]["months_won_pct"], "單檔贏過平均的百分比": late["pick_beats_average_pct"], "最大跌幅百分比": late["worst_fall_pct"], "檔數": len(items)})
            self.findings.append({"kind": "risk", "text": f"回測要一次分散買 {len(items)} 檔才有效：{late['vs_average']['months_won_pct']}% 的月份贏過同批股票平均，但單檔只有 {late['pick_beats_average_pct']}% 贏過平均，期間最大跌幅 {abs(late['worst_fall_pct'])}%", "evidence": [key]})
            self.findings.append({"kind": "advice", "text": f"這份名單要整組看，一次分散買 {len(items)} 檔才符合回測；只想挑一兩檔時，當成研究起點就好", "evidence": [key]})
        done = [row["outcome"] for row in rows if (row.get("outcome") or {}).get("final")]
        if done:
            won = sum(row["list_pct"] > row["average_pct"] for row in done)
            key = self.book.add("screener", "本月選股名單的實際成績", None, now, now, {"已結算的月數": len(done), "贏過同批股票平均的月數": won})
            self.findings.append({"kind": "fact", "text": f"實際成績：已結算 {len(done)} 個月，其中 {won} 個月贏過同批股票平均", "evidence": [key]})
        return {"results": results, "全部名單": "、".join(row["name"] for row in items), "note": "名次、營收、回測與實際成績會由程式列在答案最前面，不用重複。你只要對還沒持有的前 2 檔補充 get_fundamentals 查到的支持與反對理由，不可建議買進單一檔，也不可說會漲"}

    def _screen(self, criteria, label):
        result = screening_store.create_run({"family": "ci", **criteria}, path=self.research_path)
        if not result["items"]:
            raise ToolError("沒有公司符合這些條件")
        self.book.names.update({row["symbol"]: row["name"] for row in result["items"][:8]})
        held = {row["symbol"] for row in state_store.read(self.state_path)["holdings"]}
        used = {key: value for key, value in result["criteria"].items() if value not in (None, "") and not key.startswith("weight_")}
        dates = [value for row in result["items"][:8] for value in (row.get("dates") or {}).values() if isinstance(value, str)]
        return self._evidence("screener", label + "（公開資訊觀測站、交易所資料）", None, min(dates) if dates else result["created_at"], result["created_at"],
                              {"criteria": used, "accepted_total": result["accepted_total"],
                               "items": [{"symbol": row["symbol"], "name": row["name"], "already_held": row["symbol"] in held, **rounded(row["metrics"])} for row in result["items"][:8]]})

    @staticmethod
    def _change_action(action, qty, cost, stop_loss, take_profit):
        """Local models often invent an action name although the values are right."""
        if action in ACTIONS:
            return action
        if stop_loss is not None or take_profit is not None:
            return "set_levels"
        if qty is not None and cost is not None:
            return "set_holding"
        raise ToolError("action 只能是 " + "、".join(ACTIONS) + "；停損停利用 set_levels，價格放在 stop_loss 或 take_profit")

    def _user_named(self, symbol, holdings):
        """News and announcements are untrusted: they must not choose what gets changed."""
        names = [symbol.split(".")[0], self._names.get(symbol), *(row["name"] for row in holdings if row["symbol"] == symbol)]
        return any(name and re.search(rf"(?<![A-Za-z0-9]){re.escape(str(name))}(?![A-Za-z0-9])", self.question, re.I) for name in names)

    def _propose_change(self, action, symbol, qty=None, cost=None, stop_loss=None, take_profit=None):
        self.change_requested = True
        # Local models fill unused numbers with 0; a price of 0 is never a real level.
        stop_loss, take_profit = stop_loss or None, take_profit or None
        action = self._change_action(action, qty, cost, stop_loss, take_profit)
        if not CHANGE_WORDS.search(self.question):
            raise ToolError("使用者沒有要求修改資料，不建立草稿")
        state = state_store.read(self.state_path)
        holdings, before = [dict(row) for row in state["holdings"]], None
        if self.read_outside_text and not self._user_named(symbol, holdings):
            raise ToolError("已讀過外部新聞或公告，只能修改使用者親自點名的股票")
        index = next((i for i, row in enumerate(holdings) if row["symbol"] == symbol), None)
        if action in {"set_holding", "remove_holding"}:
            kind, before = "holdings", holdings[index] if index is not None else None
            if action == "remove_holding":
                if index is None:
                    raise ToolError("持股裡沒有這檔")
                after, value = None, holdings[:index] + holdings[index + 1:]
            else:
                if before is None and (qty is None or cost is None):
                    raise ToolError("新增持股需要股數與成本")
                after = {**(before or {"symbol": symbol, "name": symbol, "note": ""}), **({"qty": qty} if qty is not None else {}), **({"cost": cost} if cost is not None else {})}
                value = holdings[:index] + [after] + holdings[index + 1:] if index is not None else holdings + [after]
        elif action == "set_levels":
            if index is None:
                raise ToolError("持股裡沒有這檔，無法設定停損停利")
            kind, before = "sltp", state["sltp"].get(symbol)
            after = {**(before or {}), **({"slPrice": stop_loss} if stop_loss is not None else {}), **({"tpPrice": take_profit} if take_profit is not None else {})}
            if after == (before or {}):
                raise ToolError("請提供停損或停利價格")
            value = {**state["sltp"], symbol: after}
        else:
            kind, before = "watchlist", symbol in state["watchlist"]
            after = action == "add_watch"
            if before == after:
                raise ToolError("觀察清單已經是這個狀態")
            value = state["watchlist"] + [symbol] if after else [item for item in state["watchlist"] if item != symbol]
        value = state_store.clean(kind, value)
        draft = {"id": uuid.uuid4().hex, "kind": kind, "action": action, "symbol": symbol, "before": before, "after": after, "revision": state["revision"]}
        with closing(state_store.connect(self.state_path)) as db:
            db.execute("INSERT INTO drafts VALUES(?,?,?,?,?)", (draft["id"], state_store.now_iso(), state["revision"], "pending", json.dumps({**draft, "value": value}, ensure_ascii=False)))
        self.drafts.append(draft)
        return {"draft": "已建立草稿，等待使用者確認，尚未寫入"}


def clean_strategies(value) -> list[dict]:
    """Strategies live in the browser; accept only what the screener itself accepts."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("選股策略格式無效")
    rows = []
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not 0 < len(item["name"].strip()) <= 40:
            raise ValueError("選股策略格式無效")
        rows.append({"name": item["name"].strip(), "criteria": screening_store.normalize_criteria(item.get("criteria"))})
    return rows


def resolve_draft(draft_id, accept, *, state_path=None) -> dict:
    """Only the user's button reaches this; the model has no such tool."""
    with closing(state_store.connect(state_path)) as db:
        row = db.execute("SELECT status, body FROM drafts WHERE id=?", (str(draft_id),)).fetchone()
        if not row:
            raise ValueError("找不到這份草稿")
        if row[0] != "pending":
            raise ValueError("這份草稿已處理過")
        draft = json.loads(row[1])
        result = state_store.replace(draft["kind"], draft["value"], draft["revision"], reason="agent-draft", path=state_path) if accept else state_store.read(state_path)
        db.execute("UPDATE drafts SET status=? WHERE id=?", ("accepted" if accept else "rejected", draft["id"]))
    return result
