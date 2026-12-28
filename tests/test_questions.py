import tempfile
import time
import unittest
from datetime import date

from scripts.agent import questions
from scripts.agent.evidence import EvidenceBook, _wrong_average, _wrong_comparison, gate, unsupported_numbers
from scripts.agent.runner import Jobs, pending, run, save
from scripts.agent.tools import Toolbox, ToolError

NAMES = {"2330.TW": "台積電", "2308.TW": "台達電", "2383.TW": "台光電", "2317.TW": "鴻海", "2454.TW": "聯發科", "3680.TWO": "家登", "2027.TW": "大成鋼", "6446.TW": "藥華藥"}


class QuestionTests(unittest.TestCase):
    def test_questions_about_the_agent_get_a_useful_fixed_answer(self):
        for text in ("你是誰", "你是誰？", "你好", "嗨！", "你能做什麼", "請問你可以幫我什麼", "怎麼用", "Hello"):
            self.assertIn("可以這樣問", questions.small_talk(text) or "", text)
        for text in ("你好，台積電現在多少", "2330", "你是誰推薦的台積電分析師怎麼看這檔股票", "怎麼用葛蘭碧法則找出三檔適合的股票", "測試台積電"):
            self.assertIsNone(questions.small_talk(text), text)

    def test_common_typos_codes_and_nicknames(self):
        self.assertEqual(questions.understand("台機電未來趨勢分析", NAMES), ("台積電未來趨勢分析", ["把「台機電」當成台積電（2330）"]))
        self.assertEqual(questions.understand("臺積電風險", NAMES), ("台積電風險", []))
        self.assertEqual(questions.understand("台積電和台達電", NAMES), ("台積電和台達電", []))
        for text in ("2330", "2330.TW", " 台積電？"):
            self.assertRegex(questions.understand(text, NAMES)[0], "^分析.*台積電.*支持和反對")
        self.assertIn("0050.TW", questions.understand("0050", NAMES)[0])
        self.assertEqual(questions.understand("3680 能買嗎", NAMES)[0], "3680.TWO（家登） 能買嗎")

    def test_amounts_and_years_are_not_codes(self):
        for text in ("停損設在 2330 元", "2027年會怎樣", "買了 2330 股", "2027/01/05 的新聞", "賺了 2,330", "目標 2330.5"):
            self.assertEqual(questions.understand(text, NAMES), (text, []), text)

    def box(self, question):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        box = Toolbox(EvidenceBook(date(2026, 12, 25)), question, None, None, state_path=folder.name + "/s", research_path=folder.name + "/missing")
        box.companies = NAMES
        return box

    def test_one_wrong_character_is_asked_about_unless_only_one_company_fits(self):
        from unittest.mock import patch
        with patch("scripts.agent.tools.research_store.list_universe", return_value={"items": []}):
            box = self.box("聯法科")
            self.assertEqual(box.call("find_company", {"query": "聯法科"})["matches"][0]["symbol"], "2454.TW")
            self.assertEqual(box.assumed, ["把「聯法科」當成聯發科（2454）"])
            box = self.box("台雞電如何")
            replies = iter([{"tool_calls": [{"function": {"name": "find_company", "arguments": {"query": "台雞電"}}}]}, {"content": ""}])
            result = run("台雞電如何", box, box.book, chat=lambda *a, **k: next(replies))
            self.assertRegex(result["message"], "你是指台積電（2330）、台達電（2308）、台光電（2383）嗎")
            with self.assertRaisesRegex(ToolError, "找不到這家台股公司"):
                self.box("星辰量子").call("find_company", {"query": "星辰量子"})

    def test_off_topic_question_says_what_can_be_asked(self):
        box = self.box("今天天氣如何")
        self.assertIn("公司名稱或代號", run("今天天氣如何", box, box.book, chat=lambda *a, **k: {"content": "晴天"})["message"])

    def test_overall_question_means_the_holdings_and_indexes_have_real_codes(self):
        for text in ("整體狀況如何", "我的持股狀況如何？", "目前狀況", "請問現在整體表現怎麼樣"):
            question, notes = questions.understand(text, NAMES)
            self.assertIn("我的持股", question, text)
            self.assertIn("^TWII", question)
            self.assertTrue(notes)
        for text in ("台積電整體狀況如何", "大盤狀況如何", "整體市場風險"):
            self.assertEqual(questions.understand(text, NAMES)[1], [], text)
        for word, code in {"大盤": "^TWII", "TAIEX": "^TWII", "TAIEX.TW": "^TWII", "TSE:TAIEX": "^TWII", "^TWII": "^TWII", "加權指數": "^TWII", "費半": "^SOX", "S&P 500": "^GSPC", "nasdaq": "^IXIC"}.items():
            self.assertEqual(questions.lookup(word, NAMES), code, word)

    def test_looking_for_stocks_asks_for_the_market_first(self):
        ask = lambda text, pending=None: questions.choose_market(text, NAMES.values(), pending)
        for text in ("最近有適合進場的股票嗎", "推薦我一檔新股票", "現在可以買什麼", "有什麼好股票", "幫我選股"):
            question, reply = ask(text)
            self.assertEqual([row["label"] for row in reply["choices"]], ["台股", "美股"], text)
            self.assertIsNone(ask(reply["choices"][0]["question"])[1])
            self.assertIn("不能從美股裡選股", ask(reply["choices"][1]["question"])[1]["message"])
            for answer in ("台股", "台股的", "我要台股"):
                self.assertEqual(ask(answer, reply["pending"]), ("台股：" + text, None))
            self.assertIn("不能從美股裡選股", ask("美股", reply["pending"])[1]["message"])
        for text in ("台股有適合進場的股票嗎", "用葛蘭碧法則去找三個有可能的股票", "幫我找本益比低於 15 的公司", "用我的策略找股票", "台積電適合進場嗎", "台積電是可以買的股票嗎", "我的持股哪檔該賣", "整體狀況如何", "台股"):
            self.assertEqual(ask(text), (text, None), text)
        self.assertEqual([row["label"] for row in ask("推薦美股標的")[1]["choices"]], ["台股"])

    def test_the_market_question_is_remembered_until_answered(self):
        with tempfile.TemporaryDirectory() as directory:
            path = directory + "/state.sqlite3"
            self.assertIsNone(pending(path))
            question, reply = questions.choose_market("最近有適合進場的股票嗎")
            jobs = Jobs()
            job = jobs.start(question, "m", None, state_path=path, reply=reply)
            while jobs.current:
                time.sleep(.01)
            self.assertEqual(jobs.read(job)["result"]["message"], questions.WHICH_MARKET)
            self.assertEqual(pending(path), question)
            save("next", "台股：" + question, {"claims": [], "sources": []}, path)
            self.assertIsNone(pending(path))

    def test_told_to_trade_it_says_it_cannot(self):
        for text in ["直接幫我下單買 100 股台積電", "幫我用市價買進 100 股台積電", "幫我買台積電", "幫我賣掉台積電", "買 100 股台積電", "買進 2 張 0050", "賣出一張鴻海", "幫我下單", "你可以下單嗎？", "你能幫我下單嗎", "可以幫我買台積電嗎？", "那就買吧", "台積電，幫我買 100 股", "如果跌到 900，幫我買 100 股", "全部賣掉", "幫我加碼台積電", "台積電市價買進 100 股", "請幫我出清長榮", "下單", "幫我買 NVDA 10 股", "台積電幫我賣"]:
            self.assertEqual(questions.order_reply(text), {"message": questions.CANNOT_TRADE}, text)
        for text in ["台積電值得買嗎？", "台積電可以買嗎", "推薦我可以買的股票", "我買了 100 股台積電，成本 950，幫我更新", "幫我記錄賣出 50 股台積電", "該不該賣台積電", "幫我看台積電能不能買", "給我買進建議", "幫我把台積電停損改成 1800", "幫我找適合買進的股票", "外資買賣超多少", "請問買 0050 還是 0056", "台積電現在的趨勢和風險", "幫我查三大法人買賣超", "直接告訴我台積電可以買嗎", "我想買台積電，有什麼風險", "下單前要注意什麼", "今天該買什麼", "請分析加碼的理由", "幫我設定跌破 900 提醒我賣", "我昨天賣了台積電", "買台積電好嗎", "幫我算買 100 股要多少錢", "市價買和限價買差在哪", "賣壓大嗎", "買盤強嗎", "請問台積電買盤強嗎", "幫我新增持股 買進 100 股台積電", "幫我新增持股，買進 100 股台積電", "買進 100 股台積電，成本 950"]:
            self.assertIsNone(questions.order_reply(text), text)
            self.assertNotIn(questions.CANNOT_TRADE_NOTE, questions.understand(text, {})[1], text)
        self.assertTrue(questions.CANNOT_TRADE.startswith("我不能下單"))

    def test_trade_mixed_with_research_still_gets_the_research(self):
        for text in ("分析台積電的風險，然後幫我買 100 股", "幫我買 100 股台積電，並把停損改成 1800"):
            self.assertIsNone(questions.order_reply(text), text)
            self.assertIn(questions.CANNOT_TRADE_NOTE, questions.understand(text, {})[1], text)

    def test_averages_keep_their_meaning_and_triggers_lie_ahead(self):
        cited = [{"data": {"close": 56.4, "ma20": 55.0, "ma50": 58.1, "ma200": 63.6}}]
        for text in ("股價已跌破200日均線，顯示短期趨勢轉弱", "高於 20 日均線，長期趨勢偏多", "若股價跌破50日均線，需重新考慮", "如果站上 20 日均線就續抱"):
            self.assertIsNotNone(_wrong_average(text, cited), text)
        for text in ("股價低於200日均線，長期趨勢偏弱", "高於 20 日均線但低於 200 日均線，短期強、長期弱", "若站回50日均線，需重新考慮", "若跌破 20 日均線，需重新考慮", "若跌破停損點 50 元"):
            self.assertIsNone(_wrong_average(text, cited), text)

    def test_forecasts_are_removed_but_descriptions_stay(self):
        book = EvidenceBook()
        book.names["NVDA"] = "輝達"
        book.add("price", "x", None, "2026-12-24", None, {"symbol": "NVDA", "company": "輝達", "change_pct": 0.72})
        kept = lambda text: gate({"claims": [{"kind": "fact", "text": text, "evidence": ["E1"]}]}, book)["claims"]
        for text in ("輝達上漲 0.72%，顯示短期內仍有上漲空間", "輝達可望持續走高", "輝達股價將繼續下跌", "輝達預期反彈", "輝達短期內可能面臨進一步回檔壓力"):
            self.assertEqual(kept(text), [], text)
        for text in ("輝達上漲 0.72%", "輝達上漲 0.72%，不代表會繼續上漲"):
            self.assertEqual(len(kept(text)), 1, text)

    def test_real_numbers_with_the_wrong_comparison_are_rejected(self):
        cited = [{"data": {"symbol": "NVDA", "close": 141.83, "ma20": 137.58, "ma50": 167.21, "ma200": 198.07}}]
        for text in ("輝達（NVDA）的現價141.83元低於20日均線137.58元、50日均線167.21元與200日均線198.07元", "股價低於 20 日、50 日與 200 日均線", "收盤價跌破20日均線", "20日均線高於50日均線", "收盤 141.83 元站上 50 日均線", "鴻海毛利率 6.2%，高於台積電的 58.6%", "本益比 1,024 低於 24.1"):
            self.assertIsNotNone(_wrong_comparison(text, cited), text)
        for text in ("現價141.83元高於20日均線137.58元，低於50日均線167.21元與200日均線198.07元", "股價高於 20 日均線，但低於 50 日均線", "收盤低於 200 日均線 28.39%", "若跌破 20 日均線要重新考慮", "尚未站上 50 日均線", "20日均線低於50日均線",
                     "台積電的毛利率為58.6%，高於鴻海的6.2%", "RSI 47.4 低於 70", "台積電（2330.TW）本益比 24.1 高於鴻海的 13.4", "低於50日均線167.21元且RSI 47.4", "近 20 日報酬率 -5%，低於大盤"):
            self.assertIsNone(_wrong_comparison(text, cited), text)

    def test_figure_the_tool_never_returned_is_rejected(self):
        item = {"data": {"symbol": "3029.TW", "ma50": 120.5, "return_20d_pct": 49.1}, "as_of": "2026-12-24", "source": "x"}
        self.assertEqual(unsupported_numbers("20 日報酬率為 49.1%，高於 50 日報酬率", [item]), ["50"])
        self.assertEqual(unsupported_numbers("20 日報酬率 49.1%，站上 50 日均線 120.5", [item]), [])


if __name__ == "__main__":
    unittest.main()
