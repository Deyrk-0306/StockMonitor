import io
import json
import os
import tempfile
import unittest
import urllib.request
from datetime import date, datetime, timedelta, timezone

from unittest import mock

from scripts import state_store
from scripts.agent import llm, patrol, prices, runner
from scripts.agent.evidence import EvidenceBook, gate
from scripts.agent.tools import SPECS, Toolbox, ToolError, clean_strategies, resolve_draft, technicals

NOW = datetime(2026, 12, 24, 10, tzinfo=timezone.utc)


def yahoo(closes, symbol="2330.TW"):
    stamps = [int((NOW - timedelta(days=len(closes) - 1 - i)).timestamp()) for i in range(len(closes))]
    return {"chart": {"result": [{"meta": {"symbol": symbol, "currency": "TWD", "exchangeTimezoneName": "Asia/Taipei"}, "timestamp": stamps,
                                   "indicators": {"quote": [{key: list(closes) for key in ("open", "high", "low", "close", "volume")}]}}], "error": None}}


def fail(*_):
    raise OSError("offline")


def call(name, **arguments):
    return {"role": "assistant", "tool_calls": [{"function": {"name": name, "arguments": arguments}}]}


def final(*claims):
    return {"role": "assistant", "content": json.dumps({"claims": [{"kind": k, "text": t, "evidence": e} for k, t, e in claims]}, ensure_ascii=False)}


class Script:
    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def __call__(self, model, messages, **options):
        self.seen.append((json.dumps(messages, ensure_ascii=False), options))
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.dir.name, "state.sqlite3")
        self.research = os.path.join(self.dir.name, "research.sqlite3")
        state_store.import_browser({"holdings": [{"symbol": "2330.TW", "name": "台積電", "qty": 10, "cost": 1000}], "sltp": {"2330.TW": {"slPrice": 900}}, "watchlist": []}, self.state)

    def tearDown(self):
        self.dir.cleanup()

    def ask(self, chat, question="台積電怎麼看", fetch=lambda url: yahoo([1000.0, 1100.0]), **options):
        book = EvidenceBook(date(2026, 12, 25))
        box = Toolbox(book, question, fetch, fail, state_path=self.state, research_path=self.research, data_dir=self.dir.name)
        return runner.run(question, box, book, chat=chat, **options)

    def test_multi_step_answer_only_contains_sourced_claims(self):
        steps = []
        chat = Script(call("get_price", symbol="2330.tw"), call("get_portfolio"), {"role": "assistant", "content": "結論"},
                      final(("fact", "收盤 1,100 元，上漲 10%", ["E1"]), ("advice", "目標價 9,999 元", ["E1"])),
                      final(("fact", "收盤 1,100 元，上漲 10%", ["E1"]), ("advice", "可先核對財報再決定", ["E1"])))
        result = self.ask(chat, on_step=steps.append)
        self.assertEqual([s["tool"] for s in steps], ["get_price", "get_portfolio"])
        self.assertEqual([c["kind"] for c in result["claims"]], ["fact", "advice"])
        self.assertTrue(all(c["evidence"] for c in result["claims"]))
        self.assertIn("單一來源", result["sources"][0]["source"])

    def test_no_evidence_means_no_advice_even_if_model_writes_some(self):
        result = self.ask(Script({"role": "assistant", "content": "買進台積電，目標價 3000"}))
        self.assertEqual((result["claims"], result["sources"]), ([], []))
        self.assertNotIn("3000", json.dumps(result, ensure_ascii=False))

    def test_loop_is_bounded_and_unknown_tools_fail_safely(self):
        chat = Script(call("delete_everything"))
        result = self.ask(chat)
        self.assertEqual(len(chat.seen), runner.MAX_STEPS)
        self.assertEqual(len(result["gaps"]), 1)

    def test_bad_final_json_is_retried_then_withheld(self):
        result = self.ask(Script(call("get_price", symbol="2330.TW"), {"role": "assistant", "content": "ok"}, {"role": "assistant", "content": "not json"}))
        self.assertEqual(result["claims"], [])
        self.assertIn("沒有足夠來源", result["message"])

    def test_change_needs_user_request_and_confirmation(self):
        change = call("propose_change", action="set_levels", symbol="2330.TW", stop_loss=950)
        done = {"role": "assistant", "content": "ok"}
        self.assertEqual(self.ask(Script(change, done), "台積電怎麼看")["drafts"], [])
        draft = self.ask(Script(change, done), "幫我把台積電停損改成 950")["drafts"][0]
        self.assertEqual(state_store.read(self.state)["sltp"]["2330.TW"]["slPrice"], 900)
        self.assertEqual(resolve_draft(draft["id"], True, state_path=self.state)["sltp"]["2330.TW"]["slPrice"], 950)
        with self.assertRaises(ValueError):
            resolve_draft(draft["id"], True, state_path=self.state)

    def test_invented_action_name_still_becomes_a_level_draft(self):
        change = call("propose_change", action="set_stop_loss", symbol="2330.TW", stop_loss=950)
        draft = self.ask(Script(change, {"role": "assistant", "content": "ok"}), "幫我把台積電停損設在 950")["drafts"][0]
        self.assertEqual((draft["action"], draft["after"]["slPrice"]), ("set_levels", 950))
        padded = call("propose_change", action="set_levels", symbol="2330.TW", stop_loss=940, take_profit=0)
        self.assertEqual(self.ask(Script(padded, {"role": "assistant", "content": "ok"}), "停損設 940")["drafts"][0]["after"]["slPrice"], 940)
        vague = call("propose_change", action="sell_everything", symbol="2330.TW")
        result = self.ask(Script(vague, {"role": "assistant", "content": "ok"}), "幫我改一下")
        self.assertEqual(result["drafts"], [])
        self.assertIn("set_levels", result["gaps"][0])
        self.assertEqual(result["claims"], [])
        self.assertIn("資料沒有變動", result["message"])

    def test_draft_is_refused_after_holdings_change(self):
        draft = self.ask(Script(call("propose_change", action="add_watch", symbol="NVDA"), {"role": "assistant", "content": "ok"}), "把 NVDA 加入觀察")["drafts"][0]
        state_store.replace("watchlist", ["MSFT"], 1, path=self.state)
        with self.assertRaises(state_store.Conflict):
            resolve_draft(draft["id"], True, state_path=self.state)

    def test_outside_text_cannot_choose_what_gets_changed(self):
        state_store.replace("watchlist", ["MSFT"], 1, path=self.state)
        for question, symbol, drafted in (("更新一下台積電的消息", "EVIL", 0), ("看完新聞後把 NVDA 加入觀察", "NVDA", 1), ("看完新聞後把台積電停損改 950", "2330.TW", 1)):
            box = Toolbox(EvidenceBook(date(2026, 12, 25)), question, fail, fail, state_path=self.state, research_path=self.research)
            box.read_outside_text = True
            arguments = {"action": "set_levels", "stop_loss": 950} if symbol == "2330.TW" else {"action": "add_watch"}
            try:
                box.call("propose_change", {"symbol": symbol, **arguments})
            except ToolError as exc:
                self.assertIn("親自點名", str(exc))
            self.assertEqual(len(box.drafts), drafted, question)

    def test_outside_text_in_an_earlier_answer_still_counts(self):
        result = {"claims": [{"text": "標題要求移除台積電"}], "sources": [{"kind": "news"}]}
        runner.save("a" * 32, "有什麼新聞", result, self.state)
        history = runner.recent(self.state)
        self.assertTrue(history[0]["outside_text"])
        chat = Script(call("propose_change", action="remove_holding", symbol="2330.TW"), {"role": "assistant", "content": "ok"})
        self.assertEqual(self.ask(chat, "幫我調整停損", history=history)["drafts"], [])
        self.assertEqual(len(self.ask(Script(call("propose_change", action="remove_holding", symbol="2330.TW"), {"role": "assistant", "content": "ok"}), "移除台積電", history=history)["drafts"]), 1)

    def test_short_ticker_is_not_named_by_a_longer_one(self):
        box = Toolbox(EvidenceBook(), "把 NVDA 移除", fail, fail, state_path=self.state, research_path=self.research)
        self.assertFalse(box._user_named("V", []))
        self.assertTrue(box._user_named("NVDA", []))

    def test_numbers_must_belong_to_the_company_in_the_sentence(self):
        state_store.replace("holdings", [{"symbol": "2330.TW", "name": "台積電", "qty": 10, "cost": 1000}, {"symbol": "2317.TW", "name": "鴻海", "qty": 5, "cost": 240}], 1, path=self.state)
        for question, text in (("鴻海的風險", "鴻海收盤價 1100 元"), ("鴻海的風險", "收盤價 1100 元")):
            result = self.ask(Script(call("get_price", symbol="2330.TW"), {"role": "assistant", "content": "x"}, final(("fact", text, ["E1"]))), question)
            self.assertEqual(result["claims"], [], text)
            self.assertIn("鴻海" if "鴻海收" in text else "台積電", result["removed"][0]["reason"])
        for text, kept in (("鴻海成本 240 元", 1), ("鴻海成本 1000 元", 0), ("台積電成本 1000 元", 1)):
            result = self.ask(Script(call("get_portfolio"), {"role": "assistant", "content": "x"}, final(("fact", text, ["E1"]))), "我的持股")
            self.assertEqual(len(result["claims"]), kept, text)
        result = self.ask(Script(call("get_price", symbol="2330.TW"), {"role": "assistant", "content": "x"}, final(("fact", "台積電收盤價 1100 元", ["E1"]))), "跟鴻海同業比較")
        self.assertEqual(len(result["claims"]), 1)
        self.assertTrue(result["sources"][0]["source"].startswith("台積電 · "))

    def test_gate_blocks_reworded_and_eventful_claims(self):
        book = EvidenceBook(date(2026, 12, 25))
        book.add("price", "x", None, "2026-12-24", None, {"price": 900, "change_pct": 20.0})
        book.add("news", "x", None, "2026-12-24", None, {"title": "法人目標價上看兩千元，公司宣布擴產"})
        check = lambda text, source: len(gate({"claims": [{"kind": "fact", "text": text, "evidence": [source]}]}, book)["claims"])
        for text in ("目標價上看兩千元，建議加碼", "目標價 TWD1500", "EPS60 元", "會再漲 9 點", "還會漲 8 個百分點", "公司今天宣布被收購", "建議全部賣出", "可能上漲三成", "上漲百分之五", "已實現獲利 20%", "股價 900 元，低於市場平均", "高於同業水準"):
            self.assertEqual(check(text, "E1"), 0, text)
        for text, source in (("股價 900 元，上漲兩成", "E1"), ("股價九百元", "E1"), ("MA20 之上，有 3 個觀察點", "E1"), ("三大法人與營收成長值得留意", "E1"), ("標題提到目標價 2000 元與擴產", "E2")):
            self.assertEqual(check(text, source), 1, text)

    def test_saved_strategy_runs_exactly_as_the_user_set_it(self):
        saved = clean_strategies([{"name": "存股", "criteria": {"max_pe": 15, "min_yield": 4}}, {"name": "成長", "criteria": {"min_yoy": 20}}])
        rows = [{"symbol": "2330.TW", "name": "台積電", "metrics": {"pe": 12.0}, "dates": {"valuation": "2026-12-24"}}, {"symbol": "9999.TW", "name": "測試甲", "metrics": {"pe": 9.5}, "dates": {}}]
        runs = []

        def screen(criteria, path=None):
            runs.append(criteria)
            return {"items": rows, "criteria": criteria, "accepted_total": 2, "created_at": "2026-12-24"}
        box = lambda strategies: Toolbox(EvidenceBook(date(2026, 12, 25)), "用我的策略找股票", fail, fail, state_path=self.state, research_path=self.research, strategies=strategies)
        with mock.patch("scripts.screening_store.create_run", screen):
            tools = box(saved)
            data = tools.call("run_strategy", {"name": "存股", "max_pe": 99})["data"]
            self.assertEqual((runs[0]["max_pe"], runs[0]["min_yield"], runs[0]["min_yoy"]), (15.0, 4.0, None))
            self.assertEqual([row["already_held"] for row in data["items"]], [True, False])
            check = lambda text: len(gate({"claims": [{"kind": "fact", "text": text, "evidence": ["E1"]}]}, tools.book)["claims"])
            self.assertEqual((check("測試甲本益比 9.5 倍"), check("測試甲本益比 12 倍")), (1, 0))
            for strategies, name, message in (((), "", "還沒有儲存"), (saved, "", "存股、成長"), (saved, "不存在", "存股、成長")):
                with self.assertRaisesRegex(ToolError, message):
                    box(strategies).call("run_strategy", {"name": name})
            box(saved[:1]).call("run_strategy", {})
        self.assertEqual(len(runs), 2)

    def test_losses_and_single_day_flows_are_not_dressed_up(self):
        book = EvidenceBook(date(2026, 12, 25))
        book.add("portfolio", "x", None, "2026-12-24", None, {"pnl_pct": -28.57})
        book.add("institutional", "x", None, "2026-12-24", None, {"三大法人當日合計買賣超": 900})
        book.add("institutional", "x", None, "2026-12-24", None, {"近期紀錄": "最近 4 份資料連續賣超"})
        check = lambda text, source: len(gate({"claims": [{"kind": "fact", "text": text, "evidence": [source]}]}, book)["claims"])
        for text, source, kept in (("未實現損益高達 28.57%", "E1", 0), ("獲利 28.57%", "E1", 0), ("未實現虧損 28.57%", "E1", 1), ("未實現損益 -28.57%", "E1", 1),
                                   ("三大法人持續買超", "E2", 0), ("三大法人當日買超 900 張", "E2", 1), ("法人連續賣超", "E3", 1)):
            self.assertEqual(check(text, source), kept, text)

    def test_dates_and_field_names_are_not_evidence(self):
        book = EvidenceBook(date(2026, 12, 25))
        book.add("price", "x", None, "2026-12-24", None, {"price": 900.0, "note": "2026-11-18 公布", "vs_ma50_pct": 3.0})
        check = lambda text: len(gate({"claims": [{"kind": "fact", "text": text, "evidence": ["E1"]}]}, book)["claims"])
        self.assertEqual([check(t) for t in ("上漲 24%", "本益比 18 倍", "2026-12-24 收盤 900 元", "2026 年 12 月收盤 900 元", "vs_ma50_pct 為 3%")], [0, 0, 1, 1, 0])

    def test_old_data_is_not_called_today(self):
        book = EvidenceBook(date(2026, 12, 25))
        for as_of in ("2026-10-22", "2026-12-24"):
            book.add("institutional", "x", None, as_of, None, {"買賣超": -2})
        check = lambda text, eid: len(gate({"claims": [{"kind": "fact", "text": text, "evidence": [eid]}]}, book)["claims"])
        self.assertEqual([check("今日買賣超為 -2 張", "E1"), check("2026-10-22 買賣超為 -2 張", "E1"), check("今日買賣超為 -2 張", "E2")], [0, 1, 1])
        signal = lambda text, eid, kind="advice": len(gate({"claims": [{"kind": kind, "text": text, "evidence": [eid]}]}, book)["claims"])
        self.assertEqual([signal("需留意三大法人拋售訊號", "E1"), signal("10 月 22 日三大法人賣超", "E1"), signal("需留意三大法人拋售訊號", "E2"), signal("三大法人賣超", "E1", "fact"), signal("法人賣超持續", "E2")], [0, 1, 1, 1, 0])

    def test_stock_finding_rules_only_join_matching_questions(self):
        find = runner.FIND_STOCKS.search
        self.assertTrue(all(find(q) for q in ("用葛蘭碧法則去找三個有可能的股票", "推薦我一檔新股票", "幫我找本益比低於 15 的公司", "照我的策略選")))
        self.assertFalse(any(find(q) for q in ("台積電現在多少錢？", "我的持股最大的風險是什麼？", "鴻海和聯發科的本益比各是多少？")))

    def test_strategies_from_the_page_are_validated(self):
        self.assertEqual(clean_strategies(None), [])
        for bad in ("x", [{}], [{"name": "a", "criteria": {"sql": 1}}], [{"name": "a", "criteria": {"max_pe": -1}}], [{"name": "a" * 41, "criteria": {}}], [{"name": "a", "criteria": {}}] * 21):
            with self.assertRaises(ValueError):
                clean_strategies(bad)

    def test_average_period_is_a_name_not_a_figure(self):
        book = EvidenceBook(date(2026, 12, 25))
        book.add("technical", "x", None, "2026-12-24", None, {"ma50": 1050.0, "vs_ma50_pct": -8.0})
        check = lambda text: len(gate({"claims": [{"kind": "fact", "text": text, "evidence": ["E1"]}]}, book)["claims"])
        self.assertEqual([check(t) for t in ("低於 50 日均線 8%", "低於 200 日均線 8%", "50 日內漲到 1300 元", "股價 50 元")], [1, 0, 0, 0])

    def test_holdings_never_reach_a_cloud_model_or_proxy(self):
        listed = {"models": [{"name": "local:1", "capabilities": ["tools"]}, {"name": "big:cloud", "capabilities": ["tools"]},
                             {"name": "alias:1", "capabilities": ["tools"], "remote_host": "https://ollama.com"}]}
        sent = []

        def opened(request, timeout=None):
            sent.append(request if isinstance(request, str) else request.full_url)
            return io.BytesIO(json.dumps(listed).encode())
        with mock.patch.object(llm._OPENER, "open", opened):
            self.assertEqual(llm.models(), ["local:1"])
            for name in ("big:cloud", "alias:1"):
                with self.assertRaises(llm.ModelError):
                    llm.chat(name, [{"role": "user", "content": "PRIVATE"}])
        self.assertFalse([url for url in sent if url.endswith("/api/chat")])
        listed["models"] = listed["models"][1:]
        with mock.patch.object(llm._OPENER, "open", opened), self.assertRaises(llm.ModelError):
            llm.chat("alias:1", [])
        self.assertFalse([url for url in sent if url.endswith("/api/chat")])
        with mock.patch.dict(os.environ, {"http_proxy": "http://proxy.example:8080"}):
            self.assertFalse([h for h in llm._OPENER.handlers if isinstance(h, urllib.request.ProxyHandler) and h.proxies])

    def test_no_tool_can_write_or_trade(self):
        names = {spec["function"]["name"] for spec in SPECS}
        self.assertFalse(names & {"save", "write", "order", "buy", "sell", "confirm_change"})

    def test_offline_source_is_reported_as_gap(self):
        result = self.ask(Script(call("get_price", symbol="2330.TW"), {"role": "assistant", "content": "x"}), fetch=fail)
        self.assertIn("查不到價格", result["gaps"][0])

    def test_bare_taiwan_code_is_guided(self):
        with self.assertRaisesRegex(ToolError, ".TW"):
            Toolbox(EvidenceBook(), "", fail, fail, state_path=self.state, research_path=self.research).call("get_price", {"symbol": "2330"})

    def test_technicals(self):
        result = technicals([{"close": float(100 + i)} for i in range(60)])
        self.assertEqual((result["close"], result["ma20"], result["rsi14"]), (159.0, 149.5, 100.0))
        with self.assertRaises(ToolError):
            technicals([{"close": 1.0}] * 5)


class PriceTests(unittest.TestCase):
    def test_compare_statuses(self):
        rows = [{"date": "2026-12-23", "close": 100.0}, {"date": "2026-12-24", "close": 101.004}]
        self.assertEqual(prices.compare(rows, [{"date": "2026-12-24", "close": "101.00"}])["status"], "match")
        self.assertEqual(prices.compare(rows, [{"date": "2026-12-24", "close": "102.00"}])["status"], "mismatch")
        self.assertEqual(prices.compare(rows, [{"date": "2026-12-23", "close": "100.00"}])["checked_date"], "2026-12-23")
        self.assertEqual(prices.compare(rows, [])["status"], "single")
        self.assertEqual(prices.compare([], [])["status"], "unavailable")


class PatrolTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "state.sqlite3")
        state_store.import_browser({"holdings": [{"symbol": s, "name": s, "qty": 1, "cost": 1} for s in ("A", "B", "C")],
                                    "sltp": {"A": {"slPrice": 100}, "B": {"tpPrice": 50}}}, self.path)

    def tearDown(self):
        self.dir.cleanup()

    def price(self, symbol):
        base = {"status": "single", "label": "單一來源", "url": "https://x", "as_of": "2026-12-24"}
        return {"A": {**base, "price": 100, "change_pct": -6}, "B": {**base, "price": 49, "change_pct": 1}, "C": {"price": None, "label": "查不到價格"}}[symbol]

    def test_alerts_have_sources_and_missing_price_is_not_safe(self):
        result = patrol.run(self.price, lambda s: {"B": [{"title": "重大訊息", "source": {"name": "MOPS"}}]}, now=NOW, path=self.path)
        self.assertEqual([a["type"] for a in result["alerts"]], ["stop_loss", "move", "announcement"])
        self.assertTrue(all(a["source"] for a in result["alerts"]))
        self.assertEqual((result["checked"], result["missing"][0]["symbol"]), (2, "C"))

    def test_new_holdings_are_checked_again_the_same_day(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "s.sqlite3")
            state_store.import_browser({"holdings": [{"symbol": "2330.TW", "name": "台積電", "qty": 1, "cost": 1}], "sltp": {"2330.TW": {"slPrice": 5}}}, path)
            price = lambda symbol: {"price": 10.0, "label": "x", "status": "single", "url": None, "as_of": "2026-12-24", "change_pct": 0}
            run = lambda: patrol.run(price, lambda symbols: {}, now=NOW, path=path)
            run()
            self.assertTrue(run().get("reused"))
            saved = state_store.replace("holdings", [{"symbol": "NVDA", "name": "輝達", "qty": 1, "cost": 1}], 1, path=path)
            self.assertEqual(saved["sltp"], {})
            self.assertFalse(run().get("reused"))
            state_store.replace("holdings", [], saved["revision"], path=path)
            self.assertEqual(run()["status"], "empty")

    def test_runs_once_a_day_unless_forced_and_outage_is_not_saved(self):
        down = lambda s: {"price": None, "label": "查不到價格"}
        patrol.run(down, fail, now=NOW, path=self.path)
        self.assertIsNone(patrol.stored(now=NOW, path=self.path))
        calls = []
        track = lambda s: calls.append(s) or self.price(s)
        patrol.run(track, fail, now=NOW, path=self.path)
        self.assertTrue(patrol.run(track, fail, now=NOW, path=self.path)["reused"])
        self.assertEqual(len(calls), 3)
        patrol.run(track, fail, now=NOW, path=self.path, force=True)
        patrol.run(track, fail, now=NOW + timedelta(days=1), path=self.path)
        self.assertEqual(len(calls), 9)
