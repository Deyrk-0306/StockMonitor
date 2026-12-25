import copy
import json
import random
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from scripts import strategy_replay as engine


def settings(**overrides):
    return {"initial_capital_twd": 10000, "commission_bps_per_side": 10,
            "minimum_commission_twd": 20, "sell_tax_bps": 30,
            "slippage_bps_per_side": 5, "max_participation_pct": 1, **overrides}


def bars(closes=None):
    closes = closes or [100 + index for index in range(56)]
    day = datetime(2025, 1, 1, 1, tzinfo=timezone.utc)
    rows = []
    for close in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        rows.append({"timestamp": int(day.timestamp()), "open": close, "high": close + 1,
                     "low": close - 1, "close": close, "volume": 1000000})
        day += timedelta(days=1)
    return rows


class StrategyReplayTests(unittest.TestCase):
    def replay(self, rows=None, **kwargs):
        return engine.replay(rows or bars(), settings=kwargs.pop("settings", settings()), events=kwargs.pop("events", []), **kwargs)

    def test_next_provided_open_no_same_close_and_no_future_close_lookahead(self):
        original = bars([100] * 50 + [150, 160, 170, 180])
        original[51].update(open=99, low=98, high=161)
        result = self.replay(original)
        self.assertEqual(result["status"], "completed_experiment")
        first = result["fills"][0]
        self.assertEqual(first["timestamp"], original[51]["timestamp"])
        self.assertEqual(first["signal_timestamp"], original[50]["timestamp"])
        self.assertEqual(first["open"], 99)
        changed = copy.deepcopy(original)
        changed[51].update(close=1, low=1)
        second = self.replay(changed)
        self.assertEqual(second["fills"][0], first)
        self.assertFalse(any(row["timestamp"] <= original[50]["timestamp"] for row in result["fills"]))

    def test_costs_slippage_integer_shares_and_end_mark_without_liquidation(self):
        rows = bars([index + 50 for index in range(50)] + [100, 100, 100])
        result = self.replay(rows, settings=settings(initial_capital_twd=1000, commission_bps_per_side=100, slippage_bps_per_side=100))
        fill = result["fills"][0]
        self.assertEqual(fill["shares"], 9)
        self.assertEqual(fill["assumed_price"], 101)
        self.assertEqual(fill["notional"], 909)
        self.assertEqual(fill["commission"], 20)
        self.assertEqual(fill["cash_after"], 71)
        self.assertEqual(result["summary"]["ending_equity_twd"], 971)
        self.assertEqual(result["summary"]["ending_shares"], 9)
        self.assertFalse(result["summary"]["forced_liquidation"])
        self.assertEqual(result["summary"]["commission_twd"], 20)

    def test_sells_and_ledger_reconcile_every_fill_costs_once(self):
        rows = bars([100 + index for index in range(50)] + [150] * 3 + [50] * 30)
        result = self.replay(rows)
        self.assertEqual(result["status"], "completed_experiment")
        self.assertTrue(any(fill["side"] == "sell" for fill in result["fills"]))
        cash, shares = Decimal("10000"), 0
        for fill in result["fills"]:
            notional, commission, tax = (Decimal(str(fill[key])) for key in ("notional", "commission", "sell_tax"))
            expected = -notional - commission if fill["side"] == "buy" else notional - commission - tax
            self.assertEqual(Decimal(str(fill["cash_delta"])), expected)
            cash += expected
            shares += fill["shares"] * (1 if fill["side"] == "buy" else -1)
            self.assertEqual(float(cash), fill["cash_after"])
            self.assertEqual(shares, fill["shares_after"])
            self.assertGreaterEqual(cash, 0)
            self.assertGreaterEqual(shares, 0)
        summary = result["summary"]
        self.assertEqual(float(cash), summary["ending_cash_twd"])
        self.assertEqual(shares, summary["ending_shares"])
        self.assertEqual(summary["commission_twd"], sum(fill["commission"] for fill in result["fills"]))
        self.assertAlmostEqual(summary["sell_tax_twd"], sum(fill["sell_tax"] for fill in result["fills"]))

    def test_volume_cap_uses_previous_observed_volume_not_next_days_future_total(self):
        rows = bars()
        rows[49]["volume"] = 10
        result = self.replay(rows, settings=settings(max_participation_pct=10))
        self.assertEqual(result["fills"][0]["shares"], 1)
        rows[50]["volume"] = 0
        blocked_fill = self.replay(rows)
        self.assertFalse(any(fill["timestamp"] == rows[50]["timestamp"] for fill in blocked_fill["fills"]))
        self.assertTrue(blocked_fill["skipped"])

    def test_warmup_missing_unordered_duplicate_and_bad_prices_block_without_partial_output(self):
        examples = [bars()[:51]]
        for field, bad in (("open", None), ("volume", True), ("close", float("nan")), ("low", -1), ("high", 1), ("timestamp", True)):
            example = bars()
            example[51][field] = bad
            examples.append(example)
        example = bars()
        example[51]["timestamp"] = example[50]["timestamp"]
        examples.append(example)
        example = bars()
        example[51]["timestamp"] = example[50]["timestamp"] + 1
        examples.append(example)
        examples.append(list(reversed(bars())))
        for example in examples:
            result = self.replay(example)
            self.assertEqual(result["status"], "blocked")
            self.assertTrue(result["blockers"])
            self.assertEqual(result["fills"], [])
            self.assertEqual(result["nav"], [])
            self.assertIsNone(result["summary"])
            json.dumps(result, allow_nan=False)

    def test_assumptions_required_and_bool_nan_negative_refused(self):
        for config in (None, {}, settings(initial_capital_twd=True), settings(sell_tax_bps=-1),
                       settings(slippage_bps_per_side=float("inf")), settings(max_participation_pct=101)):
            self.assertEqual(self.replay(settings=config)["status"], "blocked")

    def test_events_unknown_and_splits_in_warmup_or_replay_block_dividends_not_added(self):
        rows = bars()
        self.assertIn("corporate_action_observations_unknown", self.replay(events=None)["blockers"])
        for index in (0, 30, 50, 55):
            split = [{"kind": "splits", "timestamp": rows[index]["timestamp"], "numerator": 4, "denominator": 1}]
            self.assertIn("observed_split_in_input_period", self.replay(events=split)["blockers"])
        dividend = [{"kind": "dividends", "timestamp": rows[51]["timestamp"], "amount": 10}]
        result = self.replay(events=dividend)
        self.assertEqual(result["summary"], self.replay()["summary"])
        self.assertFalse(result["total_return"])
        self.assertEqual(result["assumptions"]["dividends_observed_ignored"], 1)

    def test_expected_observation_set_and_benchmark_must_match_without_zero_imputation(self):
        rows = bars()
        expected = [row["timestamp"] for row in rows]
        self.assertEqual(self.replay(settings=settings(expected_timestamps=expected))["status"], "completed_experiment")
        self.assertIn("missing_or_extra_trading_observations", self.replay(rows[:-2] + rows[-1:], settings=settings(expected_timestamps=expected))["blockers"])
        result = self.replay(benchmark_bars=rows)
        self.assertAlmostEqual(result["benchmark"]["price_return_pct"], (155 / 149 - 1) * 100)
        self.assertFalse(result["benchmark"]["total_return"])
        result = self.replay(benchmark_bars=rows[:-1])
        self.assertIsNone(result["benchmark"]["price_return_pct"])
        self.assertEqual(result["benchmark"]["reason"], "benchmark_observation_dates_mismatch")
        self.assertIsNone(self.replay()["benchmark"]["price_return_pct"])

    def test_all_cash_is_real_zero_not_fabricated_missing_data_and_deterministic(self):
        rows = bars([100] * 55)
        first, second = self.replay(rows), self.replay(rows)
        self.assertEqual(first, second)
        self.assertEqual(first["summary"]["price_strategy_return_pct"], 0)
        self.assertEqual(first["summary"]["fill_count"], 0)
        self.assertEqual(first["nav"][-1]["cash"], 10000)
        self.assertFalse(first["backtest_eligible"])
        self.assertFalse(first["calendar_verified"])
        self.assertFalse(first["trading_enabled"])

    def test_extreme_minimum_fee_skips_instead_of_negative_cash(self):
        result = self.replay(settings=settings(minimum_commission_twd=1000000))
        self.assertEqual(result["status"], "completed_experiment")
        self.assertEqual(result["summary"]["fill_count"], 0)
        self.assertEqual(result["summary"]["ending_cash_twd"], 10000)
        self.assertTrue(result["skipped"])

    def test_malformed_event_and_precision_floor_block_extra_metadata_is_ignored(self):
        for event in ({"kind": [], "timestamp": 123}, {"kind": "splits", "timestamp": True}, {}, None):
            self.assertEqual(self.replay(events=[event])["status"], "blocked")
        too_small = bars()
        too_small[0].update(open=1e-20, close=1e-20, low=1e-20, high=1e-20)
        self.assertIn("price_below_experiment_precision", self.replay(too_small)["blockers"])
        decorated = bars()
        decorated[0]["unrelated"] = object()
        self.assertEqual(self.replay(decorated), self.replay())

    def test_seeded_paths_reconcile_nav_and_never_borrow_or_short(self):
        generator = random.Random(42)
        for _ in range(12):
            rows = bars([round(generator.uniform(10, 200), 2) for _ in range(160)])
            for row in rows:
                row["volume"] = generator.randint(0, 2000)
            config = settings(commission_bps_per_side=14.25, minimum_commission_twd=1,
                              max_participation_pct=10, slippage_bps_per_side=25)
            result = self.replay(rows, settings=config)
            self.assertEqual(result["status"], "completed_experiment")
            cash, shares = Decimal("10000"), 0
            for fill in result["fills"]:
                cash += Decimal(str(fill["cash_delta"]))
                shares += fill["shares"] * (1 if fill["side"] == "buy" else -1)
                self.assertEqual(float(cash), fill["cash_after"])
                self.assertGreaterEqual(cash, 0)
                self.assertGreaterEqual(shares, 0)
            for nav in result["nav"]:
                expected = Decimal(str(nav["cash"])) + nav["shares"] * Decimal(str(nav["close"]))
                self.assertAlmostEqual(nav["equity"], float(expected), places=6)
            self.assertEqual(result["summary"]["ending_cash_twd"], float(cash))
            self.assertEqual(result["summary"]["ending_shares"], shares)
            json.dumps(result, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
