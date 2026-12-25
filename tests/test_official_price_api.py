import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from scripts import api_server, official_price_store, research_store, ledger_store


class OfficialPriceApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = api_server.LocalThreadingHTTPServer(("127.0.0.1", 0), api_server.QuoteAPIHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()
        cls.url = "http://127.0.0.1:"+str(cls.server.server_address[1])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join(timeout=2)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "public.sqlite3")
        patch = mock.patch.object(research_store, "DB_PATH", self.path); patch.start(); self.addCleanup(patch.stop)

    def request(self, route, body=None, origin=None):
        req = urllib.request.Request(self.url+route, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", **({"Origin": origin} if origin else {})})
        try: response = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as exc: response = exc
        with response: return response.code, json.loads(response.read())

    def payload(self):
        return {"stat": "OK", "date": "20261001", "title": "115年10月 2330 台積電 各日成交資訊",
                "fields": ["日期", "收盤價", "註記"], "data": [["115/10/01", "2,510.00", ""]]}

    def test_get_only_reads_cache_and_update_sends_only_fixed_public_url(self):
        route = "/api/research/official-price?symbol=2330.TW&month=2026-10"
        with mock.patch.object(ledger_store, "profile", side_effect=AssertionError("private ledger must not be read")), mock.patch.object(api_server.QuoteAPIHandler, "_fetch_official_month", return_value=self.payload()) as fetch:
            code, result = self.request(route)
            self.assertEqual(code, 200); self.assertEqual(result["status"], "not_loaded"); self.assertFalse(os.path.exists(self.path)); fetch.assert_not_called()
            code, result = self.request("/api/research/official-price/update", {"symbol": "2330.TW", "month": "2026-10", "consent_public_symbol": True})
            self.assertEqual(code, 200); self.assertEqual(result["rows"][0]["close"], "2510.00")
            self.assertEqual(fetch.call_args.args, (official_price_store.source_url("2330.TW", "2026-10"),))
            self.assertEqual(self.request(route)[1]["snapshot_id"], result["snapshot_id"])
            self.assertEqual(fetch.call_count, 1)

    def test_query_body_consent_method_and_origin_rejected_before_fetch(self):
        base = "/api/research/official-price"
        body = {"symbol": "2330.TW", "month": "2026-10", "consent_public_symbol": True}
        with mock.patch.object(api_server.QuoteAPIHandler, "_fetch_official_month") as fetch:
            for route in [base, base+"?symbol=2330.TW&month=2026-10&path=", base+"?symbol=2330.TW&symbol=2317.TW&month=2026-10", base+"?symbol=3680.TWO&month=2026-10"]:
                self.assertEqual(self.request(route)[0], 400)
            self.assertEqual(self.request(base+"/update")[0], 405)
            self.assertEqual(self.request(base, body)[0], 404)
            for bad in [{**body, "cost": 100}, {**body, "consent_public_symbol": False}, {**body, "symbol": "https://evil.test"}]:
                self.assertEqual(self.request(base+"/update", bad)[0], 400)
            self.assertEqual(self.request(base+"/update?path=bad", body)[0], 400)
            self.assertEqual(self.request(base+"/update", body, origin="https://evil.test")[0], 403)
            fetch.assert_not_called()

    def test_bad_source_or_network_does_not_claim_saved_success(self):
        body = {"symbol": "2330.TW", "month": "2026-10", "consent_public_symbol": True}
        with mock.patch.object(api_server.QuoteAPIHandler, "_fetch_official_month", return_value={"stat": "no data"}):
            self.assertEqual(self.request("/api/research/official-price/update", body)[0], 502)
        self.assertFalse(os.path.exists(self.path))
        with mock.patch.object(api_server.QuoteAPIHandler, "_fetch_official_month", side_effect=OSError("secret path")):
            code, result = self.request("/api/research/official-price/update", body)
            self.assertEqual(code, 502); self.assertNotIn("secret path", result["error"])
        self.assertFalse(os.path.exists(self.path))

    def test_transport_keeps_tls_verification_and_bounds_response_without_redirects(self):
        url = official_price_store.source_url("2330.TW", "2026-10")
        response = mock.MagicMock(); response.status_code = 200
        response.iter_content.return_value = [b'{"stat":', b'"OK"}']
        with mock.patch.object(api_server.requests, "get") as get:
            get.return_value.__enter__.return_value = response
            self.assertEqual(api_server.QuoteAPIHandler._fetch_official_month(url), {"stat": "OK"})
            self.assertTrue(get.call_args.kwargs.get("verify", True))
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            self.assertEqual(get.call_args.kwargs["timeout"], 15)
            response.raise_for_status.assert_called_once()

    def test_transport_rejects_arbitrary_url_redirect_or_oversized_payload(self):
        url = official_price_store.source_url("2330.TW", "2026-10")
        with mock.patch.object(api_server.requests, "get") as get:
            with self.assertRaises(ValueError): api_server.QuoteAPIHandler._fetch_official_month("https://evil.test/")
            get.assert_not_called()
            response = mock.MagicMock(); get.return_value.__enter__.return_value = response
            response.status_code = 302
            with self.assertRaises(ValueError): api_server.QuoteAPIHandler._fetch_official_month(url)
            response.status_code = 200; response.iter_content.return_value = [b'x'*(official_price_store.MAX_BYTES+1)]
            with self.assertRaises(ValueError): api_server.QuoteAPIHandler._fetch_official_month(url)


if __name__ == "__main__": unittest.main()
