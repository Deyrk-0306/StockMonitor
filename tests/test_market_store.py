import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

from scripts import market_store as store, research_store


def chart(symbol="2330.TW", close=100):
    return {"chart": {"error": None, "result": [{"meta": {"symbol": symbol, "currency": "TWD", "exchangeTimezoneName": "Asia/Taipei"},
        "timestamp": [1782870600, 1782957000], "indicators": {"quote": [{"open": [99, 100], "high": [101, 102], "low": [98, 99], "close": [100, close], "volume": [1000, 0]}], "adjclose": [{"adjclose": [98, 99]}]}}]}}


class MarketStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "research.sqlite3")
        self.now = datetime(2026, 10, 20, 5, 0, tzinfo=timezone.utc)

    def get(self, fetch, **kw):
        return store.get_chart("2330.TW", "2y", "1d", fetch, path=self.path, now=kw.pop("now", self.now), **kw)

    def test_persists_raw_and_normalized_bars_and_versions(self):
        first = self.get(lambda _: chart())
        self.assertEqual(first["cache"]["status"], "live")
        self.assertFalse(first["cache"]["backtest_eligible"])
        with closing(research_store._connect(self.path)) as connection:
            rows = connection.execute("SELECT * FROM market_bars ORDER BY timestamp").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]["volume"], 0)
            self.assertEqual(rows[1]["adjclose"], 99)
        updated = self.get(lambda _: chart(close=110), force=True, now=self.now+timedelta(minutes=1))
        self.assertNotEqual(first["cache"]["snapshot_id"], updated["cache"]["snapshot_id"])
        with closing(research_store._connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM market_bars").fetchone()[0], 4)

    def test_five_minute_cache_force_refresh_and_honest_stale_timestamp(self):
        fetch = mock.Mock(return_value=chart())
        first = self.get(fetch)
        cached = self.get(fetch, now=self.now+timedelta(seconds=299))
        self.assertEqual(cached["cache"]["status"], "cache")
        self.assertEqual(fetch.call_count, 1)
        forced = self.get(fetch, force=True, now=self.now+timedelta(seconds=299))
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(forced["cache"]["snapshot_id"], first["cache"]["snapshot_id"])
        offline = mock.Mock(side_effect=OSError("offline"))
        stale = self.get(offline, now=self.now+timedelta(seconds=600))
        self.assertEqual(stale["cache"]["status"], "stale")
        self.assertEqual(stale["cache"]["fetched_at"], forced["cache"]["fetched_at"])
        self.assertNotEqual(stale["cache"]["fetched_at"], stale["cache"]["attempted_at"])
        self.assertEqual(stale["chart"], first["chart"])

    def test_errors_do_not_replace_cache_or_reuse_wrong_symbol_range_interval(self):
        first = self.get(lambda _: chart())
        for bad in [{"chart": {"result": None, "error": {"description": "offline"}}}, chart("2317.TW"), chart(close=float("nan"))]:
            result = self.get(lambda _: bad, force=True)
            self.assertEqual(result["cache"]["status"], "stale")
            self.assertEqual(result["cache"]["snapshot_id"], first["cache"]["snapshot_id"])
        for symbol, range_value, interval in [("2317.TW", "2y", "1d"), ("2330.TW", "1y", "1d"), ("2330.TW", "2y", "1h")]:
            with self.assertRaises(OSError):
                store.get_chart(symbol, range_value, interval, mock.Mock(side_effect=OSError("offline")), path=self.path)
        with self.assertRaises(ValueError):
            store.get_chart("../secret", "2y", "1d", lambda _: chart(), path=self.path)

    def test_invalid_chart_structure_numbers_and_missing_closes(self):
        fixtures = []
        for mutate in [lambda r: r.update(timestamp=[2, 1]), lambda r: r.update(timestamp=[1, 1]), lambda r: r.update(timestamp=[True, 2]),
                       lambda r: r["indicators"]["quote"][0].update(close=[None, None]),
                       lambda r: r["indicators"]["quote"][0].update(volume=[-1, 0]),
                       lambda r: r["indicators"]["quote"][0].update(open=[1]),
                       lambda r: r["indicators"]["adjclose"][0].update(adjclose=[1])]:
            payload = chart();mutate(payload["chart"]["result"][0]);fixtures.append(payload)
        for payload in fixtures:
            with self.assertRaises(ValueError):
                store.normalize("2330.TW", payload)
        payload = chart();payload["chart"]["result"][0]["indicators"]["quote"][0]["close"][0] = None
        self.assertIsNone(store.normalize("2330.TW", payload)[0][4])

    def test_source_reverts_to_an_older_payload_and_updates_observation(self):
        a = self.get(lambda _: chart())
        self.get(lambda _: chart(close=110), force=True, now=self.now+timedelta(minutes=1))
        reverted = self.get(lambda _: chart(), force=True, now=self.now+timedelta(minutes=2))
        self.assertEqual(reverted["cache"]["snapshot_id"], a["cache"]["snapshot_id"])
        self.assertEqual(reverted["cache"]["first_observed_at"], a["cache"]["first_observed_at"])
        self.assertEqual(reverted["cache"]["fetched_at"], (self.now+timedelta(minutes=2)).isoformat())

    def test_storage_failure_does_not_hide_good_network_response(self):
        with mock.patch.object(store, "save_snapshot", side_effect=sqlite3.OperationalError("disk full")):
            response = self.get(lambda _: chart())
        self.assertEqual(response["cache"]["status"], "live")
        self.assertEqual(response["cache"]["storage"], "unavailable")
        self.assertIsNone(response["cache"]["snapshot_id"])

    def test_concurrent_identical_requests_fetch_once_and_return_independent_objects(self):
        fetch = mock.Mock(return_value=chart())
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda _: self.get(fetch), range(4)))
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(sum(item["cache"]["status"] == "live" for item in responses), 1)
        responses[0]["chart"]["result"][0]["timestamp"][0] = 0
        self.assertGreater(responses[1]["chart"]["result"][0]["timestamp"][0], 0)

    def test_dividend_and_split_events_are_versioned_without_inventing_payment_dates(self):
        payload = chart()
        payload["chart"]["result"][0]["events"] = {"dividends": {"div1": {"date": 1782870600, "amount": 5.5}},
                                                   "splits": {"split1": {"date": 1782957000, "numerator": 1, "denominator": 4, "splitRatio": "1:4"}}}
        response = self.get(lambda _: payload)
        self.assertIn("events=div%2Csplits", response["cache"]["source_url"])
        events = store.normalize_events(response)
        self.assertEqual(events[0]["amount"], 5.5)
        self.assertEqual(events[0]["currency"], "TWD")
        self.assertNotIn("payment_date", events[0])
        self.assertEqual(events[1]["numerator"], 1)
        with closing(research_store._connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM market_events").fetchone()[0], 2)
        payload["chart"]["result"][0]["events"]["splits"]["split1"]["denominator"] = 0
        fallback = self.get(lambda _: payload, force=True)
        self.assertEqual(fallback["cache"]["status"], "stale")
        self.assertEqual(store.normalize_events(fallback)[1]["denominator"], 4)

    def test_old_source_contract_does_not_satisfy_new_event_query(self):
        old_url = "https://query1.finance.yahoo.com/v8/finance/chart/2330.TW?range=2y&interval=1d"
        with mock.patch.object(store, "source_url", return_value=old_url):
            old = self.get(lambda _: chart())
        fetch = mock.Mock(return_value=chart())
        new = self.get(fetch)
        self.assertEqual(fetch.call_count, 1)
        self.assertNotEqual(new["cache"]["snapshot_id"], old["cache"]["snapshot_id"])
        self.assertIn("events=", new["cache"]["source_url"])


if __name__ == "__main__":
    unittest.main()
