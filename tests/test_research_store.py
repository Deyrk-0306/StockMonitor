import os
import sys
import tempfile
import unittest
from unittest import mock
import requests


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import fetch_data  # noqa: E402
from scripts import research_store  # noqa: E402


TWSE_ROWS = [
    {"出表日期": "1151005", "公司代號": "2330", "公司簡稱": "台積電", "產業別": "24"},
    {"出表日期": "1151005", "公司代號": "2317", "公司簡稱": "鴻海", "產業別": "31"},
]
TPEX_ROWS = [
    {"Date": "1151005", "SecuritiesCompanyCode": "3680", "CompanyAbbreviation": "家登", "SecuritiesIndustryCode": "24"},
]
TWSE_REVENUE = [
    {"出表日期": "1150917", "資料年月": "11508", "公司代號": "2330", "營業收入-去年同月增減(%)": "30.5", "營業收入-上月比較增減(%)": "-2.1", "累計營業收入-前期比較增減(%)": "20.0"},
    {"出表日期": "1150917", "資料年月": "11508", "公司代號": "2317", "營業收入-去年同月增減(%)": "-", "營業收入-上月比較增減(%)": "0", "累計營業收入-前期比較增減(%)": "10"},
]
TPEX_REVENUE = [
    {"出表日期": "1150917", "資料年月": "11508", "公司代號": "3680", "營業收入-去年同月增減(%)": "0", "營業收入-上月比較增減(%)": "1", "累計營業收入-前期比較增減(%)": "5"},
]


class ResearchStoreTests(unittest.TestCase):
    def test_normalization_distinguishes_markets_and_dates(self):
        date, twse = research_store.normalize_company_rows("TWSE", TWSE_ROWS)
        _, tpex = research_store.normalize_company_rows("TPEx", TPEX_ROWS)
        self.assertEqual(date, "2026-10-05")
        self.assertEqual(twse[1]["symbol"], "2330.TW")
        self.assertEqual(tpex[0]["symbol"], "3680.TWO")
        self.assertEqual(tpex[0]["currency"], "TWD")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            research_store.normalize_company_rows("TWSE", TWSE_ROWS + [TWSE_ROWS[0]])
        with self.assertRaisesRegex(ValueError, "mixed"):
            research_store.normalize_company_rows("TWSE", TWSE_ROWS + [{"出表日期": "1151004", "公司代號": "1101", "公司簡稱": "台泥"}])

    def test_snapshot_is_versioned_and_searchable_without_portfolio_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            self.assertFalse(research_store.universe_coverage(path=path)["ready"])
            first = research_store.save_universe_snapshot("TWSE", TWSE_ROWS, path=path, fetched_at="2026-10-05T01:00:00Z")
            repeated = research_store.save_universe_snapshot("TWSE", TWSE_ROWS, path=path, fetched_at="2026-10-05T02:00:00Z")
            self.assertTrue(first["changed"])
            self.assertFalse(repeated["changed"])
            self.assertEqual(first["snapshot_id"], repeated["snapshot_id"])
            research_store.save_universe_snapshot("TPEx", TPEX_ROWS, path=path)
            coverage = research_store.universe_coverage(path=path)
            self.assertEqual(coverage["markets"]["TWSE"]["record_count"], 2)
            self.assertEqual(coverage["markets"]["TWSE"]["last_checked_at"], "2026-10-05T02:00:00Z")
            self.assertEqual(coverage["markets"]["US"]["status"], "not_loaded")
            search = research_store.list_universe(path=path, query="家登")
            self.assertEqual(search["total"], 1)
            self.assertEqual(search["items"][0]["symbol"], "3680.TWO")
            self.assertNotIn("cost", search["items"][0])
            self.assertEqual(research_store.list_universe(path=path, market="TWSE", limit=1)["total"], 2)
            newer = [{**item, "出表日期": "1151006"} for item in TWSE_ROWS]
            second = research_store.save_universe_snapshot("TWSE", newer, path=path)
            self.assertNotEqual(first["snapshot_id"], second["snapshot_id"])
            self.assertEqual(research_store.list_universe(path=path, market="TWSE")["total"], 2)
            with self.assertRaisesRegex(ValueError, "invalid market"):
                research_store.list_universe(path=path, market="NYSE")
            with self.assertRaisesRegex(ValueError, "pagination"):
                research_store.list_universe(path=path, limit=1000)

    def test_independent_source_failure_does_not_erase_other_result(self):
        response = mock.Mock()
        response.json.return_value = TWSE_ROWS
        with mock.patch("requests.get", side_effect=[response, requests.RequestException("offline")]), mock.patch(
            "scripts.research_store.save_universe_snapshot", return_value={"record_count": 2, "source_reported_date": "2026-10-05"}
        ):
            outcome = fetch_data.refresh_research_universe()
        self.assertEqual(outcome["TWSE"]["record_count"], 2)
        self.assertIn("error", outcome["TPEx"])

    def test_monthly_revenue_screen_keeps_zero_and_missing_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            research_store.save_universe_snapshot("TWSE", TWSE_ROWS, path=path)
            research_store.save_universe_snapshot("TPEx", TPEX_ROWS, path=path)
            first = research_store.save_revenue_snapshot("TWSE", TWSE_REVENUE, path=path)
            repeated = research_store.save_revenue_snapshot("TWSE", TWSE_REVENUE, path=path)
            self.assertEqual(first["period"], "2026-08")
            self.assertEqual(first["snapshot_id"], repeated["snapshot_id"])
            self.assertFalse(repeated["changed"])
            research_store.save_revenue_snapshot("TPEx", TPEX_REVENUE, path=path)
            all_rows = research_store.screen_revenue(path=path)
            self.assertEqual(all_rows["universe_total"], 3)
            self.assertEqual(all_rows["screened_total"], 3)
            self.assertEqual(next(item for item in all_rows["items"] if item["symbol"] == "3680.TWO")["yoy_pct"], 0)
            self.assertIsNone(next(item for item in all_rows["items"] if item["symbol"] == "2317.TW")["yoy_pct"])
            screened = research_store.screen_revenue(path=path, min_yoy=20, min_ytd=10)
            self.assertEqual([item["symbol"] for item in screened["items"]], ["2330.TW"])
            self.assertEqual(screened["excluded"]["missing_yoy"], 1)
            self.assertEqual(screened["excluded"]["below_yoy"], 1)
            self.assertFalse(screened["backtest_eligible"])
            with self.assertRaisesRegex(ValueError, "threshold"):
                research_store.screen_revenue(path=path, min_yoy=float("nan"))

    def test_revenue_normalization_rejects_mixed_periods(self):
        with self.assertRaisesRegex(ValueError, "mixed"):
            research_store.normalize_revenue_rows("TWSE", TWSE_REVENUE + [{**TWSE_REVENUE[0], "公司代號": "1101", "資料年月": "11507"}])

    def test_late_older_refresh_does_not_replace_current_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            newer_companies = [{**item, "出表日期": "1151006"} for item in TWSE_ROWS]
            newer_revenue = [{**item, "出表日期": "1151017", "資料年月": "11509"} for item in TWSE_REVENUE]
            research_store.save_universe_snapshot("TWSE", newer_companies, path=path)
            research_store.save_revenue_snapshot("TWSE", newer_revenue, path=path)
            research_store.save_universe_snapshot("TWSE", TWSE_ROWS, path=path)
            research_store.save_revenue_snapshot("TWSE", TWSE_REVENUE, path=path)
            self.assertEqual(research_store.universe_coverage(path=path)["markets"]["TWSE"]["source_reported_date"], "2026-10-06")
            result = research_store.screen_revenue(path=path, query="2330")
            self.assertEqual(result["snapshots"]["TWSE"]["period"], "2026-09")
            self.assertEqual(result["items"][0]["period"], "2026-09")


if __name__ == "__main__":
    unittest.main()
