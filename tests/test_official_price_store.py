import copy
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

from scripts import official_price_store as store


class OfficialPriceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 31, 4, tzinfo=timezone.utc)
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "public.sqlite3")

    def payload(self):
        return {"stat": "OK", "date": "20261001", "title": "115年10月 2330 台積電 各日成交資訊",
                "fields": ["日期", "成交股數", "收盤價", "註記"],
                "data": [["115/10/29", "1,000", "2,415.00", ""], ["115/10/30", "2,000", "2,370.00", ""]]}

    def save(self, payload=None, **kwargs):
        return store.save_snapshot("2330.TW", "2026-10", payload or self.payload(), path=self.path, now=kwargs.get("now", self.now))

    def test_schema_names_grouped_decimal_and_missing_close_are_explicit(self):
        payload = self.payload(); payload["data"][1][2] = "--"
        result = store.normalize("2330.TW", "2026-10", payload, now=self.now)
        self.assertEqual(result[0]["close"], "2415.00")
        self.assertIsNone(result[1]["close"])
        # The column names, not numeric offsets, define values.
        payload["fields"] = list(reversed(payload["fields"]))
        payload["data"] = [list(reversed(r)) for r in payload["data"]]
        self.assertEqual(store.normalize("2330.TW", "2026-10", payload, now=self.now), result)

    def test_invalid_key_or_no_consent_never_calls_fetch_or_creates_db(self):
        fetch = mock.Mock()
        for symbol, month, consent in [("3680.TWO", "2026-10", True), ("00757.TW", "2026-10", True), ("https://evil.test", "2026-10", True),
                                      ("2330.TW", "2026-13", True), ("2330.TW", "2026-11", True), ("2330.TW", "2009-12", True), ("2330.TW", "2026-10", False)]:
            with self.assertRaises(ValueError):
                store.refresh(symbol, month, consent, fetch, path=self.path, now=self.now)
        fetch.assert_not_called(); self.assertFalse(os.path.exists(self.path))

    def test_bad_symbol_month_fields_dates_prices_and_note_do_not_persist(self):
        variants = []
        for field, value in [("stat", "no data"), ("date", "20260901"), ("title", "115年10月 2317 鴻海 各日成交資訊"), ("data", []), ("total", 3), ("total", True)]:
            payload = self.payload(); payload[field] = value; variants.append(payload)
        payload = self.payload(); payload["fields"][-1] = "unknown"; variants.append(payload)
        for value in ["0", "-1", "NaN", "2,37.00", "100.001", True]:
            payload = self.payload(); payload["data"][0][2] = value; variants.append(payload)
        for value in ["115/09/29", "115/10/32", "2026/10/29"]:
            payload = self.payload(); payload["data"][0][0] = value; variants.append(payload)
        payload = self.payload(); payload["data"][1][0] = payload["data"][0][0]; variants.append(payload)
        payload = self.payload(); payload["data"][0][-1] = "x"*41; variants.append(payload)
        for payload in variants:
            with self.subTest(payload=payload), self.assertRaises(ValueError): self.save(payload)
        self.assertFalse(os.path.exists(self.path))

    def test_immutable_versions_recheck_duplicate_and_failed_refresh_preserves_prior(self):
        one = self.save(now=self.now.astimezone(timezone(timedelta(hours=8))))
        self.assertEqual(one["fetched_at"], self.now.isoformat())
        duplicate = self.save(now=self.now+timedelta(seconds=60))
        self.assertEqual(one["snapshot_id"], duplicate["snapshot_id"])
        changed = self.payload(); changed["data"][0][2] = "2,416.00"
        two = self.save(changed, now=self.now+timedelta(seconds=120))
        self.assertNotEqual(one["snapshot_id"], two["snapshot_id"])
        with self.assertRaises(ValueError):
            store.refresh("2330.TW", "2026-10", True, lambda url: {"stat": "no data"}, path=self.path, now=self.now+timedelta(seconds=200))
        self.assertEqual(store.read("2330.TW", "2026-10", path=self.path, now=self.now+timedelta(seconds=200))["snapshot_id"], two["snapshot_id"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM twse_price_snapshots").fetchone()[0], 2)

    def test_refresh_fetch_url_is_public_only_and_recent_cache_does_not_refetch(self):
        fetch = mock.Mock(return_value=self.payload())
        result = store.refresh("2330.TW", "2026-10", True, fetch, path=self.path, now=self.now)
        self.assertEqual(result["refresh_status"], "updated")
        self.assertEqual(fetch.call_args.args, ("https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date=20261001&stockNo=2330",))
        cached = store.refresh("2330.TW", "2026-10", True, fetch, path=self.path, now=self.now+timedelta(seconds=30))
        self.assertEqual(cached["refresh_status"], "recent_cache"); self.assertEqual(fetch.call_count, 1)

    def test_readonly_missing_source_does_not_create_and_corruption_is_explicit(self):
        self.assertEqual(store.read("2330.TW", "2026-10", path=self.path, now=self.now)["status"], "not_loaded")
        self.assertFalse(os.path.exists(self.path))
        self.save()
        with closing(sqlite3.connect(self.path)) as db, db: db.execute("UPDATE twse_price_snapshots SET payload_json='{}'")
        self.assertEqual(store.read("2330.TW", "2026-10", path=self.path, now=self.now)["status"], "invalid_saved_source")

    def test_source_url_and_fetch_time_future_or_naive_are_invalid(self):
        self.save()
        for value in ["2026-11-01T00:00:00+00:00", "2026-10-31T12:00:00"]:
            with closing(sqlite3.connect(self.path)) as db, db: db.execute("UPDATE twse_price_snapshots SET checked_at=?", (value,))
            self.assertEqual(store.read("2330.TW", "2026-10", path=self.path, now=self.now)["status"], "invalid_saved_source")
        with self.assertRaises(ValueError): self.save(now=datetime(2026, 10, 29, tzinfo=timezone.utc))

    def test_comparison_uses_published_precision_without_silently_repairing_mismatch(self):
        source = self.save(); snapshots = {("2330.TW", "2026-10"): source}
        before = copy.deepcopy(snapshots)
        price, check = store.compare_close("2330.TW", "2026-10-30", Decimal("2370.000001"), snapshots, set())
        self.assertEqual(price, Decimal("2370.00")); self.assertEqual(check["status"], "matched_published_precision")
        price, check = store.compare_close("2330.TW", "2026-10-30", Decimal("2371"), snapshots, set())
        self.assertIsNone(price); self.assertEqual(check["status"], "official_close_mismatch")
        for day, price_in, flagged, status in [("2026-10-28", Decimal("1"), set(), "official_close_missing"),
                                              ("2026-10-30", None, set(), "yahoo_unavailable"),
                                              ("2026-10-30", Decimal("2370"), {"2330.TW"}, "official_action_annotation")]:
            price, check = store.compare_close("2330.TW", day, price_in, snapshots, flagged)
            self.assertIsNone(price); self.assertEqual(check["status"], status)
        self.assertEqual(snapshots, before)
        self.assertEqual(store.compare_close("3680.TWO", "2026-10-30", Decimal("1"), snapshots, set())[0], Decimal("1"))


if __name__ == "__main__": unittest.main()
