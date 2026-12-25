import csv
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from scripts import announcement_store as store


def payload(title="公告測試", description="公開說明", code="2330", clock="70003"):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(store.FIELDS)
    writer.writerow(["1151023", "1151022", clock, code, "測試公司", title, "第51款", "1151021", description])
    return output.getvalue()


class AnnouncementStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "research.sqlite3")

    def test_multiline_csv_and_distinct_dates_and_capped_public_excerpt(self):
        store.save_snapshot("TWSE", "\ufeff" + payload(description="第一行,引號\"\n" + "公" * 350), path=self.path, observed_at="2026-10-23T01:00:00+00:00")
        result = store.profile("2330.TW", path=self.path)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["source"]["source_reported_date"], "2026-10-23")
        item = result["items"][0]
        self.assertEqual(item["statement_at"], "2026-10-22T07:00:03+08:00")
        self.assertEqual(item["fact_date"], "2026-10-21")
        self.assertEqual(len(item["excerpt"]), 300)
        self.assertTrue(item["excerpt_truncated"])
        self.assertNotIn("description", item)
        self.assertFalse(result["backtest_eligible"])

    def test_versions_preserve_corrected_text_and_source_revert(self):
        a = store.save_snapshot("TWSE", payload(), path=self.path, observed_at="2026-10-23T01:00:00+00:00")
        b = store.save_snapshot("TWSE", payload(description="更正說明"), path=self.path, observed_at="2026-10-23T02:00:00+00:00")
        self.assertNotEqual(a["snapshot_id"], b["snapshot_id"])
        self.assertEqual(store.profile("2330.TW", path=self.path)["items"][0]["excerpt"], "更正說明")
        a2 = store.save_snapshot("TWSE", payload(), path=self.path, observed_at="2026-10-23T03:00:00+00:00")
        self.assertEqual(a["snapshot_id"], a2["snapshot_id"])
        self.assertFalse(a2["changed"])
        result = store.profile("2330.TW", path=self.path)
        self.assertEqual(result["items"][0]["excerpt"], "公開說明")
        self.assertEqual(result["source"]["fetched_at"], "2026-10-23T01:00:00+00:00")
        self.assertEqual(result["source"]["last_checked_at"], "2026-10-23T03:00:00+00:00")
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM announcement_snapshots").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM announcement_rows").fetchone()[0], 2)

    def test_one_source_failure_preserves_cache_and_does_not_block_other_market(self):
        store.save_snapshot("TWSE", payload(), path=self.path)
        def fetch(url):
            if url == store.SOURCES["TWSE"]:
                raise RuntimeError("secret-not-for-client")
            return payload(code="6488")
        updated = store.request_update(path=self.path, fetch=fetch)
        self.assertEqual(updated["status"], "partial_or_failed")
        self.assertEqual(updated["markets"]["TPEx"]["status"], "success")
        self.assertNotIn("secret", str(updated))
        self.assertEqual(store.profile("2330.TW", path=self.path)["status"], "cached_after_failure")
        self.assertEqual(store.profile("6488.TWO", path=self.path)["total"], 1)
        self.assertEqual(store.profile("6488.TW", path=self.path)["total"], 0)

    def test_invalid_schema_empty_or_bad_date_does_not_replace_snapshot(self):
        store.save_snapshot("TWSE", payload(), path=self.path)
        for bad in ("<html>blocked</html>", ",".join(store.FIELDS), payload(clock="250000"),
                    payload().replace("1151023", "1150230"), payload(code="bad!")):
            with self.subTest(bad=bad[:60]):
                result = store.request_update(path=self.path, markets=["TWSE"], fetch=lambda _: bad)
                self.assertEqual(result["markets"]["TWSE"]["status"], "failed")
                self.assertEqual(store.profile("2330.TW", path=self.path)["total"], 1)

    def test_profile_is_read_only_network_free_missing_no_message_is_not_no_news(self):
        with mock.patch.object(store, "_download", side_effect=AssertionError("must not fetch")):
            result = store.profile("2330.TW", path=self.path)
            self.assertEqual(result["status"], "missing")
            self.assertFalse(os.path.exists(self.path))
            store.save_snapshot("TWSE", payload(), path=self.path)
            before = Path(self.path).read_bytes()
            result = store.profile("9999.TW", path=self.path)
            self.assertEqual(result["status"], "available")
            self.assertEqual(result["total"], 0)
            self.assertEqual(before, Path(self.path).read_bytes())
            self.assertIn("不代表沒有消息", result["note"])

    def test_validation_and_limit_do_not_accept_unsafe_symbols(self):
        for symbol in ("2330", "AAPL", "2330.TW'", None, "<script>.TW"):
            with self.assertRaises(ValueError):
                store.profile(symbol, path=self.path)
        for limit in (0, 51, True, "10"):
            with self.assertRaises(ValueError):
                store.profile("2330.TW", path=self.path, limit=limit)
        with self.assertRaises(ValueError):
            store.request_update(path=self.path, markets=["other"], fetch=lambda _: payload())


if __name__ == "__main__":
    unittest.main()
