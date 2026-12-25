import os
import tempfile
import unittest
from contextlib import closing
from unittest import mock

import fetch_data
from scripts import cashflow_store as store, research_store, fundamentals_store


def report(market="TWSE", quarter=2, code="2330", operating="100", investing="-40", financing="0"):
    headers = ["公司<br>代號", "公司名稱", *store.FIELDS.values()]
    cells = [code, "測試公司", operating, investing, financing, "--", "60", "20", "80"]
    return '<h2>' + store.MARKETS[market][1] + '公司第' + '一二三四'[quarter-1] + '季資料</h2><p>單位：新台幣仟元</p><table><tr>' + ''.join('<th>'+x+'</th>' for x in headers) + '</tr><tr>' + ''.join('<td>'+x+'</td>' for x in cells) + '</tr></table>'


class CashflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "research.sqlite3")

    def save(self, year=2026, quarter=2, **kw):
        return store.save_snapshot("TWSE", year, quarter, report(quarter=quarter, **kw), path=self.path)

    def test_parse_preserves_loss_zero_and_missing(self):
        row = store.normalize("TWSE", 2026, 2, report(operating="(1,250)", investing="0"))[0]
        self.assertEqual(row["symbol"], "2330.TW")
        self.assertEqual(row["values"]["operating"], -1250)
        self.assertEqual(row["values"]["investing"], 0)
        self.assertIsNone(row["values"]["fx_effect"])
        self.assertEqual(store.request_parameters("TPEx", 2026, 2)["year"], "115")
        self.assertEqual(store.normalize("TPEx", 2026, 2, report(market="TPEx", code="3680"))[0]["symbol"], "3680.TWO")

    def test_schema_unit_market_and_error_responses_fail_closed(self):
        for html in ["FOR SECURITY REASONS", report().replace("新台幣仟元", "美元"), report(market="TPEx"), report(quarter=3), report().replace("籌資活動之淨現金流入（流出）", "異動欄位"), report(operating="NaN"), report(operating="Infinity"), report(code="../secret"), report()+report()]:
            with self.subTest(html=html[:50]), self.assertRaises(ValueError):
                store.normalize("TWSE", 2026, 2, html)
        for year, quarter in [(True, 2), (2026, True), (2026, 0), (2026, 5), (2026.0, 2)]:
            with self.assertRaises(ValueError):
                store.period_end(year, quarter)

    def test_versions_ttm_and_traceable_sources(self):
        self.assertFalse(store.profile("2330.TW", path=self.path)["ready"])
        first = self.save(operating="100")
        same = store.save_snapshot("TWSE", 2026, 2, '<!-- generated at another time -->'+report(), path=self.path)
        self.assertFalse(same["changed"])
        self.assertEqual(first["snapshot_id"], same["snapshot_id"])
        self.save(2025, 4, operating="180")
        self.save(2025, 2, operating="70")
        profile = store.profile("2330.TW", path=self.path)
        self.assertEqual(profile["ttm"]["values"]["operating"], 210)
        self.assertEqual(profile["ttm"]["period_start"], "2025-07-01")
        self.assertEqual(profile["ttm"]["period_end"], "2026-06-30")
        self.assertEqual(profile["current"]["values"]["operating"], 100)
        self.assertIsNone(profile["current"]["source"]["filed_at"])
        self.assertIsNone(profile["current"]["source"]["source_reported_date"])
        self.assertFalse(profile["backtest_eligible"])
        self.assertIsNone(profile["fcf"])
        self.assertEqual(profile["fcf_status"], "capex_not_in_summary")
        self.save(operating="110")
        self.assertEqual(store.profile("2330.TW", path=self.path)["ttm"]["values"]["operating"], 220)
        coverage = store.coverage(path=self.path)
        self.assertEqual(len(coverage["markets"]["TWSE"]), 3)
        self.assertEqual(coverage["markets"]["TWSE"][0]["record_count"], 1)
        with closing(research_store._connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM cashflow_snapshots").fetchone()[0], 4)
        # A source may revert a correction: the latest successful observation wins,
        # even when the payload matches an earlier saved version.
        reverted = self.save(operating="100")
        self.assertEqual(reverted["snapshot_id"], first["snapshot_id"])
        self.assertEqual(store.profile("2330.TW", path=self.path)["ttm"]["values"]["operating"], 210)
        self.assertEqual(store.coverage(path=self.path)["markets"]["TWSE"][0]["snapshot_id"], first["snapshot_id"])

    def test_missing_period_and_missing_company_never_become_zero(self):
        self.save()
        profile = store.profile("2330.TW", path=self.path)
        self.assertIsNone(profile["ttm"]["values"]["operating"])
        self.assertIn("prior_year_full:operating", profile["ttm"]["missing_components"])
        self.save(2025, 4, code="2317")
        self.save(2025, 2)
        profile = store.profile("2330.TW", path=self.path)
        self.assertEqual(profile["components"]["prior_year_full"]["status"], "company_not_in_source")
        self.assertIsNone(profile["ttm"]["values"]["operating"])
        self.save(2025, 4, operating="0")
        self.save(2025, 2, operating="0")
        self.save(operating="0")
        self.assertEqual(store.profile("2330.TW", path=self.path)["ttm"]["values"]["operating"], 0)

    def test_year_end_is_annual_not_double_counted_and_components_are_validated(self):
        self.save(2026, 4, operating="321")
        profile = store.profile("2330.TW", path=self.path)
        self.assertEqual(profile["ttm"]["values"]["operating"], 321)
        self.assertEqual(profile["ttm"]["period_start"], "2026-01-01")
        self.assertEqual(len(profile["components"]), 1)
        with self.assertRaises(ValueError):
            store.calculate_ttm("2026-06-30", {"current_ytd": {"period_end": "2026-03-31", "values": {"operating": 1}}})
        with self.assertRaises(ValueError):
            store.calculate_ttm("2026-12-31", {"current_ytd": {"period_end": "2026-12-31", "values": {"operating": float('nan')}}})
        with self.assertRaises(ValueError):
            store.profile("../secret", path=self.path)

    def test_income_period_anchors_refresh_and_prevents_silent_stale_cashflow(self):
        from test_fundamentals_store import INCOME
        fundamentals_store.save_snapshot("TWSE", "income", [INCOME], path=self.path)
        self.assertEqual(store.refresh_periods("TWSE", path=self.path), [(2026, 2), (2025, 4), (2025, 2)])
        self.save(2026, 1)
        profile = store.profile("2330.TW", path=self.path)
        self.assertFalse(profile["ready"])
        self.assertEqual(profile["current"]["period_end"], "2026-06-30")
        self.assertEqual(profile["current"]["status"], "snapshot_missing")

    def test_source_failure_keeps_versions_and_other_market_working(self):
        self.save()
        response = mock.Mock(text=report())
        with mock.patch.object(research_store, "DB_PATH", self.path), mock.patch.object(store, "refresh_periods", return_value=[(2026, 2)]), mock.patch("requests.post", side_effect=[ValueError("offline"), response]), mock.patch("time.sleep"):
            result = fetch_data.refresh_research_cashflows()
        self.assertIn("error", result["TWSE:2026-06-30"])
        # Wrong-market response also fails; neither deletes the previously stored data.
        self.assertIn("error", result["TPEx:2026-06-30"])
        self.assertEqual(store.profile("2330.TW", path=self.path)["current"]["values"]["operating"], 100)


if __name__ == "__main__":
    unittest.main()
