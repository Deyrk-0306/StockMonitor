import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from unittest import mock


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from scripts import api_server  # noqa: E402


class ApiServerUnitTests(unittest.TestCase):
    def test_symbol_validation(self):
        self.assertTrue(api_server._valid_symbol("2330.TW"))
        self.assertTrue(api_server._valid_symbol("^GSPC"))
        self.assertFalse(api_server._valid_symbol("../secret"))
        self.assertFalse(api_server._valid_symbol("AAPL?x=1"))

    def test_static_path_stays_inside_project(self):
        index_path = api_server._safe_static_path("/index.html")
        self.assertEqual(index_path, os.path.join(PROJECT_ROOT, "index.html"))
        self.assertEqual(api_server._safe_static_path("/"), index_path)
        self.assertIsNone(api_server._safe_static_path("/data.json"))
        self.assertIsNone(api_server._safe_static_path("/_backups/data.json"))
        self.assertIsNone(api_server._safe_static_path("/../README.md"))
        self.assertIsNone(api_server._safe_static_path("/%2e%2e/README.md"))
        self.assertIsNone(api_server._safe_static_path("/..\\README.md"))


class ApiServerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = api_server.LocalThreadingHTTPServer(
            ("127.0.0.1", 0), api_server.QuoteAPIHandler
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base_url = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def request(self, path, *, method="GET", body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request_headers = dict(headers or {})
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def test_health_and_static_dashboard(self):
        status, headers, body = self.request("/api/health")
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["app"], "StockMonitor")
        self.assertEqual(health["api_version"], 15)
        self.assertEqual(os.path.normcase(health["project_root"]), os.path.normcase(PROJECT_ROOT))
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"StockMonitor", body)

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"STOCKMONITOR_STATE_DIR": directory}):
            self.assertEqual(json.loads(self.request("/api/portfolio")[2])["status"], "unavailable")
            with open(os.path.join(directory, "data.json"), "w", encoding="utf-8") as handle:
                handle.write('{"holdings": []}')
            status, _, body = self.request("/api/portfolio")
        self.assertEqual((status, json.loads(body)), (200, {"holdings": []}))
        self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])

    def test_traversal_and_unknown_api_are_blocked(self):
        status, _, _ = self.request("/%2e%2e/README.md")
        self.assertEqual(status, 404)
        for path in ("/data.json", "/dividend.json", "/research.sqlite3", "/architecture.html", "/_backups/data.json"):
            with self.subTest(path=path):
                status, _, _ = self.request(path)
                self.assertEqual(status, 404)
        status, _, _ = self.request("/api/not-real")
        self.assertEqual(status, 404)

    def test_fundamentals_endpoints_preserve_missing_financials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            with mock.patch.object(api_server.research_store, "DB_PATH", path):
                status, _, body = self.request("/api/research/fundamentals?symbol=2330.TW")
                self.assertEqual(status, 200)
                self.assertFalse(json.loads(body)["ready"])
                api_server.fundamentals_store.save_snapshot("TWSE", "valuation", [{"Date": "1151005", "Code": "2330", "PEratio": "20", "PBratio": "3", "DividendYield": "0"}], path=path)
                status, _, body = self.request("/api/research/fundamentals?symbol=2330.TW")
                result = json.loads(body)
                self.assertEqual(result["sections"]["valuation"]["values"]["pe"], 20)
                self.assertEqual(result["sections"]["income"]["status"], "not_in_source")
                self.assertFalse(result["backtest_eligible"])
                status, _, body = self.request("/api/research/fundamentals/coverage")
                self.assertEqual(json.loads(body)["markets"]["TWSE"]["valuation"]["record_count"], 1)
                api_server.fundamentals_store.save_snapshot("TWSE", "income_fh", [{"出表日期": "1151019", "年度": "115", "季別": "2", "公司代號": "2881", "本期稅後淨利（淨損）": "100", "基本每股盈餘（元）": "2"}], path=path)
                status, _, body = self.request("/api/research/fundamentals?symbol=2881.TW")
                financial = json.loads(body)
                self.assertEqual(financial["accounting_family"], "fh")
                self.assertEqual(financial["sections"]["income"]["values"]["eps"], 2)
                self.assertEqual(financial["metrics_status"]["gross_margin_pct"], "not_applicable")
                self.assertTrue(financial["sections"]["income"]["source"]["source_url"].endswith("t187ap06_L_fh"))
                status, _, _ = self.request("/api/research/fundamentals?symbol=../secret")
                self.assertEqual(status, 400)

    def test_screen_runs_are_local_versioned_and_exportable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            with mock.patch.object(api_server.research_store, "DB_PATH", path):
                status, _, _ = self.request("/api/research/screens", method="POST", body={})
                self.assertEqual(status, 503)
                api_server.research_store.save_universe_snapshot("TWSE", [{"出表日期": "1151020", "公司代號": "2881", "公司簡稱": "金控測試", "產業別": "17"}], path=path)
                api_server.fundamentals_store.save_snapshot("TWSE", "income_fh", [{"出表日期": "1151020", "年度": "115", "季別": "2", "公司代號": "2881", "本期稅後淨利（淨損）": "100", "基本每股盈餘（元）": "2"}], path=path)
                api_server.fundamentals_store.save_snapshot("TWSE", "balance_fh", [{"出表日期": "1151020", "年度": "115", "季別": "2", "公司代號": "2881", "資產總額": "1000", "負債總額": "900", "權益總額": "100"}], path=path)
                status, _, body = self.request("/api/research/screens", method="POST", body={"family": "fh", "min_eps": 1})
                self.assertEqual(status, 200)
                run = json.loads(body)
                self.assertEqual(run["accepted_total"], 1)
                self.assertEqual(run["items"][0]["family"], "fh")
                status, _, body = self.request("/api/research/screens/" + run["run_id"] + "?limit=1")
                self.assertEqual(json.loads(body)["items"][0]["metrics"]["eps"], 2)
                status, _, body = self.request("/api/research/screens/" + run["run_id"] + "/export")
                self.assertEqual(len(json.loads(body)["accepted"]), 1)
                self.assertEqual(json.loads(body)["rejected"], [])
                status, _, _ = self.request("/api/research/screens", method="POST", body={"min_eps": float("nan")})
                self.assertEqual(status, 400)
                status, _, _ = self.request("/api/research/screens/not-a-hash")
                self.assertEqual(status, 400)
                status, _, _ = self.request("/api/research/screens/" + "a" * 64)
                self.assertEqual(status, 404)
                status, _, _ = self.request("/api/research/screens", method="POST", body={}, headers={"Origin": "https://evil.example"})
                self.assertEqual(status, 403)

    def test_refresh_requires_post(self):
        status, headers, _ = self.request("/api/refresh")
        self.assertEqual(status, 405)
        self.assertEqual(headers["Allow"], "POST")

    def test_invalid_api_inputs_are_rejected_without_network(self):
        status, _, body = self.request("/api/quote?symbols=../secret")
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

        status, _, body = self.request("/api/chart?symbol=AAPL&range=forever&interval=1d")
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

        status, _, body = self.request(
            "/api/agent/ask", method="POST", body={"question": ""}
        )
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

    def test_ungated_chat_is_gone_and_state_round_trips(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"STOCKMONITOR_STATE_DIR": directory}):
            self.assertEqual(self.request("/api/ollama/chat", method="POST", body={"messages": []})[0], 404)
            self.assertFalse(json.loads(self.request("/api/state")[2])["initialized"])
            start = {"holdings": [{"symbol": "2330.TW", "name": "台積電", "qty": 1, "cost": 100}], "sltp": {}, "watchlist": []}
            status, _, body = self.request("/api/state/import", method="POST", body=start)
            self.assertEqual(status, 200)
            revision = json.loads(body)["revision"]
            change = {"kind": "watchlist", "value": ["NVDA"], "revision": revision}
            status, _, body = self.request("/api/state/save", method="POST", body=change)
            self.assertEqual((status, json.loads(body)["watchlist"]), (200, ["NVDA"]))
            self.assertEqual(self.request("/api/state/save", method="POST", body=change)[0], 409)
            status, _, body = self.request("/api/state/undo", method="POST", body={"revision": json.loads(body)["revision"]})
            self.assertEqual((status, json.loads(body)["watchlist"]), (200, []))
            self.assertEqual(self.request("/api/agent/draft", method="POST", body={"id": "missing", "accept": True})[0], 400)
            self.assertEqual(self.request("/api/agent/runs/missing")[0], 404)

    def test_research_universe_reports_coverage_and_validates_query(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "research.sqlite3")
            with mock.patch.object(api_server.research_store, "DB_PATH", path):
                status, _, body = self.request("/api/research/coverage")
                self.assertEqual(status, 200)
                self.assertFalse(json.loads(body)["ready"])
                status, _, _ = self.request("/api/research/universe?limit=9999")
                self.assertEqual(status, 400)
                api_server.research_store.save_universe_snapshot(
                    "TWSE", [{"出表日期": "1151005", "公司代號": "2330", "公司簡稱": "台積電", "產業別": "24"}], path=path
                )
                status, _, body = self.request("/api/research/coverage")
                self.assertEqual(json.loads(body)["markets"]["TWSE"]["record_count"], 1)
                status, _, body = self.request("/api/research/universe?market=TWSE&q=2330")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["items"][0]["symbol"], "2330.TW")
                api_server.research_store.save_revenue_snapshot(
                    "TWSE", [{"出表日期": "1150917", "資料年月": "11508", "公司代號": "2330", "營業收入-去年同月增減(%)": "25", "累計營業收入-前期比較增減(%)": "18"}], path=path
                )
                status, _, body = self.request("/api/research/revenue?market=TWSE&min_yoy=20")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["items"][0]["yoy_pct"], 25)
                status, _, _ = self.request("/api/research/revenue?min_yoy=NaN")
                self.assertEqual(status, 400)

    def test_untrusted_cors_origin_is_rejected(self):
        for origin in ("https://evil.example", "null", "file://"):
            with self.subTest(origin=origin):
                status, headers, _ = self.request(
                    "/api/health", method="OPTIONS", headers={"Origin": origin}
                )
                self.assertEqual(status, 403)
                self.assertIsNone(headers.get("Access-Control-Allow-Origin"))

        status, headers, _ = self.request(
            "/api/health", method="OPTIONS", headers={"Origin": self.base_url}
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), self.base_url)

    def test_untrusted_host_and_origin_cannot_access_or_post(self):
        status, _, _ = self.request("/api/portfolio", headers={"Host": "attacker.example"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("/api/health", headers={"Host": "localhost:9999"})
        self.assertEqual(status, 403)

        with mock.patch.object(api_server.subprocess, "Popen") as launch:
            for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Host": "attacker.example"}):
                with self.subTest(headers=headers):
                    status, _, _ = self.request("/api/refresh", method="POST", headers=headers)
                    self.assertEqual(status, 403)
            launch.assert_not_called()

        status, _, _ = self.request(
            "/api/quote?symbols=AAPL", headers={"Sec-Fetch-Site": "cross-site"}
        )
        self.assertEqual(status, 403)
        status, _, _ = self.request("/", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 200)

    def test_quote_status_distinguishes_partial_and_unavailable(self):
        with (
            mock.patch.object(api_server.time, "sleep", return_value=None),
            mock.patch.object(
                api_server.QuoteAPIHandler,
                "_fetch_yahoo_price",
                side_effect=lambda symbol: {"price": 123, "currency": "USD"}
                if symbol == "AAPL" else None,
            ),
        ):
            status, _, body = self.request("/api/quote?symbols=AAPL,FAIL")
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload["status"], "partial")
            self.assertEqual(list(payload["quotes"]), ["AAPL"])
            self.assertEqual(payload["failed"], ["FAIL"])

        with (
            mock.patch.object(api_server.time, "sleep", return_value=None),
            mock.patch.object(
                api_server.QuoteAPIHandler, "_fetch_yahoo_price", return_value=None
            ),
        ):
            status, _, body = self.request("/api/quote?symbols=FAIL")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["status"], "unavailable")

    def test_research_refresh_keeps_separate_job_and_reports_partial_failure(self):
        process = mock.Mock(pid=98765)
        process.poll.return_value = None
        quote_process = mock.Mock()
        quote_process.poll.return_value = None
        cls = api_server.QuoteAPIHandler
        with mock.patch.object(cls, "research_refresh_process", None), mock.patch.object(cls, "research_refresh_last_exit_code", None), mock.patch.object(cls, "refresh_process", quote_process), mock.patch.object(api_server.subprocess, "Popen", return_value=process) as launch:
            status, _, _ = self.request("/api/research/refresh")
            self.assertEqual(status, 405)
            status, _, _ = self.request("/api/research/refresh", method="POST", headers={"Origin": "https://evil.example"})
            self.assertEqual(status, 403)
            launch.assert_not_called()
            status, _, _ = self.request("/api/research/refresh", method="POST")
            self.assertEqual(status, 202)
            self.assertEqual(launch.call_args.args[0][-1], "--research-all")
            status, _, _ = self.request("/api/research/refresh", method="POST")
            self.assertEqual(status, 409)
            self.assertEqual(launch.call_count, 1)
            status, _, body = self.request("/api/research/status")
            self.assertEqual(json.loads(body)["status"], "refreshing")
            process.poll.return_value = 1
            status, _, body = self.request("/api/research/status")
            self.assertEqual(json.loads(body), {"status": "ready", "last_exit_code": 1})
            status, _, body = self.request("/api/status")
            self.assertEqual(json.loads(body)["status"], "refreshing")

    def test_simultaneous_refresh_requests_launch_once(self):
        class RunningProcess:
            pid = 12345

            def poll(self):
                return None

        def slow_launch(*args, **kwargs):
            time.sleep(0.05)
            return RunningProcess()

        cls = api_server.QuoteAPIHandler
        with cls.refresh_lock:
            cls.refresh_process = None
            cls.refresh_last_exit_code = None
        try:
            with mock.patch.object(api_server.subprocess, "Popen", side_effect=slow_launch) as launch:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(self.request, "/api/refresh", method="POST") for _ in range(2)]
                    results = [future.result(timeout=3) for future in futures]
                self.assertEqual(sorted(status for status, _, _ in results), [202, 409])
                self.assertEqual(launch.call_count, 1)

                status, _, body = self.request("/api/status")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["status"], "refreshing")
        finally:
            with cls.refresh_lock:
                cls.refresh_process = None
                cls.refresh_last_exit_code = None

    def test_refresh_status_reports_failed_process(self):
        class FailedProcess:
            def poll(self):
                return 1

        cls = api_server.QuoteAPIHandler
        with cls.refresh_lock:
            cls.refresh_process = FailedProcess()
            cls.refresh_last_exit_code = None
        try:
            status, _, body = self.request("/api/status")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"status": "ready", "last_exit_code": 1})
        finally:
            with cls.refresh_lock:
                cls.refresh_process = None
                cls.refresh_last_exit_code = None


    def test_screen_compare_endpoint_validates_ids_and_returns_fixed_run_changes(self):
        from test_screening_store import seed
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(api_server.research_store, "DB_PATH", os.path.join(directory, "research.sqlite3")):
            seed(api_server.research_store.DB_PATH)
            left = api_server.screening_store.create_run({"min_eps": 0})
            right = api_server.screening_store.create_run({"min_eps": -2})
            status, _, body = self.request("/api/research/compare?left="+left["run_id"]+"&right="+right["run_id"])
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["counts"]["entered"], 1)
            status, _, _ = self.request("/api/research/compare?left=bad&right="+right["run_id"])
            self.assertEqual(status, 400)
            status, _, _ = self.request("/api/research/compare?left="+"a"*64+"&right="+right["run_id"])
            self.assertEqual(status, 404)
            status, _, _ = self.request("/api/research/compare?left="+left["run_id"]+"&right="+right["run_id"]+"&view=bad")
            self.assertEqual(status, 400)
            status, _, _ = self.request("/api/research/compare?left="+left["run_id"]+"&right="+right["run_id"], headers={"Origin": "https://evil.example"})
            self.assertEqual(status, 403)

    def test_rank_screen_api_rejects_invalid_weights_and_explains_small_peers(self):
        from test_screening_store import seed
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(api_server.research_store, "DB_PATH", os.path.join(directory, "research.sqlite3")):
            seed(api_server.research_store.DB_PATH)
            status, _, body = self.request("/api/research/screens", method="POST", body={"rank_mode": "industry", "sort": "score_desc"})
            self.assertEqual(status, 200)
            run = json.loads(body)
            self.assertEqual(run["ranking"]["minimum_peers"], 5)
            self.assertEqual(run["accepted_total"], 0)
            self.assertIn("rank_small_peer_group", run["exclusions"])
            self.assertNotIn("members", run["ranking"]["peer_groups"][0])
            status, _, body = self.request("/api/research/screens/"+run["run_id"]+"/export")
            self.assertIn("members", json.loads(body)["ranking"]["peer_groups"][0])
            status, _, _ = self.request("/api/research/screens", method="POST", body={"rank_mode": "industry", "weight_quality": float('nan')})
            self.assertEqual(status, 400)
            status, _, _ = self.request("/api/research/screens", method="POST", body={"rank_mode": "industry", "family": "fh"})
            self.assertEqual(status, 400)

    def test_chart_cache_endpoint_keeps_provider_shape_and_falls_back_on_failure(self):
        from test_market_store import chart
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(api_server.research_store, "DB_PATH", os.path.join(directory, "research.sqlite3")):
            with mock.patch.object(api_server.QuoteAPIHandler, "_fetch_yahoo_json", return_value=chart()) as fetch:
                status, _, body = self.request("/api/chart?symbol=2330.TW&range=2y&interval=1d")
                self.assertEqual(status, 200)
                first = json.loads(body)
                self.assertEqual(first["cache"]["status"], "live")
                status, _, body = self.request("/api/chart?symbol=2330.TW&range=2y&interval=1d")
                self.assertEqual(json.loads(body)["cache"]["status"], "cache")
                self.assertEqual(fetch.call_count, 1)
            with mock.patch.object(api_server.QuoteAPIHandler, "_fetch_yahoo_json", side_effect=OSError("offline")):
                status, _, body = self.request("/api/chart?symbol=2330.TW&range=2y&interval=1d&refresh=1")
                self.assertEqual(status, 200)
                stale = json.loads(body)
                self.assertEqual(stale["cache"]["status"], "stale")
                self.assertEqual(stale["cache"]["fetched_at"], first["cache"]["fetched_at"])
                self.assertEqual(stale["chart"], first["chart"])
                status, _, _ = self.request("/api/chart?symbol=2317.TW&range=2y&interval=1d")
                self.assertEqual(status, 502)
            status, _, _ = self.request("/api/chart?symbol=2330.TW&refresh=bad")
            self.assertEqual(status, 400)

    def test_cashflow_api_is_local_validates_symbols_and_preserves_missing(self):
        from scripts import research_store, cashflow_store
        from test_cashflow_store import report
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(research_store, "DB_PATH", os.path.join(directory, "research.sqlite3")):
            status, _, body = self.request("/api/research/cashflows?symbol=2330.TW")
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)["ready"])
            for year, quarter, value in [(2026, 2, "100"), (2025, 4, "180"), (2025, 2, "70")]:
                cashflow_store.save_snapshot("TWSE", year, quarter, report(quarter=quarter, operating=value))
            status, _, body = self.request("/api/research/cashflows?symbol=2330.TW")
            self.assertEqual(status, 200)
            result = json.loads(body)
            self.assertEqual(result["ttm"]["values"]["operating"], 210)
            self.assertIsNone(result["fcf"])
            self.assertFalse(result["backtest_eligible"])
            status, _, body = self.request("/api/research/cashflows/coverage")
            self.assertEqual(status, 200)
            self.assertEqual(len(json.loads(body)["markets"]["TWSE"]), 3)
            status, _, _ = self.request("/api/research/cashflows?symbol=../secret")
            self.assertEqual(status, 400)
            status, _, _ = self.request("/api/research/cashflows?symbol=NVDA")
            self.assertEqual(status, 400)
            status, _, _ = self.request("/api/research/cashflows?symbol=2330.TW", headers={"Origin": "https://evil.example"})
            self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
