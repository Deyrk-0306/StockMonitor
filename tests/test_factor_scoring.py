import os
import tempfile
import unittest

from scripts import factor_scoring as factors, screening_store as screens, fundamentals_store as fundamentals, research_store as research


def rows(count=5):
    return [{"symbol": str(1000+i)+".TW", "market": "TWSE", "sector_code": "24", "family": "ci", "reasons": [],
             "dates": {"income_period_end": "2026-06-30", "revenue_period": "2026-09"},
             "metrics": {"op_margin_pct": i*10, "yoy_pct": i-2, "ytd_pct": i*2, "pe": 6-i, "pb": 6-i, "liabilities_assets_pct": 60-i*10}}
            for i in range(count)]


class FactorScoringTests(unittest.TestCase):
    def test_exact_percentiles_direction_and_weight_contributions(self):
        sample = rows()
        metadata = factors.rank_rows(sample, {"quality": 10, "growth": 20, "value": 30, "defensive": 40})
        self.assertEqual([row["rank"]["score"] for row in sample], [0, 25, 50, 75, 100])
        self.assertEqual(sample[2]["rank"]["factors"]["value"]["contribution"], 15)
        self.assertEqual(sample[0]["rank"]["factors"]["value"]["metrics"][0]["direction"], "lower_better")
        self.assertEqual(metadata["normalized_weights_pct"]["quality"], 10)
        self.assertEqual(len(metadata["peer_groups"][0]["members"]), 5)
        self.assertEqual(sample[0]["rank"]["factors"]["growth"]["metrics"][0]["raw"], -2)

    def test_ties_are_midrank_and_all_equal_is_fifty(self):
        sample = rows()
        for row in sample:
            row["metrics"]["pe"] = 10
            row["metrics"]["pb"] = 1
        factors.rank_rows(sample, {"quality": 0, "growth": 0, "value": 7, "defensive": 0})
        self.assertEqual([row["rank"]["score"] for row in sample], [50]*5)
        sample = rows()
        sample[1]["metrics"]["op_margin_pct"] = 0
        factors.rank_rows(sample, {"quality": 1, "growth": 0, "value": 0, "defensive": 0})
        self.assertEqual(sample[0]["rank"]["score"], 12.5)
        self.assertEqual(sample[1]["rank"]["score"], 12.5)

    def test_missing_active_metrics_exclude_but_zero_weight_does_not_require_them(self):
        sample = rows(6)
        sample[-1]["metrics"]["pe"] = None
        factors.rank_rows(sample, {"quality": 1, "growth": 1, "value": 1, "defensive": 1})
        self.assertEqual(sample[-1]["rank"]["status"], "missing")
        self.assertEqual(sample[-1]["rank"]["missing_metrics"], ["pe"])
        self.assertEqual(sample[0]["rank"]["peer_count"], 5)
        factors.rank_rows(sample, {"quality": 1, "growth": 0, "value": 0, "defensive": 0})
        self.assertEqual(sample[-1]["rank"]["status"], "available")
        self.assertEqual(sample[0]["rank"]["peer_count"], 6)

    def test_market_sector_period_and_active_revenue_month_are_separate_peers(self):
        for field, value in [("market", "TPEx"), ("sector_code", "31"), ("income_period_end", "2026-03-31"), ("revenue_period", "2026-08")]:
            sample = rows(6)
            if field in sample[-1]["dates"]:
                sample[-1]["dates"][field] = value
            else:
                sample[-1][field] = value
            factors.rank_rows(sample, {"quality": 1, "growth": 1, "value": 1, "defensive": 1})
            self.assertEqual(sample[-1]["rank"]["status"], "small_peer_group")
            self.assertEqual(sample[-1]["rank"]["peer_count"], 1)
            self.assertEqual(sample[0]["rank"]["peer_count"], 5)

    def test_financial_and_structural_failures_do_not_join_peers(self):
        sample = rows(7)
        sample[-1]["family"] = "fh"
        sample[-2]["reasons"] = ["period_mismatch"]
        sample[0]["reasons"] = ["threshold_pe", "period_filter"]  # Hard filters do not change peer baseline.
        factors.rank_rows(sample, {"quality": 1, "growth": 1, "value": 1, "defensive": 1})
        self.assertEqual(sample[-1]["rank"]["status"], "unsupported_family")
        self.assertEqual(sample[-2]["rank"]["status"], "structural")
        self.assertEqual(sample[0]["rank"]["status"], "available")
        self.assertEqual(sample[0]["rank"]["peer_count"], 5)

    def test_bad_weights_and_ranking_options_are_rejected(self):
        invalid = [{}, {"quality": 1}]
        invalid.extend({key: value for key in factors.FACTORS} for value in [0, -1, 101, True, "1", float('nan')])
        for weights in invalid:
            with self.assertRaises(ValueError):
                factors.rank_rows(rows(), weights)
        invalid_options = [{"sort": "score_desc"}, {"rank_mode": "unknown"}, {"rank_mode": "industry", "family": "fh"},
                           {"rank_mode": "industry", **{"weight_"+key: 0 for key in factors.FACTORS}},
                           {"weight_growth": True}, {"weight_value": float('inf')}]
        for options in invalid_options:
            with self.assertRaises(ValueError):
                screens.normalize_criteria(options)

    def test_saved_rank_run_is_reproducible_and_search_does_not_change_peer_scores(self):
        from test_fundamentals_store import INCOME, BALANCE
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            research.save_universe_snapshot("TWSE", [{"出表日期": "1151020", "公司代號": str(1000+i), "公司簡稱": "公司"+str(i), "產業別": "24"} for i in range(6)], path=path)
            fundamentals.save_snapshot("TWSE", "income", [{**INCOME, "公司代號": str(1000+i), "營業利益（損失）": str(i*100)} for i in range(6)], path=path)
            fundamentals.save_snapshot("TWSE", "balance", [{**BALANCE, "公司代號": str(1000+i), "資產總計": "1000", "負債總計": str(600-i*100)} for i in range(6)], path=path)
            fundamentals.save_snapshot("TWSE", "valuation", [{"Date": "1151019", "Code": str(1000+i), "PEratio": str(6-i), "PBratio": str(6-i), "DividendYield": "0"} for i in range(6)], path=path)
            research.save_revenue_snapshot("TWSE", [{"出表日期": "1151019", "資料年月": "11509", "公司代號": str(1000+i), "營業收入-去年同月增減(%)": str(i*20), "累計營業收入-前期比較增減(%)": str(i*10)} for i in range(6)], path=path)
            options = {"rank_mode": "industry", "sort": "score_desc"}
            result = screens.create_run(options, path=path)
            self.assertEqual(result["accepted_total"], 6)
            self.assertEqual(result["items"][0]["symbol"], "1005.TW")
            self.assertEqual(result["items"][0]["rank"]["score"], 100)
            self.assertEqual(result["items"][-1]["rank"]["score"], 0)
            single = screens.create_run({**options, "q": "1000"}, path=path)
            self.assertEqual(single["items"][0]["rank"], result["items"][-1]["rank"])
            self.assertEqual(single["ranking"]["peer_groups"][0]["eligible_count"], 6)
            narrowed = screens.create_run({**options, "min_yoy": 80}, path=path)
            self.assertEqual(narrowed["accepted_total"], 2)
            self.assertEqual(narrowed["items"][0]["rank"], result["items"][0]["rank"])
            self.assertEqual(screens.create_run(options, path=path)["run_id"], result["run_id"])
            exported = screens.read_run(result["run_id"], path=path, export=True)
            self.assertEqual(len(exported["ranking"]["peer_groups"][0]["members"]), 6)
            self.assertEqual(exported["ranking"]["version"], factors.VERSION)
            self.assertFalse(exported["backtest_eligible"])


if __name__ == "__main__":
    unittest.main()
