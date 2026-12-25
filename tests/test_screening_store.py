import os
import tempfile
import unittest

from scripts import fundamentals_store as fundamentals, research_store as research, screening_store as screen


def seed(path):
    companies = [{"出表日期": "1151020", "公司代號": code, "公司簡稱": name, "產業別": sector}
                 for code, name, sector in (("2330", "甲公司", "24"), ("2317", "乙公司", "31"), ("2881", "金控公司", "17"), ("1101", "未申報公司", "01"))]
    research.save_universe_snapshot("TWSE", companies, path=path)
    incomes, balances = [], []
    for code, eps in (("2330", "2"), ("2317", "-1")):
        incomes.append({"出表日期": "1151020", "年度": "115", "季別": "2", "公司代號": code,
                        "營業收入": "1000", "營業毛利（毛損）淨額": "300", "營業利益（損失）": "200",
                        "本期淨利（淨損）": "100", "淨利（淨損）歸屬於母公司業主": "100", "基本每股盈餘（元）": eps})
        balances.append({"出表日期": "1151020", "年度": "115", "季別": "2", "公司代號": code, "資產總計": "1000", "負債總計": "300", "權益總計": "700", "流動資產": "400", "流動負債": "200", "每股參考淨值": "20"})
    fundamentals.save_snapshot("TWSE", "income", incomes, path=path)
    fundamentals.save_snapshot("TWSE", "balance", balances, path=path)
    fundamentals.save_snapshot("TWSE", "income_fh", [{"出表日期": "1151020", "年度": "115", "季別": "2", "公司代號": "2881", "本期稅後淨利（淨損）": "100", "基本每股盈餘（元）": "3"}], path=path)
    fundamentals.save_snapshot("TWSE", "balance_fh", [{"出表日期": "1151020", "年度": "115", "季別": "2", "公司代號": "2881", "資產總額": "10000", "負債總額": "9000", "權益總額": "1000"}], path=path)
    fundamentals.save_snapshot("TWSE", "valuation", [{"Date": "1151019", "Code": code, "PEratio": pe, "PBratio": "1", "DividendYield": "0"} for code, pe in (("2330", "10"), ("2317", ""), ("2881", "12"))], path=path)
    research.save_revenue_snapshot("TWSE", [{"出表日期": "1151019", "資料年月": "11509", "公司代號": code,
                                            "營業收入-去年同月增減(%)": yoy, "累計營業收入-前期比較增減(%)": "0"}
                                           for code, yoy in (("2330", "0"), ("2317", ""), ("2881", "10"))], path=path)
    return incomes, balances


class ScreeningTests(unittest.TestCase):
    def test_zero_threshold_missing_and_overlapping_reasons(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            seed(path)
            result = screen.create_run({"min_yoy": 0, "min_eps": 0, "max_pe": 10}, path=path)
            self.assertEqual(result["universe_total"], 4)
            self.assertEqual([item["symbol"] for item in result["items"]], ["2330.TW"])
            self.assertEqual(result["accepted_total"] + result["rejected_total"], 4)
            self.assertEqual(result["items"][0]["metrics"]["yoy_pct"], 0)
            rejected = screen.read_run(result["run_id"], path=path, view="rejected")
            company = next(item for item in rejected["items"] if item["symbol"] == "2317.TW")
            self.assertIn("missing_yoy_pct", company["reasons"])
            self.assertIn("threshold_eps", company["reasons"])
            self.assertGreater(sum(result["exclusions"].values()), result["rejected_total"])
            self.assertTrue(all(check["status"] == "passed" for check in result["items"][0]["checks"]))

    def test_saved_runs_are_immutable_and_same_inputs_reuse_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            incomes, _ = seed(path)
            first = screen.create_run({"sort": "pe_asc"}, path=path)
            repeated = screen.create_run({"family": "ci", "sort": "pe_asc", "min_eps": None}, path=path)
            self.assertEqual(first["run_id"], repeated["run_id"])
            self.assertEqual(first["created_at"], repeated["created_at"])
            fundamentals.save_snapshot("TWSE", "income", incomes, path=path)
            self.assertEqual(first["run_id"], screen.create_run({"sort": "pe_asc"}, path=path)["run_id"])
            self.assertEqual([item["symbol"] for item in first["items"]], ["2330.TW", "2317.TW"])
            fundamentals.save_snapshot("TWSE", "income", [{**item, "基本每股盈餘（元）": "4"} if item["公司代號"] == "2330" else item for item in incomes], path=path)
            newer = screen.create_run({"sort": "pe_asc"}, path=path)
            self.assertNotEqual(first["run_id"], newer["run_id"])
            old_page = screen.read_run(first["run_id"], path=path, limit=1)
            self.assertEqual(old_page["items"][0]["metrics"]["eps"], 2)
            self.assertEqual(newer["items"][0]["metrics"]["eps"], 4)
            exported = screen.read_run(first["run_id"], path=path, export=True)
            self.assertEqual(len(exported["accepted"]), 2)
            self.assertEqual(len(exported["rejected"]), 2)
            self.assertFalse(exported["backtest_eligible"])
            self.assertNotIn("cost", exported["accepted"][0])
            self.assertNotIn("qty", exported["accepted"][0])

    def test_family_policy_and_profile_arithmetic_match(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            seed(path)
            financial = screen.create_run({"family": "fh"}, path=path)
            self.assertEqual([item["symbol"] for item in financial["items"]], ["2881.TW"])
            self.assertIsNone(financial["items"][0]["metrics"]["op_margin_pct"])
            all_groups = screen.create_run({"family": "", "min_op_margin": 0}, path=path)
            self.assertEqual(all_groups["exclusions"]["not_applicable_op_margin_pct"], 1)
            profile = fundamentals.profile("2330.TW", path=path)
            screened = next(item for item in all_groups["items"] if item["symbol"] == "2330.TW")
            self.assertEqual(screened["metrics"]["op_margin_pct"], profile["metrics"]["operating_margin_pct"])
            self.assertEqual(screened["metrics"]["liabilities_assets_pct"], profile["metrics"]["liabilities_assets_pct"])

    def test_conflicts_misaligned_periods_and_scope_filters(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            incomes, balances = seed(path)
            only = screen.create_run({"q": "甲公司", "sector": "24", "period_end": "2026-06-30"}, path=path)
            self.assertEqual(only["universe_total"], 1)
            self.assertEqual(only["accepted_total"], 1)
            fundamentals.save_snapshot("TWSE", "balance", [{**item, "季別": "1"} for item in balances], path=path)
            mismatched = screen.create_run({}, path=path)
            self.assertEqual(mismatched["exclusions"]["period_mismatch"], 2)
            fundamentals.save_snapshot("TWSE", "income_mim", [{**incomes[0], "收入": "1000"}], path=path)
            conflict = screen.create_run({}, path=path)
            self.assertEqual(conflict["exclusions"]["classification_conflict"], 1)
            self.assertEqual(conflict["accepted_total"], 0)
            zero = screen.create_run({"q": "nothing"}, path=path)
            self.assertEqual(zero["universe_total"], 0)

    def test_comparison_is_read_only_and_distinguishes_entries_exits_and_scope_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            incomes, _ = seed(path)
            left = screen.create_run({"min_eps": 0}, path=path)
            right = screen.create_run({"min_eps": -2}, path=path)
            compared = screen.compare_runs(left["run_id"], right["run_id"], path=path)
            self.assertEqual(compared["counts"], {"entered": 1, "exited": 0, "common": 1})
            self.assertEqual(compared["items"][0]["symbol"], "2317.TW")
            self.assertEqual(compared["items"][0]["left"]["status"], "rejected")
            self.assertIn("threshold_eps", compared["items"][0]["left"]["reasons"])
            self.assertEqual(compared["source_changes"], [])
            self.assertEqual(compared["criteria_changes"][0]["field"], "min_eps")
            reversed_comparison = screen.compare_runs(right["run_id"], left["run_id"], path=path, view="exited")
            self.assertEqual(reversed_comparison["counts"]["exited"], 1)
            scoped = screen.create_run({"q": "2330"}, path=path)
            outside = screen.compare_runs(scoped["run_id"], right["run_id"], path=path)
            self.assertEqual(outside["items"][0]["left"]["status"], "outside_scope")
            fundamentals.save_snapshot("TWSE", "income", [{**row, "基本每股盈餘（元）": "9"} for row in incomes], path=path)
            updated = screen.create_run({"min_eps": -2}, path=path)
            changed = screen.compare_runs(right["run_id"], updated["run_id"], path=path, view="common")
            self.assertEqual(len(changed["source_changes"]), 1)
            self.assertEqual(changed["source_changes"][0]["source"], "TWSE:income")
            self.assertTrue(any(item["metric_changes"] for item in changed["items"]))
            same = screen.compare_runs(right["run_id"], right["run_id"], path=path, view="common", limit=1, offset=1)
            self.assertEqual(same["counts"], {"entered": 0, "exited": 0, "common": 2})
            self.assertEqual(len(same["items"]), 1)
            self.assertEqual(same["items"][0]["position_change"], 0)
            self.assertEqual(screen.read_run(left["run_id"], path=path)["items"][0]["metrics"]["eps"], 2)
            for left_id, options, error in [("../secret", {}, ValueError), ("a"*64, {}, LookupError), (left["run_id"], {"view": "bad"}, ValueError), (left["run_id"], {"limit": 0}, ValueError)]:
                with self.assertRaises(error):
                    screen.compare_runs(left_id, right["run_id"], path=path, **options)

    def test_validation_and_absent_sources(self):
        for criteria in ({"max_pe": 0}, {"min_yoy": float("nan")}, {"min_eps": True}, {"sort": "fake"},
                         {"period_end": "2026-02-30"}, {"family": "unknown"}, {"unexpected": "value"}):
            with self.assertRaises(ValueError):
                screen.normalize_criteria(criteria)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "missing.sqlite3")
            with self.assertRaises(screen.ResearchNotReady):
                screen.create_run({}, path=path)
            self.assertIsNone(screen.read_run("a" * 64, path=path))
            with self.assertRaises(ValueError):
                screen.read_run("../secret", path=path)
            with self.assertRaises(ValueError):
                screen.read_run("a" * 64, path=path, limit=1000)


if __name__ == "__main__":
    unittest.main()
