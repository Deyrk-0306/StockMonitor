import os
import tempfile
import unittest
import urllib.error
from contextlib import closing
from datetime import datetime, timezone
from unittest import mock

from scripts import war_room


def rss(title="2330 公司消息", link="https://www.cna.com.tw/news/afe/202610230001.aspx"):
    return ('<rss><channel><item><title>'+title+'</title><link>'+link+'</link><pubDate>Fri, 23 Oct 2026 12:00:00 +0800</pubDate></item></channel></rss>').encode()


class WarRoomTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "feeds.sqlite3")

    def test_parser_keeps_titles_not_article_text_and_checks_links(self):
        row = war_room.parse_feed("cna", rss())[0]
        self.assertEqual(row["title"], "2330 公司消息")
        self.assertEqual(row["published_at"], "2026-10-23T04:00:00+00:00")
        self.assertNotIn("description", row)
        for link in ["javascript:alert(1)", "https://evil.test/a", "https://user@www.cna.com.tw/a", "https://www.cna.com.tw:444/a"]:
            with self.assertRaises(ValueError):
                war_room.parse_feed("cna", rss(link=link))
        with self.assertRaises(ValueError):
            war_room.parse_feed("cna", b'<!DOCTYPE rss [<!ENTITY x "secret">]><rss/>')

    def test_atom_has_no_comments_or_sentiment_claim(self):
        raw = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>[News] 0050</title><link href="https://www.ptt.cc/bbs/Stock/M.123.A.ABC.html"/><published>2026-10-23T12:00:00+08:00</published><content>private full article</content></entry></feed>'
        row = war_room.parse_feed("ptt", raw)[0]
        self.assertEqual(row["kind"], "social")
        self.assertNotIn("content", row)
        self.assertIsNone(war_room.safe_link("ptt", "https://www.ptt.cc/bbs/Other/M.123.A.ABC.html"))

    def test_failed_refresh_preserves_original_source_time(self):
        war_room.refresh(sources=["cna"], path=self.path, fetch=lambda _: rss())
        first = war_room.profile([], path=self.path)
        def deny(_):
            raise urllib.error.HTTPError("url", 403, "no", {}, None)
        result = war_room.refresh(sources=["cna"], path=self.path, fetch=deny)
        self.assertEqual(result["sources"]["cna"]["status"], "access_denied")
        second = war_room.profile([], path=self.path)
        self.assertEqual(first["items"][0]["fetched_at"], second["items"][0]["fetched_at"])
        self.assertEqual(second["items"][0]["source_status"], "cached_after_failure")

    def test_local_code_boundary_unknown_dates_and_empty_reader(self):
        empty = war_room.profile([], path=self.path)
        self.assertEqual(empty["items"], [])
        self.assertFalse(os.path.exists(self.path))
        war_room.refresh(sources=["cna"], path=self.path, fetch=lambda _: rss("12330 2330 公司消息"))
        with mock.patch.object(war_room.research_store, "list_universe", return_value={"items": []}), mock.patch.object(war_room.announcement_store, "profile", return_value={"items": [], "status": "missing", "source": {"market": "TWSE", "dataset_url": "https://data.gov.tw/dataset/18415"}}):
            data = war_room.profile(["2330.TW", "3300.TW"], path=self.path, now=datetime(2026,10,23,5,tzinfo=timezone.utc))
        self.assertEqual(data["items"][0]["related_symbols"], ["2330.TW"])
        self.assertEqual(data["counts"]["news"], 1)
        self.assertEqual(data["mentions"][1]["count_24h"], 0)
        self.assertIn("不是全市場熱度", data["note"])

    def test_refresh_only_fixed_urls_and_invalid_input_never_fetches(self):
        for value in [[], ["evil"], [{}], "cna", [True]]:
            with mock.patch.object(war_room, "_download") as fetch:
                with self.assertRaises(ValueError):
                    war_room.refresh(sources=value, path=self.path)
                fetch.assert_not_called()
        for symbols in [["../secret"], ["AAPL"], [None], "2330.TW", ["2330.TW"]*41]:
            with self.assertRaises(ValueError):
                war_room.profile(symbols, path=self.path)

    def test_reading_prompts_derive_locally_without_changing_raw_snapshot(self):
        war_room.refresh(sources=["cna"], path=self.path, fetch=lambda _: rss("公司否認傳出預期營收成長10%"))
        with mock.patch.object(war_room, "_download", side_effect=AssertionError("no network")):
            first = war_room.profile([], path=self.path)
            second = war_room.profile([], path=self.path)
        item = first["items"][0]
        self.assertEqual(item["reading_guide"]["fact_status"], "not_verified")
        self.assertEqual(item["reading_guide"], second["items"][0]["reading_guide"])
        self.assertEqual(first["counts"], second["counts"])
        import sqlite3
        import json
        with closing(sqlite3.connect(self.path)) as db:
            raw = json.loads(db.execute("SELECT items_json FROM war_feed_snapshots").fetchone()[0])
        self.assertNotIn("reading_guide", raw[0])
        self.assertEqual(raw[0]["title"], item["title"])

    def test_empty_malformed_and_unknown_dates_not_invented(self):
        for payload in [b"<html/>", b"<rss><channel/></rss>", b"broken"]:
            with self.assertRaises(Exception):
                war_room.parse_feed("cna", payload)
        row = war_room.parse_feed("cna", rss().replace(b"Fri, 23 Oct 2026 12:00:00 +0800", b"unknown"))[0]
        self.assertIsNone(row["published_at"])
