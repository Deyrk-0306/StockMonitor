import copy
import unittest

from scripts import headline_groups as h


def entry(identity, title="台積電公布九月份營收成長百分之十", *, source="cna", kind="news", date="2026-10-24T04:00:00+00:00", url=None):
    return {"id":identity,"title":title,"source":source,"kind":kind,"published_at":date,
            "url":url or "https://www.cna.com.tw/news/afe/2026102400"+identity+".aspx"}


class HeadlineGroupsTests(unittest.TestCase):
    def test_identical_long_reply_titles_fold_but_keep_all_references(self):
        rows=[entry("01"),entry("02","Re: [新聞] 台積電公布九月份營收成長百分之十",source="ptt",kind="social"),entry("03","Fw: [新聞] 台積電公布九月份營收成長百分之十",source="ptt",kind="social")]
        before=copy.deepcopy(rows);result=h.group_headlines(rows)
        self.assertEqual(result["group_count"],1);self.assertEqual(result["folded_count"],2)
        self.assertEqual(result["groups"][0]["source_count"],2)
        self.assertEqual(set(result["groups"][0]["member_keys"]),{"cna:01","ptt:02","ptt:03"})
        self.assertEqual(rows,before)
        self.assertEqual(result["groups"][0]["group_id"],h.group_headlines(rows[::-1])["groups"][0]["group_id"])

    def test_numbers_negation_and_short_generic_titles_never_fuzzy_merge(self):
        for a,b in [("台積電最新九月份營收年增10%","台積電最新九月份營收年增11%"),("台積電否認取得最新大型客戶訂單","台積電確認取得最新大型客戶訂單"),("台積電最新九月份營收年增-10%","台積電最新九月份營收年增10%"),("台股消息","台股消息")]:
            self.assertEqual(h.group_headlines([entry("01",a),entry("02",b)])["group_count"],2)

    def test_48_hour_anchor_does_not_chain_across_days(self):
        rows=[entry("01",date="2026-10-20T00:00:00Z"),entry("02",date="2026-10-21T06:00:00Z"),entry("03",date="2026-10-22T12:00:00Z")]
        self.assertEqual(h.group_headlines(rows)["group_count"],2)
        rows=[entry("01",date=None),entry("02",date=None)]
        self.assertEqual(h.group_headlines(rows)["group_count"],2)

    def test_official_filings_are_separate_even_with_same_title_or_dataset_url(self):
        rows=[entry("01",source="TWSE",kind="official",url="https://data.gov.tw/dataset/18415"),entry("02",source="TWSE",kind="official",url="https://data.gov.tw/dataset/18415")]
        self.assertEqual(h.group_headlines(rows)["group_count"],2)

    def test_tracking_only_url_changes_fold_without_changing_original_titles(self):
        url="https://www.cna.com.tw/news/afe/202610240001.aspx"
        rows=[entry("01","營收第一版本10%",url=url+"?utm_source=test#anchor"),entry("02","營收修正版本11%",url=url+"?fbclid=test")]
        self.assertEqual(h.group_headlines(rows)["group_count"],1)
        self.assertEqual(h.group_headlines(rows)["groups"][0]["methods"],["same_article_url"])
        self.assertNotEqual(h.article_key(url+"?version=1"),h.article_key(url+"?version=2"))

    def test_generic_or_unsafe_urls_not_treated_as_one_article(self):
        for url in ["https://www.cna.com.tw/","https://data.gov.tw/dataset/18415","https://evil.test/news/afe/202610240001.aspx","javascript:alert(1)","https://user@www.cna.com.tw/news/afe/202610240001.aspx"]:
            self.assertIsNone(h.article_key(url))

    def test_timezone_order_and_no_empty_title_merge(self):
        rows=[entry("01",date="2026-10-24T08:00:00+08:00"),entry("02",date="2026-10-24T02:00:00Z")]
        result=h.group_headlines(rows)
        self.assertEqual(result["groups"][0]["latest_at"],"2026-10-24T02:00:00Z")
        self.assertEqual(h.group_headlines([entry("01",""),entry("02","")])["group_count"],2)
        self.assertEqual(h.group_headlines([])["group_count"],0)
