import datetime as dt
import json
import math
import statistics
import unittest

from scripts.portfolio_risk import build_portfolio_risk


def holding(symbol="2330.TW", quantity=10, price=100, currency="TWD", industry="半導體"):
    return dict(symbol=symbol, quantity=quantity, price=price, currency=currency, industry=industry)


def history(prices, offset=0, **extra):
    return dict(points=[{"date": (dt.date(2025, 1, 1) + dt.timedelta(days=i+offset)).isoformat(), "close": p}
                        for i, p in enumerate(prices)], **extra)


class PortfolioRiskTests(unittest.TestCase):
    def test_fx_duplicates_and_unknown_industry_keep_full_denominator(self):
        report = build_portfolio_risk([holding(quantity=1), holding(quantity=2),
                                       holding("AAPL", 1, 10, "USD", None)], fx_rates={"USD": 30})
        self.assertEqual(report["total_market_value_twd"], 600)
        self.assertEqual(report["positions"][0]["quantity"], 3)
        self.assertEqual([p["weight_pct"] for p in report["positions"]], [50, 50])
        self.assertEqual(report["industry_concentration"][0]["weight_pct"], 50)
        self.assertTrue(any(p["is_unknown"] for p in report["industry_concentration"]))
        self.assertIsNone(report["history"][0]["volatility_annual_pct"])

    def test_missing_valuation_suppresses_all_weights(self):
        for bad in [holding("BAD", price=None), holding("BAD", currency=None), holding("BAD", currency="USD")]:
            result = build_portfolio_risk([holding(), bad])
            self.assertEqual(result["status"], "incomplete")
            self.assertIsNone(result["total_market_value_twd"])
            self.assertEqual(result["known_market_value_subtotal_twd"], 1000)
            self.assertTrue(all(p["weight_pct"] is None for p in result["positions"]))
            self.assertEqual(result["industry_concentration"], [])

    def test_bad_numbers_and_negative_positions_do_not_shrink_denominator(self):
        for number in [True, False, float("nan"), float("inf"), -1, "10", 1e20, 10**1000]:
            result = build_portfolio_risk([holding(), holding("BAD", quantity=number)])
            self.assertFalse(result["valuation_complete"])
            self.assertEqual(len(result["invalid_rows"]), 1)
            self.assertIsNone(result["largest_position_pct"])
            json.dumps(result, allow_nan=False)
        for fx in [True, 0, float("inf"), -1]:
            self.assertFalse(build_portfolio_risk([holding(currency="USD")], fx_rates={"USD": fx})["valuation_complete"])
        result = build_portfolio_risk([holding(quantity=1e-300, price=1e-300), holding("B", quantity=1e-300, price=1e-300)])
        self.assertFalse(result["valuation_complete"])

    def test_zero_and_empty_have_no_concentration(self):
        for rows in [[], [holding(quantity=0, price=None)]]:
            result = build_portfolio_risk(rows)
            self.assertEqual(result["status"], "empty")
            self.assertEqual(result["total_market_value_twd"], 0)
            self.assertIsNone(result["largest_position_pct"])
            self.assertEqual(result["industry_concentration"], [])

    def test_conflicting_duplicates_not_silently_valued(self):
        result = build_portfolio_risk([holding(), holding(price=101)])
        self.assertFalse(result["valuation_complete"])
        self.assertIn("conflicting_duplicate_quote", result["positions"][0]["issues"])
        result = build_portfolio_risk([holding(), holding(industry="電子")])
        self.assertTrue(result["valuation_complete"])
        self.assertIsNone(result["positions"][0]["industry"])

    def test_volatility_and_drawdown_known_formula(self):
        prices = [100, 120, 90] + [90 + i for i in range(19)]
        result = build_portfolio_risk([holding()], histories={"2330.TW": history(prices, price_basis="close")})
        metric = result["history"][0]
        returns = [b/a-1 for a, b in zip(prices, prices[1:])]
        self.assertEqual(metric["status"], "available")
        self.assertAlmostEqual(metric["volatility_annual_pct"], statistics.stdev(returns) * math.sqrt(252) * 100)
        self.assertAlmostEqual(metric["max_drawdown_pct"], -25)
        self.assertEqual(metric["reliability"], "unverified")
        self.assertEqual(metric["price_basis"], "close")
        json.dumps(result, allow_nan=False)

    def test_correlation_aligns_both_dates_and_constant_is_undefined(self):
        prices = [100 + i + (i % 3) for i in range(25)]
        rows = [holding("A"), holding("B")]
        result = build_portfolio_risk(rows, histories={"A": history(prices), "B": history(prices)})
        self.assertAlmostEqual(result["correlations"][0]["correlation"], 1)
        self.assertEqual(result["correlations"][0]["paired_returns"], 24)
        supplied = history(prices)
        supplied["points"].pop(10)
        result = build_portfolio_risk(rows, histories={"A": history(prices), "B": supplied})
        self.assertEqual(result["correlations"][0]["paired_returns"], 22)
        result = build_portfolio_risk(rows, histories={"A": history([100]*25), "B": history(prices)})
        self.assertIsNone(result["correlations"][0]["correlation"])
        self.assertEqual(result["correlations"][0]["status"], "constant_series")

    def test_bad_history_and_insufficient_history_never_zero_risk(self):
        cases = [history([100]*20), history([100, -1]), history([100, True]), history([100, float("nan")]),
                 {"points": [{"date": "2025-01-01", "close": 1}]*21},
                 {"points": [{"date": "2025-02-30", "close": 1}]}]
        for supplied in cases:
            result = build_portfolio_risk([holding()], histories={"2330.TW": supplied})
            self.assertIsNone(result["history"][0]["max_drawdown_pct"])
            self.assertIsNone(result["history"][0]["volatility_annual_pct"])
            json.dumps(result, allow_nan=False)

    def test_limits_types_and_no_input_mutation(self):
        for args in [None, {}, [holding()]*201]:
            with self.assertRaises(ValueError):
                build_portfolio_risk(args)
        for minimum in [True, 19, 251, 20.0]:
            with self.assertRaises(ValueError):
                build_portfolio_risk([], min_returns=minimum)
        with self.assertRaises(ValueError):
            build_portfolio_risk([], histories={str(i): {} for i in range(101)})
        original = [holding()]
        before = json.dumps(original)
        result = build_portfolio_risk(original, histories={"2330.TW": {"points": [{}]*3001}})
        self.assertEqual(before, json.dumps(original))
        self.assertEqual(result["history"][0]["status"], "invalid")

    def test_missing_history_reports_counts_and_dates_without_partial_metrics(self):
        supplied = history([100]*22)
        supplied["points"][20]["close"] = None
        supplied["points"][21]["close"] = None
        metric = build_portfolio_risk([holding()], histories={"2330.TW": supplied})["history"][0]
        self.assertEqual(metric["input_observation_count"], 22)
        self.assertEqual(metric["valid_observation_count"], 20)
        self.assertEqual(metric["invalid_observation_count"], 2)
        self.assertEqual([point["date"] for point in metric["invalid_points"]], ["2025-01-21", "2025-01-22"])
        self.assertIsNone(metric["max_drawdown_pct"])
        self.assertIsNone(metric["volatility_annual_pct"])


if __name__ == "__main__":
    unittest.main()
