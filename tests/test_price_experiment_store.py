import copy
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

from scripts import market_store, price_experiment_store as store


def assumptions(**overrides):
    return {"initial_capital_twd": 10000, "commission_bps_per_side": 14.25,
            "minimum_commission_twd": 20, "sell_tax_bps": 30,
            "slippage_bps_per_side": 5, "max_participation_pct": 1, **overrides}


def chart(symbol="2330.TW", count=80, start=None):
    day = start or datetime(2026, 1, 5, 1, tzinfo=timezone.utc)
    timestamps = []
    while len(timestamps) < count:
        if day.weekday() < 5:
            timestamps.append(int(day.timestamp()))
        day += timedelta(days=1)
    closes = [100 + index for index in range(count)]
    return {"chart": {"error": None, "result": [{
        "meta": {"symbol": symbol, "currency": "TWD", "exchangeTimezoneName": "Asia/Taipei",
                 "currentTradingPeriod": {"regular": {"end": timestamps[-1] + 16200}}},
        "timestamp": timestamps,
        "indicators": {"quote": [{"open": closes, "high": [value + 1 for value in closes],
                                   "low": [value - 1 for value in closes], "close": closes[:],
                                   "volume": [1000000] * count}]}}]},
        "cache": {"status": "live", "snapshot_id": 17, "source_url": market_store.source_url(symbol, "1y", "1d"),
                  "fetched_at": datetime.fromtimestamp(timestamps[-1] + 21600, timezone.utc).isoformat(),
                  "first_observed_at": datetime.fromtimestamp(timestamps[-1] + 21600, timezone.utc).isoformat(),
                  "attempted_at": "2026-10-23T08:00:00+00:00", "ttl_seconds": 300}}


class PriceExperimentStoreTests(unittest.TestCase):
    def test_explicit_end_date_changes_range_without_repairing_internal_gaps(self):
        data = chart()
        timestamps = data["chart"]["result"][0]["timestamp"]
        cutoff = datetime.fromtimestamp(timestamps[-3], timezone.utc).date().isoformat()
        data["chart"]["result"][0]["indicators"]["quote"][0]["close"][-1] = None
        whole = self.create(data)
        self.assertEqual(whole["report"]["status"], "blocked")
        selected = self.create(data, end_date=cutoff)
        self.assertEqual(selected["report"]["status"], "completed_experiment")
        self.assertEqual(selected["end_date"], cutoff)
        self.assertEqual(selected["quality"]["outside_selected_end_count"], 2)
        self.assertEqual(len(selected["inputs"]["bars"]), len(timestamps)-2)
        self.assertNotEqual(whole["run_id"], selected["run_id"])
        data["chart"]["result"][0]["indicators"]["quote"][0]["close"][10] = None
        self.assertEqual(self.create(data, end_date=cutoff)["report"]["status"], "blocked")

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "research.sqlite3")

    def create(self, payload=None, settings=None, **kwargs):
        return store.create_run("2330.TW", "1y", settings or assumptions(), payload or chart(), path=self.path, **kwargs)

    def test_repeat_identical_payload_retains_first_created_timestamp_and_one_record(self):
        payload = chart()
        with mock.patch.object(store, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = [datetime(2026, 10, 23, 1, tzinfo=timezone.utc), datetime(2026, 10, 23, 2, tzinfo=timezone.utc)]
            first = self.create(payload)
            second = self.create(copy.deepcopy(payload))
        self.assertEqual(first["report"]["status"], "completed_experiment")
        self.assertEqual(first, second)
        self.assertEqual(first["created_at"], "2026-10-23T01:00:00+00:00")
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM price_experiment_runs").fetchone()[0], 1)
        self.assertEqual(store.read_run(first["run_id"], path=self.path), first)

    def test_settings_and_snapshot_versions_produce_distinct_immutable_runs(self):
        payload = chart()
        first = self.create(payload)
        changed_cost = self.create(payload, settings=assumptions(sell_tax_bps=20))
        payload["cache"]["snapshot_id"] = 18
        changed_source = self.create(payload)
        self.assertEqual(len({item["run_id"] for item in (first, changed_cost, changed_source)}), 3)
        self.assertEqual(store.read_run(first["run_id"], path=self.path), first)
        self.assertEqual(first["inputs"]["bars"][0]["close"], 100)
        self.assertFalse(first["private_holdings_used"])
        self.assertFalse(first["trading_enabled"])

    def test_retrieval_only_cache_metadata_does_not_change_fixed_source_experiment(self):
        primary, baseline = chart(), chart("0050.TW")
        first = self.create(primary, benchmark_payload=baseline)
        primary["cache"]["status"] = "cache"
        primary["cache"]["attempted_at"] = "2026-10-23T09:00:00+00:00"
        baseline["cache"]["status"] = "cache"
        baseline["cache"]["attempted_at"] = "2026-10-23T09:00:00+00:00"
        baseline["cache"]["ttl_seconds"] = 250
        second = self.create(primary, benchmark_payload=baseline)
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["created_at"], second["created_at"])

    def test_bad_confirmed_bar_count_is_truthful_no_silent_drop_or_repair(self):
        payload = chart()
        payload["chart"]["result"][0]["indicators"]["quote"][0]["close"][60] = None
        run = self.create(payload)
        self.assertEqual(run["quality"]["source_bar_count"], 80)
        self.assertEqual(run["quality"]["confirmed_bar_count"], 80)
        self.assertEqual(run["quality"]["invalid_confirmed_bar_count"], 1)
        self.assertEqual(run["quality"]["valid_confirmed_bar_count"], 79)
        self.assertEqual(run["report"]["status"], "blocked")
        self.assertEqual(len(run["inputs"]["bars"]), 80)
        self.assertIsNone(run["report"]["summary"])
        self.assertEqual(run["report"]["fills"], [])

    def test_below_engine_price_precision_is_not_reported_as_valid_quality(self):
        payload = chart()
        quote = payload["chart"]["result"][0]["indicators"]["quote"][0]
        for key in ("open", "high", "low", "close"):
            quote[key][60] = 0.001
        run = self.create(payload)
        self.assertEqual(run["report"]["status"], "blocked")
        self.assertEqual(run["quality"]["invalid_confirmed_bar_count"], 1)
        self.assertEqual(run["quality"]["valid_confirmed_bar_count"], 79)

    def test_confirmation_uses_snapshot_observation_not_wall_clock(self):
        payload = chart()
        timestamps = payload["chart"]["result"][0]["timestamp"]
        payload["cache"]["fetched_at"] = datetime.fromtimestamp(timestamps[-1] + 3600, timezone.utc).isoformat()
        first = self.create(payload)
        second = self.create(payload)
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["quality"]["unconfirmed_excluded_count"], 1)
        self.assertEqual(first["quality"]["confirmed_bar_count"], 79)
        self.assertEqual(first["inputs"]["bars"][-1]["timestamp"], timestamps[-2])
        self.assertTrue(all(fill["timestamp"] > fill["signal_timestamp"] for fill in first["report"]["fills"]))
        self.assertFalse(first["report"]["calendar_verified"])

    def test_source_key_range_or_interval_mismatch_rejected(self):
        for source_url in (market_store.source_url("2330.TW", "2y", "1d"),
                           market_store.source_url("2330.TW", "1y", "1wk"),
                           market_store.source_url("6488.TWO", "1y", "1d")):
            payload = chart()
            payload["cache"]["source_url"] = source_url
            try:
                run = self.create(payload)
            except ValueError:
                continue
            self.assertEqual(run["report"]["status"], "blocked")

    def test_unavailable_main_or_wrong_currency_never_runs(self):
        stale = chart()
        stale["cache"]["status"] = "stale"
        self.assertEqual(self.create(stale)["report"]["status"], "blocked")
        foreign = chart()
        foreign["chart"]["result"][0]["meta"]["currency"] = "USD"
        self.assertEqual(self.create(foreign)["report"]["status"], "blocked")

    def test_benchmark_is_price_only_and_missing_stale_invalid_or_split_stays_null(self):
        good = self.create(benchmark_payload=chart("0050.TW"))
        self.assertIsNotNone(good["report"]["benchmark"]["price_return_pct"])
        self.assertFalse(good["report"]["benchmark"]["total_return"])
        self.assertFalse(good["report"]["benchmark"]["corporate_actions_verified"])
        examples = [None]
        stale = chart("0050.TW")
        stale["cache"]["status"] = "stale"
        examples.append(stale)
        incomplete = chart("0050.TW", count=79)
        examples.append(incomplete)
        split = chart("0050.TW")
        result = split["chart"]["result"][0]
        stamp = result["timestamp"][60]
        result["events"] = {"splits": {str(stamp): {"date": stamp, "numerator": 4, "denominator": 1}}}
        examples.append(split)
        foreign = chart("0050.TW")
        foreign["chart"]["result"][0]["meta"]["currency"] = "USD"
        examples.append(foreign)
        for baseline in examples:
            with self.subTest(baseline=baseline and baseline["cache"]):
                run = self.create(benchmark_payload=baseline)
                self.assertIsNone(run["report"]["benchmark"]["price_return_pct"])
                self.assertTrue(run["report"]["benchmark"]["reason"])
                self.assertFalse(run["report"]["benchmark"]["total_return"])

    def test_known_0050_missing_split_in_observed_window_blocks_without_price_repair(self):
        payload = chart("0050.TW", start=datetime(2025, 5, 1, 1, tzinfo=timezone.utc))
        run = store.create_run("0050.TW", "1y", assumptions(), payload, path=self.path)
        self.assertEqual(run["official_audit"]["status"], "missing_source_event")
        self.assertEqual(run["report"]["status"], "blocked")
        self.assertEqual(run["inputs"]["bars"][0]["close"], 100)
        self.assertIsNone(run["report"]["summary"])

    def test_unknown_id_read_does_not_create_database_and_bad_id_rejected(self):
        self.assertIsNone(store.read_run("a" * 64, path=self.path))
        self.assertFalse(os.path.exists(self.path))
        with self.assertRaises(ValueError):
            store.read_run("not-an-id", path=self.path)


if __name__ == "__main__":
    unittest.main()
