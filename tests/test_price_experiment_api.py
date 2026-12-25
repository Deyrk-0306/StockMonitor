"""Isolated HTTP tests: public-source price experiments, not real trading."""

import copy
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest import mock

from scripts import api_server


def assumptions():
    return {"initial_capital_twd": 100000, "commission_bps_per_side": 10,
            "minimum_commission_twd": 20, "sell_tax_bps": 30,
            "slippage_bps_per_side": 5, "max_participation_pct": 1}


def chart(symbol="2330.TW", *, start="2026-01-01", status="cache", changed=0):
    day = datetime.fromisoformat(start + "T01:00:00+00:00")
    times, closes = [], []
    for index in range(65):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        times.append(int(day.timestamp()))
        closes.append(100 + index + changed)
        day += timedelta(days=1)
    return {"chart": {"error": None, "result": [{"meta": {"symbol": symbol, "currency": "TWD", "exchangeTimezoneName": "Asia/Taipei"}, "timestamp": times,
             "indicators": {"quote": [{"open": closes[:], "close": closes[:], "high": [x+1 for x in closes], "low": [x-1 for x in closes], "volume": [1000000]*len(times)}]}, "events": {}}]},
            "cache": {"status": status, "snapshot_id": 1, "source_url": api_server.market_store.source_url(symbol, "1y", "1d"), "fetched_at": "2026-10-23T08:00:00+00:00"}}


class PriceExperimentApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = api_server.LocalThreadingHTTPServer(("127.0.0.1", 0), api_server.QuoteAPIHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:" + str(cls.server.server_address[1])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "isolated.sqlite3")
        patch = mock.patch.object(api_server.research_store, "DB_PATH", self.path)
        patch.start()
        self.addCleanup(patch.stop)

    def request(self, path="/api/research/price-experiment", *, method="POST", body=None, origin=None):
        headers = {"Content-Type": "application/json"}
        if origin:
            headers["Origin"] = origin
        request = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, headers=headers, method=method)
        try:
            response = urllib.request.urlopen(request, timeout=4)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read()
            return response.status, response.headers, json.loads(raw) if raw else None

    def body(self, **overrides):
        return {"symbol": "2330.TW", "range": "1y", "settings": assumptions(), "acknowledge_price_only": True, **overrides}

    def test_invalid_body_rejected_before_public_fetch(self):
        invalid = [{}, [], self.body(symbol="AAPL"), self.body(symbol="2330.tw"), self.body(acknowledge_price_only=1), self.body(range="5y"), self.body(settings={}), self.body(settings={**assumptions(), "commission_bps_per_side": -1}), self.body(refresh=1), self.body(bars=[]), self.body(settings={**assumptions(), "unrecognized": 1})]
        with mock.patch.object(api_server.market_store, "get_chart", side_effect=AssertionError("invalid body must not fetch")) as fetch:
            for body in invalid:
                with self.subTest(body=body):
                    self.assertEqual(self.request(body=body)[0], 400)
            fetch.assert_not_called()

    def test_server_fetches_public_sources_no_private_holdings(self):
        def source(symbol, range_value, interval, fetch, **kwargs):
            return chart(symbol)
        with mock.patch.object(api_server.market_store, "get_chart", side_effect=source) as fetch:
            status, _, run = self.request(body=self.body(refresh=True))
            self.assertEqual(status, 200)
            self.assertEqual(run["report"]["status"], "completed_experiment")
            self.assertFalse(run["private_holdings_used"])
            self.assertFalse(run["trading_enabled"])
            self.assertEqual(fetch.call_args_list[0].args[:3], ("2330.TW", "1y", "1d"))
            self.assertEqual(fetch.call_args_list[0].kwargs, {"force": True})
            self.assertEqual(fetch.call_args_list[1].args[:3], ("0050.TW", "1y", "1d"))

    def test_stale_source_has_no_performance_or_trades(self):
        with mock.patch.object(api_server.market_store, "get_chart", side_effect=lambda symbol, *a, **kw: chart(symbol, status="stale")):
            status, _, run = self.request(body=self.body())
        self.assertEqual(status, 200)
        self.assertEqual(run["report"]["status"], "blocked")
        self.assertIn("source_not_currently_available", run["report"]["blockers"])
        self.assertIsNone(run["report"]["summary"])
        self.assertEqual(run["report"]["fills"], [])
        self.assertEqual(run["report"]["nav"], [])

    def test_known_official_split_missing_blocks_two_year_experiment(self):
        with mock.patch.object(api_server.market_store, "get_chart", return_value=chart("0050.TW", start="2025-05-01")) as fetch:
            status, _, run = self.request(body=self.body(symbol="0050.TW", range="2y"))
            fetch.assert_called_once()
        self.assertEqual(status, 200)
        self.assertEqual(run["official_audit"]["status"], "missing_source_event")
        self.assertEqual(run["report"]["status"], "blocked")
        self.assertIn("official_corporate_action_missing_source_event", run["report"]["blockers"])
        self.assertIsNone(run["report"]["summary"])

    def test_missing_benchmark_stays_null_not_zero(self):
        def source(symbol, *args, **kwargs):
            if symbol == "0050.TW":
                raise TimeoutError("provider unavailable")
            return chart(symbol)
        with mock.patch.object(api_server.market_store, "get_chart", side_effect=source):
            status, _, run = self.request(body=self.body())
        self.assertEqual(status, 200)
        self.assertEqual(run["report"]["status"], "completed_experiment")
        self.assertIsNone(run["report"]["benchmark"]["price_return_pct"])
        self.assertFalse(run["report"]["benchmark"]["total_return"])
        self.assertEqual(run["report"]["benchmark"]["reason"], "benchmark_source_unavailable")

    def test_0050_window_after_known_split_is_not_false_blocked(self):
        with mock.patch.object(api_server.market_store, "get_chart", return_value=chart("0050.TW")):
            status, _, run = self.request(body=self.body(symbol="0050.TW", range="1y"))
        self.assertEqual(status, 200)
        self.assertEqual(run["official_audit"]["status"], "out_of_scope")
        self.assertEqual(run["report"]["status"], "completed_experiment")
        self.assertFalse(run["official_audit"]["complete_event_history"])

    def test_missing_source_price_not_dropped_or_replaced_by_zero(self):
        broken = chart()
        broken["chart"]["result"][0]["indicators"]["quote"][0]["close"][10] = None
        def source(symbol, *args, **kwargs):
            return broken if symbol == "2330.TW" else chart(symbol)
        with mock.patch.object(api_server.market_store, "get_chart", side_effect=source):
            status, _, run = self.request(body=self.body())
        self.assertEqual(status, 200)
        self.assertEqual(run["quality"]["status"], "invalid")
        self.assertEqual(run["quality"]["invalid_confirmed_bar_count"], 1)
        self.assertEqual(len(run["inputs"]["bars"]), 65)
        self.assertIsNone(run["inputs"]["bars"][10]["close"])
        self.assertEqual(run["report"]["status"], "blocked")
        self.assertIsNone(run["report"]["summary"])

    def test_daily_chart_exposes_same_payload_quality_and_official_audit(self):
        payload = chart("0050.TW", start="2025-05-01")
        with mock.patch.object(api_server.market_store, "get_chart", return_value=payload) as fetch:
            status, _, result = self.request("/api/chart?symbol=0050.TW&range=2y&interval=1d", method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(result["daily_quality"]["confirmed_bar_count"], 65)
        self.assertEqual(result["official_action_audit"]["status"], "missing_source_event")
        fetch.assert_called_once()

    def test_read_export_fixed_and_read_only_without_source_calls(self):
        with mock.patch.object(api_server.market_store, "get_chart", side_effect=lambda symbol, *a, **kw: chart(symbol)):
            first = self.request(body=self.body())[2]
            same = self.request(body=self.body())[2]
        self.assertEqual(first, same)
        run_id = first["run_id"]
        with mock.patch.object(api_server.market_store, "get_chart", side_effect=lambda symbol, *a, **kw: chart(symbol, changed=10)):
            changed = self.request(body=self.body())[2]
        self.assertNotEqual(changed["run_id"], run_id)
        with mock.patch.object(api_server.market_store, "get_chart", side_effect=AssertionError("fixed reads must not fetch")) as fetch:
            for suffix in ["", "/export"]:
                status, _, read = self.request("/api/research/price-experiments/" + run_id + suffix, method="GET")
                self.assertEqual(status, 200)
                self.assertEqual(read, first)
            fetch.assert_not_called()

    def test_source_failure_and_security(self):
        with mock.patch.object(api_server.market_store, "get_chart", side_effect=TimeoutError("sensitive provider data")):
            status, _, error = self.request(body=self.body())
            self.assertEqual(status, 503)
            self.assertNotIn("sensitive", str(error))
        status, headers, _ = self.request(method="GET")
        self.assertEqual(status, 405)
        self.assertEqual(headers["Allow"], "POST")
        self.assertEqual(self.request(body=self.body(), origin="https://evil.example")[0], 403)
        self.assertEqual(self.request("/api/research/price-experiments/" + "a"*64, method="GET")[0], 404)
        self.assertEqual(self.request("/api/research/price-experiments/not-a-hash", method="GET")[0], 400)
        self.assertEqual(self.request("/api/research/price-experiments/" + "a"*64 + "/export", method="GET", origin="https://evil.example")[0], 403)


if __name__ == "__main__":
    unittest.main()
