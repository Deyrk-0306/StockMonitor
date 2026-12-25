"""HTTP-level contracts for the additive research workbench endpoints."""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from scripts import api_server


class WorkbenchApiTests(unittest.TestCase):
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

    def request(self, path, *, method="GET", body=None, origin=None):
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
            return response.status if hasattr(response, "status") else response.code, response.headers, json.loads(raw) if raw else None

    def test_codex_preview_and_consent_boundary(self):
        with mock.patch.object(api_server.codex_support,"preview",return_value={"ready":True}) as preview:
            self.assertEqual(self.request("/api/research/codex/preview",method="POST",body={"symbol":"2330.TW","task":"overview"})[0],200)
            preview.assert_called_once_with("2330.TW","overview")
        with mock.patch.object(api_server.codex_support,"run",return_value={"answer":"public"}) as run:
            for extra in [{"holdings":[1]},{"messages":["private"]},{"prompt":"private"},{"packet":{"cost":1}}]:
                body={"symbol":"2330.TW","task":"overview","packet_id":"a"*64,"consent":True,**extra}
                self.assertEqual(self.request("/api/research/codex/summary",method="POST",body=body)[0],400)
            run.assert_not_called()
        with mock.patch.object(api_server.codex_support,"run",side_effect=api_server.codex_support.BridgeError("unavailable")):
            self.assertEqual(self.request("/api/research/codex/summary",method="POST",body={"symbol":"2330.TW","task":"news","packet_id":"a"*64,"consent":True})[0],503)
        self.assertEqual(self.request("/api/research/codex/summary")[0],405)

    def test_war_room_local_read_and_refresh_validate_privacy_boundary(self):
        with mock.patch.object(api_server.war_room, "profile", return_value={"items": []}) as read:
            status, _, payload = self.request("/api/research/war-room?symbols=2330.TW,0050.TW")
            self.assertEqual(status, 200)
            read.assert_called_once_with(["2330.TW", "0050.TW"])
        for query in ["?symbols=../secret", "?symbols=AAPL", "?cost=100"]:
            status, _, _ = self.request("/api/research/war-room" + query)
            self.assertEqual(status, 400)
        with mock.patch.object(api_server.war_room, "refresh", return_value={"status":"success"}) as refresh:
            status, _, _ = self.request("/api/research/war-room/refresh", method="POST", body={"sources":["cna"]})
            self.assertEqual(status, 200)
            refresh.assert_called_once_with(sources=["cna"])
        with mock.patch.object(api_server.war_room, "refresh") as refresh:
            status, _, _ = self.request("/api/research/war-room/refresh", method="POST", body={"holdings":[{"cost":100}]})
            self.assertEqual(status, 400)
            refresh.assert_not_called()
        self.assertEqual(self.request("/api/research/war-room/refresh")[0], 405)

    def test_institutional_profile_calls_local_reader_and_validates(self):
        fixture = {"symbol": "2330.TW", "ready": False, "status": "snapshot_missing"}
        with mock.patch.object(api_server.institutional_store, "profile", return_value=fixture) as reader:
            status, _, payload = self.request("/api/research/institutional?symbol=2330.TW")
            self.assertEqual(status, 200)
            self.assertEqual(payload, fixture)
            reader.assert_called_once_with("2330.TW")
        for query in ["", "?symbol=../secret", "?symbol=AAPL"]:
            status, _, payload = self.request("/api/research/institutional" + query)
            self.assertEqual(status, 400)
            self.assertIn("error", payload)
        with mock.patch.object(api_server.institutional_store, "profile", side_effect=sqlite3.DatabaseError("private path")):
            status, _, payload = self.request("/api/research/institutional?symbol=2330.TW")
            self.assertEqual(status, 503)
            self.assertNotIn("private", json.dumps(payload))

    def test_institutional_update_calls_and_validation(self):
        with mock.patch.object(api_server.institutional_store, "update_market", return_value={"ok": True, "record_count": 3}) as updater:
            status, _, payload = self.request("/api/research/institutional/update", method="POST", body={"market": "TWSE", "requested_date": "2026-10-22"})
            self.assertEqual(status, 200)
            self.assertEqual(payload["record_count"], 3)
            updater.assert_called_once_with("TWSE", requested_date="2026-10-22")
        for body in [{}, {"market": "US"}, {"market": []}, {"market": "TWSE", "requested_date": "bad"}, {"market": "TPEx", "requested_date": "2026-10-22"}]:
            with self.subTest(body=body):
                status, _, _ = self.request("/api/research/institutional/update", method="POST", body=body)
                self.assertEqual(status, 400)

    def test_source_failure_keeps_saved_profile_and_returns_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "public.sqlite3")
            store = api_server.institutional_store
            fixture = {"stat": "OK", "date": "20261022", "hints": "單位：股", "fields": ["證券代號", "證券名稱", *store.TWSE_FIELDS.values()], "data": [["2330", "測試公司", "-100", "0", "20", "--", "-80"]]}
            store.save_snapshot("TWSE", fixture, path=path)
            with mock.patch.object(api_server.research_store, "DB_PATH", path), mock.patch("requests.get", side_effect=TimeoutError("sensitive provider details")):
                before = self.request("/api/research/institutional?symbol=2330.TW")[2]
                status, _, failure = self.request("/api/research/institutional/update", method="POST", body={"market": "TWSE", "requested_date": "2026-10-22"})
                self.assertEqual(status, 503)
                self.assertFalse(failure["ok"])
                self.assertNotIn("sensitive", json.dumps(failure))
                after = self.request("/api/research/institutional?symbol=2330.TW")[2]
                self.assertEqual(before, after)
                self.assertEqual(after["current"]["values"]["foreign_ex_dealers"], -100)
                self.assertIsNone(after["current"]["values"]["dealer"])

    def test_risk_is_local_and_does_not_silently_drop_unknown_valuation(self):
        rows = [{"symbol": "2330.TW", "quantity": 100, "price": 1000, "currency": "TWD", "industry": "半導體"}, {"symbol": "AAPL", "quantity": 10, "price": 200, "currency": "USD", "industry": "科技"}]
        with mock.patch("requests.sessions.Session.request", side_effect=AssertionError("risk must not fetch")) as network:
            status, _, result = self.request("/api/research/portfolio-risk", method="POST", body={"holdings": rows, "fx_rates": {"USD": 32}})
            self.assertEqual(status, 200)
            self.assertEqual(result["status"], "available")
            self.assertEqual(result["total_market_value_twd"], 164000)
            self.assertEqual(result["history"][0]["status"], "missing")
            status, _, result = self.request("/api/research/portfolio-risk", method="POST", body={"holdings": rows})
            self.assertEqual(status, 200)
            self.assertEqual(result["status"], "incomplete")
            self.assertIsNone(result["total_market_value_twd"])
            self.assertTrue(all(row["weight_pct"] is None for row in result["positions"]))
            network.assert_not_called()

    def test_risk_arguments_forwarded_and_invalid_payloads_rejected(self):
        body = {"holdings": [], "fx_rates": {"USD": 32}, "histories": {}, "min_returns": 25}
        with mock.patch.object(api_server.portfolio_risk, "build_portfolio_risk", return_value={"status": "empty"}) as compute:
            self.assertEqual(self.request("/api/research/portfolio-risk", method="POST", body=body)[0], 200)
            compute.assert_called_once_with([], fx_rates={"USD": 32}, histories={}, min_returns=25)
        for body in [{}, {"holdings": {}}, {"holdings": [], "min_returns": True}, {"holdings": [], "min_returns": 0}, {"holdings": [], "fx_rates": []}, {"holdings": [], "histories": []}]:
            with self.subTest(body=body):
                self.assertEqual(self.request("/api/research/portfolio-risk", method="POST", body=body)[0], 400)

    def test_risk_industry_enrichment_is_exact_local_and_best_effort(self):
        holdings = [{"symbol": "2330.TW", "quantity": 1, "price": 1000, "currency": "TWD"}, {"symbol": "AAPL", "quantity": 1, "price": 200, "currency": "USD"}]
        matches = {"items": [{"symbol": "2330.TWO", "market": "TPEx", "sector_code": "99"}, {"symbol": "2330.TW", "market": "TWSE", "sector_code": "24"}]}
        with mock.patch.object(api_server.research_store, "list_universe", return_value=matches) as lookup, mock.patch("requests.sessions.Session.request", side_effect=AssertionError("must not fetch")) as network:
            status, _, result = self.request("/api/research/portfolio-risk", method="POST", body={"holdings": holdings, "fx_rates": {"USD": 32}})
            self.assertEqual(status, 200)
            positions = {row["symbol"]: row for row in result["positions"]}
            self.assertEqual(positions["2330.TW"]["industry"], "TWSE 產業代碼 24")
            self.assertIsNone(positions["AAPL"]["industry"])
            lookup.assert_called_once_with(query="2330.TW", limit=100)
            network.assert_not_called()
        for response in [{"items": [{"symbol": "2330.TWO", "market": "TPEx", "sector_code": "99"}]}, sqlite3.DatabaseError("missing local table")]:
            kwargs = {"side_effect": response} if isinstance(response, Exception) else {"return_value": response}
            with mock.patch.object(api_server.research_store, "list_universe", **kwargs):
                status, _, result = self.request("/api/research/portfolio-risk", method="POST", body={"holdings": holdings, "fx_rates": {"USD": 32}})
                self.assertEqual(status, 200)
                self.assertTrue(all(row["industry"] is None for row in result["positions"]))

    def test_announcements_profile_and_missing_inputs(self):
        fixture = {"symbol": "2330.TW", "status": "available", "items": [], "total": 0}
        with mock.patch.object(api_server.announcement_store, "profile", return_value=fixture) as reader:
            status, _, payload = self.request("/api/research/announcements?symbol=2330.TW")
            self.assertEqual(status, 200)
            self.assertEqual(payload, fixture)
            reader.assert_called_once_with("2330.TW")
        for query in ["", "?symbol=AAPL", "?symbol=../secret"]:
            self.assertEqual(self.request("/api/research/announcements" + query)[0], 400)
        with mock.patch.object(api_server.announcement_store, "profile", side_effect=sqlite3.DatabaseError("sensitive path")):
            status, _, payload = self.request("/api/research/announcements?symbol=2330.TW")
            self.assertEqual(status, 503)
            self.assertNotIn("sensitive", json.dumps(payload))

    def test_announcements_update_calls_status_and_validation(self):
        for body, expected in [({}, None), ({"markets": ["TWSE"]}, ["TWSE"])]:
            with mock.patch.object(api_server.announcement_store, "request_update", return_value={"status": "success", "markets": {}}) as updater:
                self.assertEqual(self.request("/api/research/announcements/update", method="POST", body=body)[0], 200)
                updater.assert_called_once_with(markets=expected)
        with mock.patch.object(api_server.announcement_store, "request_update", return_value={"status": "partial_or_failed", "markets": {}}):
            self.assertEqual(self.request("/api/research/announcements/update", method="POST", body={})[0], 503)
        # A malformed market collection must not initiate external source requests.
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(api_server.research_store, "DB_PATH", os.path.join(directory, "isolated.sqlite3")), mock.patch.object(api_server.announcement_store, "_download", side_effect=AssertionError("invalid request must not fetch")) as download:
            for body in [{"unknown": 1}, {"markets": []}, {"markets": "TWSE"}, {"markets": ["US"]}, {"markets": {"TWSE": True}}]:
                with self.subTest(body=body):
                    self.assertEqual(self.request("/api/research/announcements/update", method="POST", body=body)[0], 400)
            download.assert_not_called()

    def test_announcements_failure_preserves_rows_and_marks_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "public.sqlite3")
            store = api_server.announcement_store
            text = ",".join(store.FIELDS) + "\n1151022,1151022,134500,2330,測試公司,董事會公告,第1款,1151022,公開說明\n"
            store.save_snapshot("TWSE", text, path=path)
            with mock.patch.object(api_server.research_store, "DB_PATH", path), mock.patch.object(store, "_download", side_effect=TimeoutError("private details")):
                before = self.request("/api/research/announcements?symbol=2330.TW")[2]
                status, _, result = self.request("/api/research/announcements/update", method="POST", body={"markets": ["TWSE"]})
                self.assertEqual(status, 503)
                self.assertNotIn("private", json.dumps(result))
                after = self.request("/api/research/announcements?symbol=2330.TW")[2]
                self.assertEqual(after["items"], before["items"])
                self.assertEqual(after["source"]["snapshot_id"], before["source"]["snapshot_id"])
                self.assertEqual(after["status"], "cached_after_failure")
                self.assertEqual(after["last_attempt"]["status"], "failed")

    def test_readiness_is_local_and_never_claims_performance(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch("requests.sessions.Session.request", side_effect=AssertionError("readiness must not fetch")) as network:
            with mock.patch.object(api_server.research_store, "DB_PATH", os.path.join(directory, "absent.sqlite3")):
                status, _, result = self.request("/api/research/backtest-readiness")
                self.assertEqual(status, 200)
                self.assertFalse(result["backtest_eligible"])
                self.assertNotIn("cagr", result)
            network.assert_not_called()
        with mock.patch.object(api_server.backtest_readiness, "build_report", side_effect=OSError("sensitive path")):
            status, _, payload = self.request("/api/research/backtest-readiness")
            self.assertEqual(status, 503)
            self.assertNotIn("sensitive", json.dumps(payload))

    def test_methods_and_foreign_origins(self):
        mutations = ["/api/research/institutional/update", "/api/research/portfolio-risk", "/api/research/announcements/update"]
        for path in mutations:
            status, headers, _ = self.request(path)
            self.assertEqual(status, 405)
            self.assertEqual(headers["Allow"], "POST")
            self.assertEqual(self.request(path, method="POST", body={}, origin="https://evil.example")[0], 403)
            self.assertEqual(self.request(path, method="POST")[0], 400)
            self.assertEqual(self.request(path, method="POST", body=[])[0], 400)
        for path in ["/api/research/institutional?symbol=2330.TW", "/api/research/backtest-readiness", "/api/research/announcements?symbol=2330.TW"]:
            self.assertEqual(self.request(path, origin="https://evil.example")[0], 403)
            self.assertEqual(self.request(path.split("?")[0], method="POST", body={})[0], 404)


if __name__ == "__main__":
    unittest.main()
