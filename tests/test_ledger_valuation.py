import copy
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from scripts import ledger_store as ledger, ledger_valuation as valuation, market_store


class LedgerValuationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "private.sqlite3")
        self.market_path = os.path.join(self.temp.name, "public.sqlite3")
        self.now = datetime(2026, 10, 28, 8, tzinfo=timezone.utc)

    def add(self, kind="deposit", **values):
        p = ledger.preview("append", {"kind": kind, "date": "2020-01-01", "currency": "TWD", **values}, path=self.path)
        return ledger.commit({**{k: p[k] for k in ["action", "payload", "revision", "preview_id"]}, "consent": True}, path=self.path)

    def quote(self, symbol="2330.TW", currency="TWD", price=150):
        return {"id": 12, "symbol": symbol, "range_value": "3mo", "source_url": market_store.source_url(symbol, "3mo", "1d"),
                "checked_at": self.now.isoformat(), "meta": {"symbol": symbol, "currency": currency, "regularMarketPrice": price,
                "regularMarketTime": int((self.now-timedelta(minutes=1)).timestamp())}}

    def test_cash_and_positions_estimated_separately_per_currency_without_mutation(self):
        self.add("opening_cash", amount="1000")
        self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        profile = self.add("opening_cash", amount="10", currency="USD")
        quotes = {"2330.TW": self.quote()}
        originals = copy.deepcopy((profile, quotes))
        result = valuation.build(profile, quotes, now=self.now)
        self.assertEqual(result["currencies"]["TWD"]["estimated_assets"], "2500")
        self.assertEqual(result["currencies"]["USD"]["estimated_assets"], "10")
        self.assertEqual(result["positions"][0]["market_value"], "1500")
        self.assertEqual(result["ledger_revision"], profile["revision"])
        self.assertEqual((profile, quotes), originals)

    def test_missing_price_blocks_total_not_zero_assets(self):
        self.add("opening_cash", amount="1000")
        self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        profile = self.add("opening_position", symbol="2317.TW", quantity="1", amount="10")
        result = valuation.build(profile, {"2330.TW": self.quote()}, now=self.now)
        self.assertEqual(result["status"], "incomplete_snapshot")
        total = result["currencies"]["TWD"]
        self.assertEqual(total["known_market_value"], "1500")
        self.assertIsNone(total["estimated_assets"])
        self.assertEqual(total["unpriced_count"], 1)
        self.assertIsNone(next(r for r in result["positions"] if r["symbol"] == "2317.TW")["market_value"])

    def test_metadata_price_currency_symbol_and_source_are_not_guessed(self):
        profile = self.add("opening_position", symbol="2330.TW", quantity="1", amount="0")
        for field, value in [("regularMarketPrice", 0), ("regularMarketPrice", True), ("regularMarketPrice", float("nan")),
                             ("regularMarketPrice", 10**400), ("currency", None), ("currency", "USD"), ("symbol", "NVDA"), ("regularMarketTime", None)]:
            quote = self.quote()
            quote["meta"][field] = value
            result = valuation.build(profile, {"2330.TW": quote}, now=self.now)
            self.assertIsNone(result["positions"][0]["market_value"])
            self.assertIsNone(result["currencies"]["TWD"]["estimated_assets"])
        quote = self.quote()
        quote["source_url"] = "https://evil.test/"
        self.assertEqual(valuation.build(profile, {"2330.TW": quote}, now=self.now)["positions"][0]["status"], "source_invalid")

    def test_fetch_time_price_time_future_and_missing_dates_fail_closed(self):
        profile = self.add("opening_position", symbol="2330.TW", quantity="1", amount="0")
        cases = [("checked_at", (self.now-timedelta(minutes=6)).isoformat(), "stale_snapshot"),
                 ("checked_at", "not-a-date", "fetch_date_missing"),
                 ("checked_at", self.now.replace(tzinfo=None).isoformat(), "fetch_date_missing"),
                 ("checked_at", (self.now+timedelta(seconds=1)).isoformat(), "future_or_inconsistent_date"),
                 ("regularMarketTime", int((self.now+timedelta(seconds=1)).timestamp()), "future_or_inconsistent_date"),
                 ("regularMarketTime", int((self.now-timedelta(days=8)).timestamp()), "stale_price")]
        for field, value, status in cases:
            quote = self.quote()
            (quote if field == "checked_at" else quote["meta"])[field] = value
            if status == "stale_snapshot":
                quote["meta"]["regularMarketTime"] = int((self.now-timedelta(minutes=7)).timestamp())
            row = valuation.build(profile, {"2330.TW": quote}, now=self.now)["positions"][0]
            self.assertEqual(row["status"], status)
            self.assertIsNone(row["market_value"])

    def test_quote_before_split_or_latest_position_date_cannot_value_new_share_count(self):
        profile = self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000", date="2026-10-28")
        quote = self.quote()
        quote["meta"]["regularMarketTime"] = int((self.now-timedelta(days=1)).timestamp())
        row = valuation.build(profile, {"2330.TW": quote}, now=self.now)["positions"][0]
        self.assertEqual(row["status"], "price_before_position_event")

    def test_empty_and_closed_positions_need_no_price_and_do_not_create_files(self):
        result = valuation.read(path=self.path, market_path=self.market_path, now=self.now)
        self.assertEqual(result["status"], "empty_ledger")
        self.assertFalse(os.path.exists(self.path))
        self.assertFalse(os.path.exists(self.market_path))
        self.add("opening_position", symbol="2330.TW", quantity="1", amount="100")
        profile = self.add("sell", symbol="2330.TW", quantity="1", price="150")
        result = valuation.build(profile, {}, now=self.now)
        self.assertEqual(result["position_count"], 0)
        self.assertEqual(result["currencies"]["TWD"]["estimated_assets"], "150")

    def test_sqlite_read_uses_actual_quote_metadata_not_adjusted_close_without_network(self):
        self.add("opening_position", symbol="2330.TW", quantity="2", amount="100")
        quote = self.quote(price=150.1234567)
        payload = {"chart": {"error": None, "result": [{"meta": quote["meta"], "timestamp": [int(self.now.timestamp())-120],
            "indicators": {"quote": [{"open": [1], "high": [1], "low": [1], "close": [1], "volume": [1]}], "adjclose": [{"adjclose": [0.5]}]}}]}}
        market_store.save_snapshot("2330.TW", "3mo", "1d", payload, path=self.market_path, observed_at=self.now.isoformat())
        before = ledger.export_backup(path=self.path)["records"]
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("no network")):
            estimate = valuation.read(path=self.path, market_path=self.market_path, now=self.now)
        self.assertEqual(estimate["positions"][0]["price"], "150.1234567")
        self.assertEqual(estimate["positions"][0]["market_value"], "300.246913")
        self.assertEqual(ledger.export_backup(path=self.path)["records"], before)

    def test_concurrent_ledger_change_during_valuation_is_rejected(self):
        profile = self.add(amount="100")
        changed = {**profile, "revision": "changed"}
        with mock.patch.object(ledger, "profile", side_effect=[profile, changed]):
            with self.assertRaises(ledger.Conflict):
                valuation.read(path=self.path, market_path=self.market_path, now=self.now)

    def test_position_limit_is_explicit_and_does_not_publish_partial_assets_as_total(self):
        profile = {"revision": "x", "records": [], "active_count": 41, "balances": {"USD": {"cash": "0"}},
                   "positions": [{"symbol": f"TEST{i}", "currency": "USD", "quantity": "1", "cost_basis": "1"} for i in range(41)]}
        result = valuation.build(profile, {f"TEST{i}": self.quote(f"TEST{i}", "USD") for i in range(41)}, now=self.now)
        self.assertEqual(result["priced_count"], 40)
        self.assertEqual(result["positions"][-1]["status"], "position_limit")
        self.assertIsNone(result["currencies"]["USD"]["estimated_assets"])

    def test_provider_error_or_broken_meta_cannot_become_a_usable_cached_quote(self):
        import json
        import sqlite3
        from contextlib import closing
        profile = self.add("opening_position", symbol="2330.TW", quantity="1", amount="100")
        payload = {"chart": {"result": [{"meta": self.quote()["meta"], "timestamp": [int(self.now.timestamp())-120],
                   "indicators": {"quote": [{"open": [1], "high": [1], "low": [1], "close": [1], "volume": [1]}]}}]}}
        market_store.save_snapshot("2330.TW", "3mo", "1d", payload, path=self.market_path, observed_at=self.now.isoformat())
        for broken in [{"chart": {"error": {"code": "failed"}, "result": payload["chart"]["result"]}},
                       {"chart": {"result": [{"meta": "broken"}]}},
                       {"chart": {"result": [payload["chart"]["result"][0]]*2}}]:
            with closing(sqlite3.connect(self.market_path)) as db, db:
                db.execute("UPDATE market_snapshots SET payload_json=?", (json.dumps(broken),))
            result = valuation.build(profile, valuation.read_quotes(["2330.TW"], path=self.market_path), now=self.now)
            self.assertIsNone(result["positions"][0]["market_value"])
            self.assertIsNone(result["currencies"]["TWD"]["estimated_assets"])
