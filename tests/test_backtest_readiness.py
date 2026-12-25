import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts import backtest_readiness as store


class BacktestReadinessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "research.sqlite3")

    def test_missing_database_is_not_created(self):
        result = store.build_report(path=self.path)
        self.assertEqual(result["inventory"]["status"], "missing")
        self.assertFalse(os.path.exists(self.path))
        self.assertFalse(result["backtest_eligible"])
        self.assertIsNone(result["performance"])

    def test_counts_are_evidence_not_certification_and_inspection_never_writes(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executescript("CREATE TABLE market_snapshots(symbol TEXT, interval TEXT);"
                                     "INSERT INTO market_snapshots VALUES('0050.TW','1d');"
                                     "CREATE TABLE market_events(kind TEXT);"
                                     "INSERT INTO market_events VALUES('split');"
                                     "CREATE TABLE private_holdings(secret TEXT);")
            connection.commit()
        before = Path(self.path).read_bytes()
        result = store.build_report(path=self.path)
        self.assertEqual(Path(self.path).read_bytes(), before)
        self.assertEqual(result["inventory"]["daily_symbols"], ["0050.TW"])
        self.assertEqual(result["inventory"]["benchmark_daily_snapshots"], 1)
        checks = {item["id"]: item for item in result["checks"]}
        self.assertEqual(checks["benchmark_total_return"]["status"], "unverified")
        self.assertEqual(checks["corporate_actions"]["status"], "unverified")
        self.assertNotIn("private_holdings", json.dumps(result))
        self.assertFalse(result["backtest_eligible"])

    def test_configuration_complete_cannot_override_data_blockers(self):
        settings = {"costs": {"commission_bps_per_side": 0, "sell_tax_bps": 0,
                              "slippage_bps_per_side": 0, "minimum_commission_twd": 0,
                              "assumptions": "test only, zero-cost sensitivity case"},
                    "execution": {"timing": "next_tradable_open", "untradable_policy": "skip", "max_participation_pct": 1},
                    "validation": {"train_start": "2020-01-01", "train_end": "2022-12-31", "test_start": "2023-01-01", "test_end": "2025-12-31", "parameters_frozen": True},
                    "strategy": dict(rule_version="v1", entry_rule="test", exit_rule="test", sizing_rule="test", rebalance_rule="test", initial_capital_twd=1000000)}
        result = store.build_report(path=self.path, settings=settings)
        configured = [row for row in result["checks"] if row["status"] == "configured"]
        self.assertEqual(len(configured), 4)
        self.assertIn("point_in_time", result["blockers"])
        self.assertIn("execution_engine", result["blockers"])
        self.assertFalse(result["backtest_eligible"])
        self.assertFalse(result["trading_enabled"])

    def test_bad_settings_do_not_coerce_or_crash(self):
        for bad in (None, [], True, {"costs": []}, {"costs": {"commission_bps_per_side": float("nan")}},
                    {"validation": {"train_start": "2020-01-01", "train_end": "2025-01-01", "test_start": "2024-01-01", "test_end": "2025-01-01", "parameters_frozen": True}},
                    {"execution": {"timing": "same_close", "max_participation_pct": True}}):
            with self.subTest(settings=bad):
                result = store.build_report(path=self.path, settings=bad)
                self.assertEqual(len([row for row in result["checks"] if row["scope"] == "configuration_only" and row["blocking"]]), 4)
                json.dumps(result, allow_nan=False)

    def test_corrupt_or_old_database_degrades_without_error_details(self):
        Path(self.path).touch()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("CREATE TABLE market_snapshots(old_column TEXT)")
            connection.commit()
        result = store.build_report(path=self.path)
        self.assertEqual(result["inventory"]["status"], "available")
        self.assertEqual(result["inventory"]["daily_symbols"], [])
        # A directory cannot be interpreted as a research database.
        result = store.build_report(path=self.directory.name)
        self.assertEqual(result["inventory"]["status"], "missing")
        self.assertNotIn(self.directory.name, json.dumps(result))


if __name__ == "__main__":
    unittest.main()
