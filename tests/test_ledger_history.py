import copy
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from scripts import ledger_history as history, ledger_store as ledger, market_store, official_price_store


class LedgerHistoryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 28, 4, tzinfo=timezone.utc)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "private.sqlite3")
        self.market = os.path.join(self.temp.name, "public.sqlite3")

    def add(self, kind, day="2026-10-23", **fields):
        preview = ledger.preview("append", {"date": day, "kind": kind, "currency": "TWD", **fields}, path=self.path)
        return ledger.commit({**{k: preview[k] for k in ["action", "payload", "revision", "preview_id"]}, "consent": True}, path=self.path)

    def source(self, symbol="2330.TW"):
        dates = ["2026-10-23", "2026-10-26", "2026-10-27"]
        stamps = [int(datetime.fromisoformat(d+"T05:30:00+00:00").timestamp()) for d in dates]
        payload = {"chart": {"error": None, "result": [{"meta": {"symbol": symbol, "currency": "TWD", "exchangeTimezoneName": "Asia/Taipei", "dataGranularity": "1d"},
                    "timestamp": stamps, "indicators": {"quote": [{"open": [100]*3, "high": [200]*3, "low": [90]*3,
                    "close": [100, 110, 120], "volume": [1]*3}], "adjclose": [{"adjclose": [1, 1, 1]}]}, "events": {}}]}}
        return {"id": 1, "symbol": symbol, "range_value": "3mo", "source_url": market_store.source_url(symbol, "3mo", "1d"), "checked_at": self.now.isoformat(), "payload": payload}

    def test_replays_daily_quantities_and_cash_not_final_positions_or_adjusted_close(self):
        self.add("deposit", amount="1000")
        self.add("buy", symbol="2330.TW", quantity="2", price="100", fees="1")
        self.add("deposit", day="2026-10-26", amount="200")
        profile = self.add("sell", day="2026-10-27", symbol="2330.TW", quantity="1", price="125", fees="1", taxes="1")
        result = history.build(profile, {"2330.TW": self.source()}, now=self.now)
        days = {d["date"]: d for d in result["days"]}
        self.assertEqual(days["2026-10-23"]["assets"], "999")
        self.assertEqual(days["2026-10-26"]["assets"], "1219")
        self.assertEqual(days["2026-10-27"]["assets"], "1242")
        self.assertEqual(days["2026-10-26"]["net_external_flow"], "200")
        self.assertEqual(result["period_flows"]["net_external_flow"], "1200")
        self.assertEqual(days["2026-10-27"]["activity_counts"], {"sell": 1})
        self.assertIsNone(days["2026-10-24"]["assets"])
        self.assertEqual(days["2026-10-24"]["missing"][0]["reason"], "daily_close_missing")
        self.assertEqual(result["priced_day_count"], 3)
        self.assertEqual(result["end_date"], "2026-10-27")
        self.assertNotIn("return", result)

    def test_opening_unknown_cash_is_not_zero_and_known_zero_is_allowed(self):
        profile = self.add("opening_position", symbol="2330.TW", quantity="1", amount="0")
        day = history.build(profile, {"2330.TW": self.source()}, now=self.now)["days"][0]
        self.assertIsNone(day["assets"])
        self.assertIsNone(day["cash"])
        self.assertTrue(day["opening_cash_unknown"])
        profile = self.add("opening_cash", amount="0")
        self.assertEqual(history.build(profile, {"2330.TW": self.source()}, now=self.now)["days"][0]["assets"], "100")

    def test_metadata_sources_and_bad_bars_fail_closed(self):
        self.add("deposit", amount="1000")
        profile = self.add("buy", symbol="2330.TW", quantity="1", price="100")
        variants = []
        for field, value in [("symbol", "NVDA"), ("currency", "USD"), ("exchangeTimezoneName", "America/New_York"), ("dataGranularity", "1wk")]:
            source = self.source()
            source["payload"]["chart"]["result"][0]["meta"][field] = value
            variants.append(source)
        source = self.source(); source["source_url"] = "https://evil.test/"; variants.append(source)
        source = self.source(); source["checked_at"] = "2026-10-29T00:00:00+00:00"; variants.append(source)
        source = self.source(); source["payload"] = None; variants.append(source)
        source = self.source(); source["payload"]["chart"]["result"][0]["meta"] = None; variants.append(source)
        source = self.source(); source["payload"]["chart"]["result"][0]["timestamp"][1] = source["payload"]["chart"]["result"][0]["timestamp"][0]; variants.append(source)
        for source in variants:
            with self.subTest(source=source):
                result = history.build(profile, {"2330.TW": source}, now=self.now)
                self.assertEqual(result["priced_day_count"], 0)
                self.assertEqual(result["symbol_statuses"]["2330.TW"], "source_invalid")

    def test_source_and_ledger_splits_do_not_mix_adjusted_prices_with_old_quantities(self):
        self.add("deposit", amount="1000")
        profile = self.add("buy", symbol="2330.TW", quantity="2", price="100")
        source = self.source()
        event_date = source["payload"]["chart"]["result"][0]["timestamp"][1]
        source["payload"]["chart"]["result"][0]["events"] = {"splits": {"x": {"date": event_date, "numerator": 2, "denominator": 1}}}
        result = history.build(profile, {"2330.TW": source}, now=self.now)
        self.assertEqual(result["priced_day_count"], 0)
        self.assertEqual(result["symbol_statuses"]["2330.TW"], "split_adjustment_unresolved")
        self.assertEqual(result["action_review"]["rows"][0]["status"], "source_only_needs_review")
        profile = self.add("split", day="2026-10-26", symbol="2330.TW", split_new="2", split_old="1", note="verified manually")
        result = history.build(profile, {"2330.TW": self.source()}, now=self.now)
        self.assertEqual(result["priced_day_count"], 0)
        self.assertEqual(result["symbol_statuses"]["2330.TW"], "ledger_split_unresolved")
        self.assertEqual(result["action_review"]["rows"][0]["status"], "ledger_only_coverage_unknown")
        matched = history.build(profile, {"2330.TW": source}, now=self.now)
        self.assertEqual(matched["action_review"]["rows"][0]["status"], "same_date_ratio_needs_review")
        self.assertEqual(matched["priced_day_count"], 0)

    def test_sold_positions_still_require_historical_sources_then_cash_only_is_valid(self):
        self.add("deposit", amount="1000")
        self.add("buy", symbol="2330.TW", quantity="1", price="100")
        profile = self.add("sell", day="2026-10-26", symbol="2330.TW", quantity="1", price="120")
        result = history.build(profile, {}, now=self.now)
        self.assertIsNone(result["days"][0]["assets"])
        self.assertEqual(result["days"][-1]["assets"], "1020")

    def test_voided_entries_fx_and_foreign_currencies_are_not_fabricated_returns(self):
        self.add("deposit", amount="1000")
        profile = self.add("fx", day="2026-10-26", amount="300", to_currency="USD", to_amount="10", note="actual amounts")
        result = history.build(profile, {}, now=self.now)
        self.assertEqual(result["excluded_currencies"], ["USD"])
        self.assertEqual(result["days"][-2]["assets"], "700")
        self.assertEqual(result["days"][-2]["fx_out"], "300")
        self.assertEqual(result["days"][-2]["net_external_flow"], "0")
        profile = copy.deepcopy(profile); profile["records"][-1]["voided"] = True
        self.assertEqual(history.build(profile, {}, now=self.now)["days"][-1]["assets"], "1000")

    def test_bounds_empty_today_only_and_no_db_creation(self):
        result = history.read(path=self.path, market_path=self.market, now=self.now)
        self.assertEqual(result["status"], "empty_ledger")
        self.assertFalse(os.path.exists(self.path)); self.assertFalse(os.path.exists(self.market))
        profile = self.add("deposit", day="2020-01-01", amount="0.000001")
        result = history.build(profile, {}, now=self.now)
        self.assertEqual(result["day_count"], 90)
        self.assertEqual(result["days"][0]["assets"], "0.000001")
        profile["records"][0]["date"] = "2026-10-28"
        self.assertEqual(history.build(profile, {}, now=self.now)["status"], "no_completed_days")

    def test_sqlite_snapshot_read_and_revision_conflict(self):
        self.add("deposit", amount="1000")
        self.add("buy", symbol="2330.TW", quantity="1", price="100")
        source = self.source()
        market_store.save_snapshot("2330.TW", "3mo", "1d", source["payload"], path=self.market, observed_at=self.now.isoformat())
        result = history.read(path=self.path, market_path=self.market, now=self.now)
        self.assertEqual(result["days"][0]["assets"], "1000")
        self.assertEqual(result["sources"][0]["snapshot_id"], 1)
        original = ledger.profile(path=self.path)
        with mock.patch.object(ledger, "profile", side_effect=[original, {**original, "revision": "changed"}]):
            with self.assertRaises(ledger.Conflict):
                history.read(path=self.path, market_path=self.market, now=self.now)

    def test_zero_close_is_missing_not_zero_asset_and_bad_symbol_does_not_abort_others(self):
        self.add("deposit", amount="1000")
        self.add("buy", symbol="2330.TW", quantity="1", price="100")
        profile = self.add("buy", symbol="2317.TW", quantity="1", price="100")
        source = self.source(); source["payload"]["chart"]["result"][0]["indicators"]["quote"][0]["close"][0] = 0
        result = history.build(profile, {"2330.TW": source}, now=self.now)
        self.assertIsNone(result["days"][0]["assets"])
        self.assertEqual(result["days"][0]["known_market_value"], "0")
        self.assertEqual(result["days"][-1]["known_market_value"], "120")
        self.assertEqual(result["symbol_statuses"]["2317.TW"], "source_missing")

    def test_taipei_day_boundary_and_today_exclusion(self):
        profile = self.add("deposit", day="2026-10-27", amount="1")
        before = datetime(2026, 10, 27, 15, 59, tzinfo=timezone.utc)
        after = datetime(2026, 10, 27, 16, 0, tzinfo=timezone.utc)
        self.assertEqual(history.build(profile, {}, now=before)["day_count"], 0)
        self.assertEqual(history.build(profile, {}, now=after)["days"][0]["date"], "2026-10-27")

    def test_duplicate_local_day_or_bar_after_fetch_is_invalid(self):
        self.add("deposit", amount="1000")
        profile = self.add("buy", symbol="2330.TW", quantity="1", price="100")
        source = self.source()
        source["payload"]["chart"]["result"][0]["timestamp"][1] = source["payload"]["chart"]["result"][0]["timestamp"][0]+60
        self.assertEqual(history.build(profile, {"2330.TW": source}, now=self.now)["symbol_statuses"]["2330.TW"], "source_invalid")
        source = self.source(); source["checked_at"] = "2026-10-26T00:00:00+00:00"
        self.assertEqual(history.build(profile, {"2330.TW": source}, now=self.now)["symbol_statuses"]["2330.TW"], "source_invalid")

    def test_historical_symbol_limit_includes_sold_positions_and_does_not_claim_complete_assets(self):
        self.add("opening_cash", amount="0")
        for index in range(41):
            profile = self.add("opening_position", symbol=f"{index:04d}.TW", quantity="1", amount="0")
        result = history.build(profile, {}, now=self.now)
        self.assertEqual(result["symbol_statuses"]["0040.TW"], "symbol_limit")
        self.assertEqual(len(result["days"][0]["missing"]), 41)
        self.assertIsNone(result["days"][0]["assets"])

    def official(self):
        return {"stat": "OK", "date": "20261001", "title": "115年10月 2330 台積電 各日成交資訊",
                "fields": ["日期", "收盤價", "註記"], "data": [["115/10/23", "100.00", ""], ["115/10/26", "111.00", ""], ["115/10/27", "120.00", ""]]}

    def test_official_crosscheck_preserves_mismatch_gaps_and_counts_dates_without_changing_book(self):
        self.add("opening_cash", amount="10")
        profile = self.add("opening_position", symbol="2330.TW", quantity="2", amount="0")
        source = self.source()
        market_store.save_snapshot("2330.TW", "3mo", "1d", source["payload"], path=self.market, observed_at=self.now.isoformat())
        official_price_store.save_snapshot("2330.TW", "2026-10", self.official(), path=self.market, now=self.now)
        result = history.read(path=self.path, market_path=self.market, now=self.now)
        dates = {d["date"]: d for d in result["days"]}
        self.assertEqual(dates["2026-10-23"]["assets"], "210")
        self.assertIsNone(dates["2026-10-26"]["assets"])
        self.assertEqual(dates["2026-10-26"]["missing"][0]["reason"], "official_close_mismatch")
        self.assertEqual(dates["2026-10-26"]["price_checks"][0]["official_close"], "111.00")
        self.assertEqual(result["price_crosscheck"]["counts"]["matched_published_precision"], 2)
        self.assertEqual(ledger.profile(path=self.path)["revision"], profile["revision"])

    def test_official_annotation_blocks_entire_symbol_and_missing_days_are_not_confirmed(self):
        self.add("opening_cash", amount="0")
        profile = self.add("opening_position", symbol="2330.TW", quantity="1", amount="0")
        payload = self.official(); payload["data"][0][-1] = "**"
        saved = official_price_store.save_snapshot("2330.TW", "2026-10", payload, path=self.market, now=self.now)
        result = history.build(profile, {"2330.TW": self.source()}, now=self.now, official={("2330.TW", "2026-10"): saved})
        self.assertEqual(result["priced_day_count"], 0)
        self.assertEqual(result["price_crosscheck"]["annotations"][0]["annotation"], "**")
        self.assertEqual(result["days"][-1]["missing"][0]["reason"], "official_action_annotation")
        payload["data"] = [payload["data"][-1]]
        saved = official_price_store.save_snapshot("2330.TW", "2026-10", payload, path=self.market, now=self.now)
        result = history.build(profile, {"2330.TW": self.source()}, now=self.now, official={("2330.TW", "2026-10"): saved})
        self.assertEqual(result["days"][0]["missing"][0]["reason"], "official_close_missing")
        self.assertEqual(result["priced_day_count"], 1)


if __name__ == "__main__":
    unittest.main()
