import json
import os
import tempfile
import threading
import unittest
from datetime import date

from scripts import state_store
from scripts.agent import advice, llm
from scripts.agent.evidence import EvidenceBook
from scripts.agent.tools import Toolbox, ToolError
from scripts.agent.patrol import today

TODAY = date(2026, 12, 25)
HOLDINGS = [{"symbol": "2330.TW", "name": "台積電", "qty": 60, "cost": 900}, {"symbol": "2317.TW", "name": "鴻海", "qty": 100, "cost": 300},
            {"symbol": "2454.TW", "name": "聯發科", "qty": 100, "cost": 1000}, {"symbol": "1101.TW", "name": "台泥", "qty": 1, "cost": 30}]
PRICES = {"2330.TW": 1100.0, "2317.TW": 200.0, "2454.TW": 1200.0, "1101.TW": 25.0}
TREND = {"2330.TW": (5.0, 20.0), "2317.TW": (-8.0, -12.0), "2454.TW": (3.0, 9.0), "1101.TW": (1.0, 1.0)}


class Fixed(Toolbox):
    old, down, broken = False, (), ()

    def price(self, symbol):
        price = None if symbol in self.down else PRICES.get(symbol)
        return {"symbol": symbol, "status": "single", "label": "單一來源" if price else "查不到價格", "price": price, "change_pct": 1.0, "currency": "TWD", "as_of": "2026-12-24", "check": {}}

    def _get_technicals(self, symbol):
        if symbol in self.broken:
            raise ToolError("日線不足")
        ma50, ma200 = TREND[symbol]
        return self._evidence("technical", "日線", None, "2026-12-24", None, {"symbol": symbol, "close": PRICES[symbol], "ma50": 1050.0, "rsi14": 55.0, "vs_ma50_pct": ma50, "vs_ma200_pct": ma200})

    def _get_fundamentals(self, symbol):
        return self._evidence("valuation", "估值", None, "2026-10-22" if self.old else "2026-12-24", None, {"symbol": symbol, "pe": 13.4})

    def _get_institutional(self, symbol):
        return self._evidence("institutional", "法人", None, "2026-10-22" if self.old else "2026-12-24", None, {"symbol": symbol, "三大法人當日合計買賣超": 500})


def reply(action="考慮減碼", support="鴻海收盤低於 50 日均線 8%", against="鴻海本益比 13.4 倍", invalid="鴻海站回 50 日均線 1,050 元", ids=("E2", "E3", "E2")):
    return {"content": json.dumps({"action": action, "support": [{"text": support, "evidence": [ids[0]]}], "against": [{"text": against, "evidence": [ids[1]]}],
                                   "invalid_if": [{"text": invalid, "evidence": [ids[2]]}]}, ensure_ascii=False)}


class AdviceTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "state.sqlite3")
        self.save(HOLDINGS)
        self.seen, self.options = [], {}

    def tearDown(self):
        self.dir.cleanup()

    def save(self, holdings, sltp=None):
        if os.path.exists(self.path):
            os.remove(self.path)
        state_store.import_browser({"holdings": holdings, "sltp": sltp or {}, "watchlist": []}, self.path)

    def make(self, question, book):
        book.today = TODAY
        box = Fixed(book, question, None, None, state_path=self.path, research_path=os.path.join(self.dir.name, "r.sqlite3"))
        for key, value in self.options.items():
            setattr(box, key, value)
        return box

    def chat(self, *replies):
        queue = list(replies)

        def run(model, messages, **options):
            self.seen.append((messages, options))
            value = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(value, Exception):
                raise value
            return value
        return run

    def build(self, *replies):
        return advice.build(self.make, chat=self.chat(*replies))

    def test_only_flagged_holdings_are_explained_with_sources(self):
        before = state_store.read(self.path)
        result = self.build(reply())
        self.assertEqual([item["name"] for item in result["items"]], ["聯發科", "鴻海"])  # 58% weight, then below MA200
        item = result["items"][1]
        self.assertEqual(item["action"], "考慮減碼")
        shown = {source["id"] for source in item["sources"]}
        for row in item["signals"] + item["support"] + item["against"] + item["invalid_if"]:
            self.assertTrue(row["evidence"] and set(row["evidence"]) <= shown)
        self.assertEqual((result["small"], result["reviewed"], result["thin"]), (["台泥"], 3, []))
        self.assertEqual(state_store.read(self.path), before)

    def test_model_never_sees_another_company_or_the_position_size(self):
        self.build(reply())
        prompt = json.dumps([messages for messages, _ in self.seen if "鴻海" in messages[0]["content"]], ensure_ascii=False)
        self.assertNotIn("台積電", prompt)
        self.assertNotRegex(prompt, r'\bqty\b|\bcost\b|value_twd')

    def test_sentences_that_fail_the_gate_are_corrected_once_or_withheld(self):
        self.save(HOLDINGS[1:2] + HOLDINGS[:1])
        bad = {"invented": reply(support="鴻海目標價 260 元"), "wrong side": reply(support="鴻海收盤高於 50 日均線"), "no source": reply(ids=("E9", "E3", "E2")),
               "promise": reply(support="鴻海保證獲利"), "other company": reply(support="台積電本益比 13.4 倍", ids=("E3", "E3", "E2")),
               "bad action": reply(action="考慮加碼"), "not json": {"content": "x"}}
        for name, answer in bad.items():
            item = next(i for i in self.build(answer)["items"] if i["name"] == "鴻海")
            self.assertIsNone(item["action"], name)
            self.assertEqual(item["support"] + item["against"] + item["invalid_if"], [], name)
            self.assertIn("沒有通過", item["reason"])
        self.save(HOLDINGS[1:2])
        self.assertEqual(self.build(bad["invented"], reply())["items"][0]["action"], "考慮減碼")

    def test_old_or_missing_data_gives_no_advice_and_no_all_clear(self):
        self.options = {"old": True}
        result = self.build(reply())
        self.assertEqual(self.seen, [])
        self.assertTrue(all(item["action"] is None and "財報" in item["reason"] for item in result["items"]))
        self.assertEqual(result["thin"][0]["name"], "台積電")
        self.options = {"down": ("2317.TW",), "broken": ("2330.TW",)}
        result = self.build(reply())
        self.assertEqual((result["missing"][0]["name"], result["thin"][0]["reason"]), ("鴻海", "沒有可用的近期日線"))

    def test_rules_limit_the_actions(self):
        kinds = lambda *pairs: [{"type": kind, "tone": tone} for kind, tone in pairs]
        self.assertEqual(advice.allowed("2330.TW", 10, kinds(("stop", "risk"))), ["留意", "考慮減碼"])
        self.assertEqual(advice.allowed("2330.TW", 10, kinds(("strong", "good"))), ["續抱", "留意", "考慮加碼"])
        self.assertEqual(advice.allowed("2330.TW", 25, kinds(("strong", "good"))), ["續抱", "留意"])
        self.assertNotIn("考慮加碼", advice.allowed("2330.TW", 10, kinds(("strong", "good"), ("heavy", "risk"))))

    def test_stop_and_near_stop_use_the_users_own_levels(self):
        for stop, kind in ((200, "stop"), (195, "near_stop"), (180, None)):
            self.save(HOLDINGS, {"2317.TW": {"slPrice": stop}})
            types = [s["type"] for i in self.build(reply())["items"] if i["name"] == "鴻海" for s in i["signals"]]
            self.assertEqual(types[0] if kind else {"stop", "near_stop"} & set(types), kind or set())

    def test_condition_may_name_the_other_side_of_the_average(self):
        trend = {"vs_ma50_pct": -8.0, "vs_ma200_pct": 3.0}
        self.assertTrue(advice._wrong_side("收盤站上 50 日均線", trend))
        for text in ("收盤低於 50 日均線，但高於 200 日均線", "50 日均線高於收盤價", "收盤在 20 日均線之上"):
            self.assertFalse(advice._wrong_side(text, trend), text)

    def daily(self, runner, chat, **options):
        first = runner.start(self.make, path=self.path, chat=chat, **options)
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and thread.daemon:
                thread.join(20)
        return first, runner.read(path=self.path)

    def test_runs_once_a_day_and_again_when_holdings_change(self):
        runner = advice.Daily()
        first, done = self.daily(runner, self.chat(reply()))
        self.assertEqual((first["status"], done["status"], done["day"]), ("running", "done", today()))
        self.assertNotIn("scope", done)
        calls = len(self.seen)
        self.assertEqual(advice.Daily().start(self.make, path=self.path, chat=self.chat(reply()))["status"], "done")
        self.assertEqual(len(self.seen), calls)
        self.daily(runner, self.chat(reply()), force=True)
        self.assertGreater(len(self.seen), calls)
        state_store.replace("holdings", HOLDINGS[1:2], 1, path=self.path)
        self.assertEqual(runner.read(path=self.path)["status"], "none")
        state_store.replace("holdings", [], 2, path=self.path)
        self.assertEqual((runner.read(path=self.path), runner.start(self.make, path=self.path)), ({"status": "empty"}, {"status": "empty"}))

    def test_holdings_changed_midway_are_analysed_again(self):
        changed = []

        def chat(model, messages, **_):
            if not changed:
                changed.append(state_store.replace("holdings", HOLDINGS[1:2], 1, path=self.path))
            return reply()
        _, done = self.daily(advice.Daily(), chat)
        self.assertEqual(([i["name"] for i in done["items"]], done["total"]), (["鴻海"], 1))

    def test_model_outage_keeps_the_rule_alerts_and_does_not_use_up_the_day(self):
        runner = advice.Daily()
        _, done = self.daily(runner, self.chat(llm.ModelError("連不到本機 AI")))
        self.assertEqual({i["reason"] for i in done["items"]}, {"連不到本機 AI"})
        self.assertEqual(len(self.seen), 1)
        self.assertTrue(done["items"][0]["signals"])
        self.assertIsNone(runner.stored(advice.scope_of(state_store.read(self.path)), path=self.path))
        again = self.daily(runner, self.chat(reply()))[1]
        self.assertEqual(next(i for i in again["items"] if i["name"] == "鴻海")["action"], "考慮減碼")

    def test_user_question_goes_first(self):
        busy, slept = [True, True, False], []
        advice.wait_for(lambda: busy.pop(0), sleep=slept.append)()
        self.assertEqual(slept, [1, 1])


if __name__ == "__main__":
    unittest.main()
