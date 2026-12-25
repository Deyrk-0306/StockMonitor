import copy
import unittest

from scripts.headline_reading import reading_guide


class HeadlineReadingTests(unittest.TestCase):
    def test_cues_are_explainable_not_sentiment_or_verification(self):
        item = {"kind": "news", "title": "傳出公司預估營收年增10%，EPS 3.2"}
        original = copy.deepcopy(item)
        guide = reading_guide(item)
        self.assertEqual(item, original)
        self.assertEqual(guide["method"], "headline-reading-v1")
        self.assertEqual(guide["sentiment"]["status"], "not_assessed")
        self.assertEqual(guide["fact_status"], "not_verified")
        cues = {c["code"]: c for c in guide["cues"]}
        self.assertEqual(set(cues), {"hearsay", "outlook", "results", "numbers"})
        self.assertEqual(cues["numbers"]["matched_text"], ["10%", "EPS 3.2"])
        self.assertTrue(all(c["question"] for c in cues.values()))

    def test_denials_quotes_and_optimistic_words_never_become_polarity(self):
        for title in ["公司否認傳出獲利上看10億元", "不是預期獲利增加", "網傳大漲？笑死", "暴跌恐慌，大漲狂喜"]:
            guide = reading_guide({"kind": "social", "title": title})
            self.assertEqual(guide["sentiment"]["status"], "not_assessed")
            self.assertEqual(guide["fact_status"], "not_verified")
            self.assertIn("否定", guide["note"])
        cues = reading_guide({"title": "公司否認傳出獲利上看10億元"})["cues"]
        self.assertIn("response", [c["code"] for c in cues])

    def test_official_is_not_independent_confirmation(self):
        guide = reading_guide({"kind": "official", "title": "公司公告營收"})
        self.assertIn("不等於", guide["source_basis"])
        self.assertEqual(guide["fact_status"], "not_verified")
        self.assertIn("推文", reading_guide({"kind": "social"})["source_basis"])
        self.assertIn("全文", reading_guide({"kind": "news"})["source_basis"])

    def test_numbers_preserve_sign_unit_and_zero_not_plain_stock_codes(self):
        guide = reading_guide({"title": "2330 EPS -0.25，營收0％，金額-3.5億元及20萬美元"})
        numbers = next(c for c in guide["cues"] if c["code"] == "numbers")
        self.assertEqual(numbers["matched_text"], ["EPS -0.25", "0%", "-3.5億元", "20萬美元"])
        self.assertFalse(reading_guide({"title": "2330 2026年10月24日"})["cues"])

    def test_missing_text_unknown_source_and_no_keywords_do_not_mean_safe(self):
        for item in [{}, {"title": None}, {"title": "今天的市場觀察", "kind": "unknown"}]:
            guide = reading_guide(item)
            self.assertEqual(guide["cues"], [])
            self.assertIn("未提供", guide["source_basis"])
            self.assertIn("未命中也不代表可信", guide["note"])
            self.assertEqual(len(guide["next_steps"]), 3)

    def test_unicode_case_normalization_and_bounded_output(self):
        guide = reading_guide({"title": "ｅｐｓ ０.５ 預計 " + "10% " * 1000})
        self.assertIn("results", [c["code"] for c in guide["cues"]])
        numbers = next(c for c in guide["cues"] if c["code"] == "numbers")
        self.assertEqual(numbers["matched_text"], ["eps 0.5", "10%"])

