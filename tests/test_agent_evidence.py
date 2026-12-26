import unittest
from datetime import date

from scripts.agent.evidence import EvidenceBook, gate


class EvidenceGateTests(unittest.TestCase):
    def setUp(self):
        self.book = EvidenceBook(date(2026, 12, 25))
        self.book.add("price", "Yahoo", "https://finance.yahoo.com/quote/2330.TW", "2026-12-24", None, {"symbol": "2330.TW", "price": 2412.5, "change_pct": -5.12})
        self.book.add("fundamental", "MOPS", "https://mops.twse.com.tw/", "2026-06-30", None, {"eps": 49.33, "revenue_twd": "2.40 兆", "gross_margin_pct": 67.03, "period_end": "2026-06-30"})
        self.book.add("institutional", "TWSE", "javascript:alert(1)", "2026-10-22", None, {"外資": -12695})

    def one(self, text, ids=("E1",), kind="advice"):
        return gate({"claims": [{"kind": kind, "text": text, "evidence": list(ids)}]}, self.book)

    def test_claims_without_real_evidence_are_removed(self):
        for ids in ([], ["E9"], ["E1", "E9"], None):
            result = gate({"claims": [{"kind": "advice", "text": "可以分批觀察", "evidence": ids}]}, self.book)
            self.assertEqual(result["claims"], [])
            self.assertEqual(len(result["removed"]), 1)
            self.assertIn("沒有足夠來源", result["message"])

    def test_invented_numbers_are_removed(self):
        for text in ("目標價 3,000 元", "股價 2,413.5 元", "跌幅 6%", "EPS 49.33 元", "2026-12-23 收盤 2412.5", "停損設 5%以內", "本益比 27 倍"):
            with self.subTest(text=text):
                self.assertEqual(self.one(text)["claims"], [])

    def test_real_and_rounded_numbers_pass(self):
        for text, ids in (("2330.TW 收盤 2,412.5 元，下跌 5.1%", ["E1"]), ("上半年營收 2.4 兆元，毛利率 67%", ["E2"]),
                          ("截至 2026/6/30 EPS 為 49.33", ["E2"]), ("外資賣超 12,695 張", ["E3"]), ("有 2 個重點要看", ["E1"])):
            with self.subTest(text=text):
                result = self.one(text, ids, "fact")
                self.assertEqual(len(result["claims"]), 1, result["removed"])

    def test_right_number_under_the_wrong_name_is_removed(self):
        self.book.add("valuation", "TWSE", None, "2026-12-24", None, {"pe": 24.1, "pb": 7.86, "dividend_yield_pct": 1.6, "gross_margin_pct": 58.6, "rsi14": 47.4})
        for text, kept in (("本益比 24.1，股價淨值比 7.86，殖利率 1.6%", 1), ("毛利率為 58.6%，RSI14 為 47.4", 1), ("本益比 24.1，股價淨值比為 58.6%，殖利率為 1.6%", 0), ("殖利率 7.86%", 0),
                           ("殖利率僅 1.6%，相對於台股平均偏低", 0), ("本益比 24.1，高於部分同業", 0), ("估值略高於過去 5 年平均", 0), ("RSI 47.4，尚未超賣，可能仍有回升空間", 0)):
            with self.subTest(text=text):
                result = self.one(text, ["E4"], "fact")
                self.assertEqual(len(result["claims"]), kept, result["removed"])

    def test_right_number_with_wrong_direction_is_removed(self):
        self.assertEqual(self.one("今日上漲 5.12%")["claims"], [])
        self.assertEqual(self.one("外資買超 12,695 張", ["E3"])["claims"], [])

    def test_guarantees_model_urls_and_stale_sources(self):
        self.assertEqual(self.one("穩賺，一定會漲")["claims"], [])
        result = self.one("外資賣超 12,695 張 https://evil.example/x [E3]", ["E3"], "fact")
        self.assertNotIn("evil", result["claims"][0]["text"])
        self.assertTrue(result["claims"][0]["stale"])
        self.assertIsNone(result["sources"][0]["url"])

    def test_malformed_answers_do_not_crash(self):
        for answer in (None, {}, {"claims": "x"}, {"claims": [None, 3, {}, {"text": None}, {"text": "a", "evidence": "E1"}]}):
            self.assertEqual(gate(answer, self.book)["claims"], [])
