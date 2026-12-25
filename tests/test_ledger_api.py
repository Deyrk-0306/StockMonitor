import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from scripts import api_server, ledger_store


class LedgerApiTests(unittest.TestCase):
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
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patch = mock.patch.object(ledger_store, "DB_PATH", os.path.join(self.temp.name, "ledger.sqlite3"))
        patch.start()
        self.addCleanup(patch.stop)

    def request(self, route, body=None, origin=None):
        headers = {"Content-Type": "application/json"}
        if origin:
            headers["Origin"] = origin
        req = urllib.request.Request(self.url+route, headers=headers, data=json.dumps(body).encode() if body is not None else None)
        try:
            response = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.code, json.loads(response.read())

    def test_http_preview_confirm_revision_read_export(self):
        code, data = self.request("/api/ledger")
        self.assertEqual(code, 200)
        self.assertEqual(data["records"], [])
        code, p = self.request("/api/ledger/preview", {"action": "append", "payload": {"kind": "deposit", "date": "2020-01-01", "currency": "TWD", "amount": "1000"}})
        self.assertEqual(code, 200)
        self.assertEqual(len(p["changes"]), 1)
        self.assertEqual(self.request("/api/ledger")[1]["record_count"], 0)
        request = {**{k: p[k] for k in ["action", "payload", "revision", "preview_id"]}, "consent": False}
        self.assertEqual(self.request("/api/ledger/commit", request)[0], 400)
        request["consent"] = True
        self.assertEqual(self.request("/api/ledger/commit", request)[0], 200)
        self.assertEqual(self.request("/api/ledger/commit", request)[0], 409)
        self.assertEqual(self.request("/api/ledger/export")[1]["records"][0]["amount"], "1000")

    def test_origin_query_method_and_extra_fields(self):
        self.assertEqual(self.request("/api/ledger", origin="https://evil.test")[0], 403)
        self.assertEqual(self.request("/api/ledger?path=elsewhere")[0], 400)
        self.assertEqual(self.request("/api/ledger/preview")[0], 405)
        self.assertEqual(self.request("/api/ledger/commit")[0], 405)
        self.assertEqual(self.request("/api/ledger/preview", {"action": "append", "payload": {}, "prompt": "secret"})[0], 400)
        self.assertEqual(self.request("/api/ledger", {})[0], 404)

    def test_storage_failure_never_returns_empty_success(self):
        with mock.patch.object(ledger_store, "profile", side_effect=OSError("private path")):
            code, result = self.request("/api/ledger")
        self.assertEqual(code, 503)
        self.assertNotIn("private path", result["error"])

    def test_valuation_is_read_only_and_has_no_client_supplied_prices_or_paths(self):
        code, result = self.request("/api/ledger/valuation")
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "empty_ledger")
        self.assertFalse(os.path.exists(ledger_store.DB_PATH))
        self.assertEqual(self.request("/api/ledger/valuation?price=123")[0], 400)
        self.assertEqual(self.request("/api/ledger/valuation", {"holdings": []})[0], 404)
        self.assertEqual(self.request("/api/ledger/valuation", origin="https://evil.test")[0], 403)
        with mock.patch.object(api_server.ledger_valuation, "read", side_effect=ledger_store.Conflict("changed")):
            self.assertEqual(self.request("/api/ledger/valuation")[0], 409)
        with mock.patch.object(api_server.ledger_valuation, "read", side_effect=OSError("storage")):
            self.assertEqual(self.request("/api/ledger/valuation")[0], 503)

    def test_history_is_readonly_private_and_rejects_query_and_foreign_origin(self):
        code, result = self.request("/api/ledger/history")
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "empty_ledger")
        self.assertFalse(os.path.exists(ledger_store.DB_PATH))
        self.assertEqual(self.request("/api/ledger/history?path=other")[0], 400)
        self.assertEqual(self.request("/api/ledger/history", {})[0], 404)
        self.assertEqual(self.request("/api/ledger/history", origin="https://evil.test")[0], 403)
        with mock.patch.object(api_server.ledger_history, "read", side_effect=ledger_store.Conflict("changed")):
            self.assertEqual(self.request("/api/ledger/history")[0], 409)
        with mock.patch.object(api_server.ledger_history, "read", side_effect=OSError("secret")):
            code, result = self.request("/api/ledger/history")
            self.assertEqual(code, 503)
            self.assertNotIn("secret", result["error"])

    def test_public_market_refresh_rejects_extra_private_fields_and_requires_consent(self):
        body = {"revision": "a"*64, "offset": 0, "consent_public_symbols": True}
        self.assertEqual(self.request("/api/ledger/market-refresh")[0], 405)
        with mock.patch.object(api_server.ledger_market_refresh, "refresh", return_value={"status": "success", "results": []}) as refresh:
            self.assertEqual(self.request("/api/ledger/market-refresh", {**body, "holdings": [{"cost": 123}]})[0], 400)
            refresh.assert_not_called()
            self.assertEqual(self.request("/api/ledger/market-refresh", body)[0], 200)
            self.assertEqual(refresh.call_args.args[:3], ("a"*64, 0, True))

