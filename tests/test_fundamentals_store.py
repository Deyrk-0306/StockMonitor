import os
import tempfile
import unittest
from unittest import mock

import requests

import fetch_data
from scripts import fundamentals_store as store, research_store


INCOME = {"出表日期": "1151006", "年度": "115", "季別": "2", "公司代號": "2330", "營業收入": "1,000", "營業毛利（毛損）淨額": "400", "營業利益（損失）": "250", "本期淨利（淨損）": "200", "淨利（淨損）歸屬於母公司業主": "180", "基本每股盈餘（元）": "3.5"}
BALANCE = {"出表日期": "1151006", "年度": "115", "季別": "2", "公司代號": "2330", "資產總計": "2000", "負債總計": "800", "權益總計": "1200", "流動資產": "600", "流動負債": "300", "每股參考淨值": "25"}
VALUATION = {"Date": "1151005", "Code": "2330", "PEratio": "20", "PBratio": "3", "DividendYield": "0"}


class FundamentalsTests(unittest.TestCase):
    def test_normalizes_tpex_metadata_and_keeps_loss_missing_and_zero(self):
        tpex = {key: value for key, value in INCOME.items() if key not in {"出表日期", "年度", "季別", "公司代號"}}
        tpex.update(Date="1151006", Year="115", Season="2", SecuritiesCompanyCode="3680")
        tpex["基本每股盈餘（元）"] = "(2.5)"
        tpex["淨利（淨損）歸屬於母公司業主"] = ""
        _, rows = store.normalize("TPEx", "income", [tpex])
        self.assertEqual(rows[0]["symbol"], "3680.TWO")
        self.assertEqual(rows[0]["period_end"], "2026-06-30")
        self.assertEqual(rows[0]["basis"], "year_to_date")
        self.assertEqual(rows[0]["values"]["eps"], -2.5)
        self.assertIsNone(rows[0]["values"]["parent_net_profit"])
        _, values = store.normalize("TWSE", "valuation", [{**VALUATION, "PEratio": "0"}])
        self.assertIsNone(values[0]["values"]["pe"])
        self.assertEqual(values[0]["values"]["dividend_yield_pct"], 0)

    def test_snapshots_preserve_provenance_and_derived_ratios(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            self.assertFalse(store.profile("2330.TW", path=path)["ready"])
            first = store.save_snapshot("TWSE", "income", [INCOME], path=path)
            self.assertFalse(research_store.universe_coverage(path=path)["ready"])
            self.assertEqual(research_store.list_universe(path=path)["total"], 0)
            same = store.save_snapshot("TWSE", "income", [INCOME], path=path)
            self.assertEqual(first["snapshot_id"], same["snapshot_id"])
            self.assertFalse(same["changed"])
            store.save_snapshot("TWSE", "balance", [BALANCE], path=path)
            store.save_snapshot("TWSE", "valuation", [VALUATION], path=path)
            result = store.profile("2330.TW", path=path)
            self.assertEqual(result["metrics"]["gross_margin_pct"], 40)
            self.assertEqual(result["metrics"]["liabilities_assets_pct"], 40)
            self.assertEqual(result["metrics"]["current_ratio"], 2)
            self.assertIsNone(result["available_at"])
            self.assertFalse(result["backtest_eligible"])
            self.assertEqual(store.coverage(path=path)["markets"]["TWSE"]["income"]["record_count"], 1)
            self.assertFalse(store.profile("2881.TW", path=path)["ready"])
            with self.assertRaises(ValueError):
                store.save_snapshot("TWSE", "income", [{**INCOME, "營業收入": "broken"}], path=path)
            self.assertEqual(store.profile("2330.TW", path=path)["sections"]["income"]["values"]["revenue"], 1000)
            store.save_snapshot("TWSE", "income", [{**INCOME, "出表日期": "1150906", "基本每股盈餘（元）": "2"}], path=path)
            self.assertEqual(store.profile("2330.TW", path=path)["sections"]["income"]["values"]["eps"], 3.5)

    def test_invalid_schema_and_denominators(self):
        for payload in ([INCOME, INCOME], [{**INCOME, "年度": "oops"}], [{**INCOME, "營業收入": "NaN"}], [{}]):
            with self.assertRaises(ValueError):
                store.normalize("TWSE", "income", payload)
        self.assertIsNone(store._ratio({"a": 1, "b": 0}, "a", "b"))
        self.assertIsNone(store._ratio({"a": None, "b": 1}, "a", "b"))
        with self.assertRaises(ValueError):
            store.profile("../secret")

    def test_fetch_failure_keeps_source_independence(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(research_store, "DB_PATH", os.path.join(directory, "research.sqlite3")):
            responses = []
            for payload in ([INCOME], [BALANCE], [VALUATION]):
                response = mock.Mock()
                response.json.return_value = payload
                responses.append(response)
            response_by_url = dict(zip((store.SOURCES["TWSE"][key] for key in ("income", "balance", "valuation")), responses))
            def fetch(url, **kwargs):
                if url not in response_by_url:
                    raise requests.RequestException("offline")
                return response_by_url[url]
            with mock.patch("requests.get", side_effect=fetch):
                result = fetch_data.refresh_research_fundamentals()
            self.assertEqual(result["TWSE:income"]["record_count"], 1)
            self.assertIn("error", result["TPEx:income"])
            self.assertTrue(store.profile("2330.TW")["ready"])

    def test_financial_families_keep_their_own_fields_and_ratio_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            for family in ("basi", "bd", "fh", "ins", "mim"):
                code = {"basi": "2801", "bd": "2855", "fh": "2881", "ins": "2816", "mim": "1409"}[family]
                income = {"出表日期": "1151019", "年度": "115", "季別": "2", "公司代號": code,
                          "本期稅後淨利（淨損）" if family == "fh" else "本期淨利（淨損）": "-200",
                          "基本每股盈餘（元）": "-1", "利息淨收益": "100", "收入": "500"}
                balance = {"出表日期": "1151019", "年度": "115", "季別": "2", "公司代號": code,
                           "資產總額": "1000", "負債總額": "800", "權益總額": "200", "每股參考淨值": "0", "流動資產": "100", "流動負債": "50"}
                store.save_snapshot("TWSE", "income_" + family, [income], path=path)
                store.save_snapshot("TWSE", "balance_" + family, [balance], path=path)
                result = store.profile(code + ".TW", path=path)
                self.assertEqual(result["accounting_family"], family)
                self.assertEqual(result["sections"]["income"]["values"]["eps"], -1)
                self.assertIsNone(result["sections"]["income"]["values"]["parent_net_profit"])
                self.assertEqual(result["sections"]["balance"]["values"]["book_value_ps"], 0)
                for key in ("gross_margin_pct", "operating_margin_pct", "net_margin_pct", "current_ratio"):
                    self.assertIsNone(result["metrics"][key])
                    self.assertEqual(result["metrics_status"][key], "not_applicable")
                self.assertEqual(result["metrics"]["liabilities_assets_pct"], 80)
            self.assertEqual(store.coverage(path=path)["financial_totals"]["TWSE"]["income"]["record_count"], 5)

    def test_blank_template_is_zero_members_but_truncated_schema_is_rejected(self):
        template = {"Date": "1151019", "Year": "", "Season": "", "SecuritiesCompanyCode": "", "本期稅後淨利（淨損）": "", "基本每股盈餘（元）": ""}
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            result = store.save_snapshot("TPEx", "income_fh", [template], path=path)
            self.assertEqual(result["record_count"], 0)
            coverage = store.coverage(path=path)
            self.assertEqual(coverage["markets"]["TPEx"]["income_fh"]["status"], "source_empty")
            self.assertEqual(coverage["financial_totals"]["TPEx"]["income"]["record_count"], 0)
            with self.assertRaises(ValueError):
                store.save_snapshot("TPEx", "income_fh", [{"Date": "1151019", "SecuritiesCompanyCode": ""}], path=path)
            with self.assertRaises(ValueError):
                store.normalize("TPEx", "income_bd", [{**INCOME, "公司代號": "5864", "SecuritiesCompanyCode": "9999"}])

    def test_classification_conflict_is_explicit_and_newer_period_wins(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            store.save_snapshot("TWSE", "income", [INCOME], path=path)
            mixed = {**INCOME, "收入": "1000"}
            store.save_snapshot("TWSE", "income_mim", [mixed], path=path)
            result = store.profile("2330.TW", path=path)
            self.assertEqual(result["accounting_family"], "conflict")
            self.assertEqual(result["sections"]["income"]["status"], "classification_conflict")
            self.assertEqual(result["sections"]["income"]["values"], {})
            self.assertEqual(store.coverage(path=path)["financial_totals"]["TWSE"]["income"]["record_count"], 1)
            self.assertEqual(store.coverage(path=path)["financial_totals"]["TWSE"]["income"]["multiple_family_symbols"], 1)
            store.save_snapshot("TWSE", "income_mim", [{**mixed, "出表日期": "1151019", "季別": "3"}], path=path)
            result = store.profile("2330.TW", path=path)
            self.assertEqual(result["accounting_family"], "mim")
            self.assertEqual(result["sections"]["income"]["period_end"], "2026-09-30")

    def test_tpex_securities_metadata_can_use_chinese_code_and_year(self):
        payload = {"Date": "1151019", "年度": "115", "季別": "2", "公司代號": "5864", "CompanyName": "致和證", "本期淨利（淨損）": "100", "基本每股盈餘（元）": "2", "收益": "1000"}
        _, rows = store.normalize("TPEx", "income_bd", [payload])
        self.assertEqual(rows[0]["symbol"], "5864.TWO")
        self.assertEqual(rows[0]["values"]["revenue"], 1000)


if __name__ == "__main__":
    unittest.main()
