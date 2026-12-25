import copy
import unittest
from datetime import datetime, timezone

from scripts.market_quality import inspect_daily


def payload():
    times = [int(datetime(2026, 10, day, 1, tzinfo=timezone.utc).timestamp()) for day in (20, 21, 22, 23)]
    return {"cache": {"fetched_at": "2026-10-23T04:00:00Z", "status": "stale"},
            "chart": {"result": [{"meta": {"symbol": "0050.TW", "exchangeTimezoneName": "Asia/Taipei",
                 "currentTradingPeriod": {"regular": {"end": int(datetime(2026, 10, 23, 5, 30, tzinfo=timezone.utc).timestamp())}}},
                 "timestamp": times, "indicators": {"quote": [{"open": [10]*4, "high": [11]*4,
                    "low": [9]*4, "close": [10, 10, None, None], "volume": [1000]*4}]}}]}}


class MarketQualityTests(unittest.TestCase):
    def test_missing_bar_is_not_silently_deleted(self):
        original = payload()
        report = inspect_daily("0050.TW", original)
        self.assertEqual(report["source_bar_count"], 4)
        self.assertEqual(report["confirmed_bar_count"], 3)
        self.assertEqual(report["valid_confirmed_bar_count"], 2)
        self.assertEqual(report["invalid_bars"][0]["date"], "2026-10-22")
        self.assertEqual(report["invalid_bars"][0]["missing_fields"], ["close"])
        self.assertEqual(report["unconfirmed_excluded_dates"], ["2026-10-23"])
        self.assertIsNone(report["bars"][-1]["close"])
        self.assertFalse(report["backtest_eligible"])
        self.assertEqual(original, payload())

    def test_observation_time_not_wall_clock_confirms_close(self):
        report = inspect_daily("0050.TW", payload())
        self.assertEqual(report["unconfirmed_excluded_count"], 1)
        changed = payload()
        changed["cache"]["fetched_at"] = "2026-10-23T06:00:00Z"
        self.assertEqual(inspect_daily("0050.TW", changed)["confirmed_bar_count"], 4)

    def test_unknown_observation_or_timezone_rejected(self):
        for change in ("time", "zone", "naive"):
            data = payload()
            if change == "time": data["cache"].pop("fetched_at")
            elif change == "naive": data["cache"]["fetched_at"] = "2026-10-23T06:00:00"
            else: data["chart"]["result"][0]["meta"]["exchangeTimezoneName"] = "invalid/zone"
            with self.assertRaises(ValueError): inspect_daily("0050.TW", data)

    def test_bad_geometry_and_duplicate_exchange_day(self):
        data = payload()
        data["chart"]["result"][0]["indicators"]["quote"][0]["high"][0] = 5
        self.assertIn("ohlc_geometry", inspect_daily("0050.TW", data)["invalid_bars"][0]["invalid_fields"])
        data = payload()
        data["chart"]["result"][0]["timestamp"][1] = data["chart"]["result"][0]["timestamp"][0] + 100
        self.assertIn("duplicate_trading_date", inspect_daily("0050.TW", data)["invalid_bars"][0]["invalid_fields"])


if __name__ == "__main__": unittest.main()
