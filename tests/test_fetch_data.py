import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import fetch_data  # noqa: E402


class FetchDataTests(unittest.TestCase):
    def test_saved_local_state_replaces_the_builtin_portfolio(self):
        from scripts import state_store
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict("os.environ", {"STOCKMONITOR_STATE_DIR": directory}):
            self.assertIs(fetch_data.active_portfolio(), fetch_data.PORTFOLIO)
            row = {"name": "x", "qty": 1, "cost": 1}
            state_store.import_browser({"holdings": [{"symbol": "3680.TWO", **row}, {"symbol": "AMD", **row}], "sltp": {}, "watchlist": ["AAPL"]})
            chosen = fetch_data.active_portfolio()
            self.assertEqual([[r["symbol"] for r in chosen[k]] for k in ("tw", "us")] + [chosen["watchlist"]], [["3680.TWO"], ["AMD"], ["AAPL"]])

    def test_files_with_holdings_stay_out_of_the_project_folder(self):
        for path in (fetch_data.DATA_PATH, fetch_data.DIVIDEND_PATH):
            self.assertFalse(os.path.normcase(path).startswith(os.path.normcase(PROJECT_ROOT)))

    def run_fetch_in_temporary_directory(self, cache=None, quotes=None):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "data.json")
            if cache is not None:
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump(cache, handle)
            portfolio = {
                "tw": [],
                "us": [{"symbol": "AAPL", "name": "Apple", "cost": 100, "qty": 2}],
                "watchlist": [],
            }
            with (
                mock.patch.object(fetch_data, "DATA_PATH", path),
                mock.patch.object(fetch_data, "PORTFOLIO", portfolio),
                mock.patch.dict("os.environ", {"STOCKMONITOR_STATE_DIR": directory}),
                mock.patch.object(fetch_data, "get_market_snapshot", return_value=None),
                mock.patch.object(fetch_data, "safe_get_price", side_effect=lambda symbol: (quotes or {}).get(symbol)),
                mock.patch.object(fetch_data, "fetch_ta", return_value=None),
                mock.patch.object(fetch_data, "refresh_dividend_cache", return_value={"data": {}, "status": "live"}),
                mock.patch.object(fetch_data, "sync_inline_snapshot"),
                mock.patch.object(fetch_data.time, "sleep", return_value=None),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                fetch_data.main()
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)

    def test_unrounded_last_close_is_not_taken_as_the_previous_day(self):
        body = {"chart": {"result": [{"meta": {"regularMarketPrice": 38040.02, "chartPreviousClose": 30000}, "indicators": {"quote": [{"close": [37000.0, 38040.01953]}]}}]}}
        with mock.patch.object(fetch_data.urllib.request, "urlopen", return_value=contextlib.nullcontext(io.BytesIO(json.dumps(body).encode()))):
            quote = fetch_data.direct_yahoo_price("^TWII")
        self.assertEqual((quote["previous_close"], quote["change_pct"]), (37000.0, 2.8109))

    def test_market_overview_has_taiwan_rates_and_keeps_old_quote_on_failure(self):
        quote = {"price": 32.98, "change": 0.1, "change_pct": 0.3, "currency": "TWD"}
        with mock.patch.object(fetch_data, "direct_yahoo_price", side_effect=lambda symbol: quote if symbol == "TWD=X" else None):
            found = fetch_data.get_market_snapshot({"indices": [{"symbol": "^TWII", "price": 38000, "change_pct": 1}]})
        self.assertEqual(found["fx"], [{"symbol": "TWD=X", **quote}])
        self.assertEqual(found["indices"], [{"symbol": "^TWII", "price": 38000, "change_pct": 1}])
        with mock.patch.object(fetch_data, "direct_yahoo_price", side_effect=OSError("offline")), self.assertRaises(RuntimeError):
            fetch_data.get_market_snapshot({})

    def test_load_cache_accepts_valid_object(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "data.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"holdings": [{"symbol": "AAPL"}]}, handle)
            self.assertEqual(fetch_data.load_cache(path)["holdings"][0]["symbol"], "AAPL")

    def test_load_cache_rejects_invalid_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "data.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("not-json")
            self.assertEqual(fetch_data.load_cache(path), {})

    def test_inline_snapshot_sync_preserves_dashboard_and_escapes_script_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "index.html")
            original = '<script>\r\nvar DATA={"old":true}\r\nvar API_HOST="local"\r\nconsole.log("keep")\r\n</script>'
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(original)
            data = {"fetched_at": "2026-10-05T00:00:00Z", "holdings": [{"symbol": "AAPL", "name": "</script>"}]}
            self.assertTrue(fetch_data.sync_inline_snapshot(data, path))
            with open(path, "r", encoding="utf-8", newline="") as handle:
                updated = handle.read()
            self.assertIn('var DATA=', updated)
            self.assertIn('\\u003c/script\\u003e', updated)
            self.assertIn('var API_HOST="local"\r\nconsole.log("keep")', updated)
            self.assertEqual(updated.count('var DATA='), 1)
            self.assertFalse(fetch_data.sync_inline_snapshot(data, path))

    def test_inline_snapshot_sync_refuses_unknown_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "index.html")
            original = '<script>var DATA={}</script>'
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(original)
            with self.assertRaises(ValueError):
                fetch_data.sync_inline_snapshot({"holdings": []}, path)
            with open(path, "r", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), original)

    @mock.patch.object(fetch_data.time, "sleep", return_value=None)
    @mock.patch.object(fetch_data, "fetch_ta", return_value=None)
    @mock.patch.object(fetch_data, "safe_get_price", return_value=None)
    def test_holding_falls_back_to_cache_and_recalculates(
        self, _price, _ta, _sleep
    ):
        configured = {"symbol": "AAPL", "name": "Apple", "cost": 100, "qty": 2}
        cached = {
            "symbol": "AAPL",
            "price": 150,
            "change_pct": 1.2,
            "currency": "USD",
            "cost": 1,
            "qty": 99,
        }
        result = fetch_data.enrich_holding(configured, cached)
        self.assertEqual(result["quote_status"], "cache")
        self.assertEqual(result["cost"], 100)
        self.assertEqual(result["qty"], 2)
        self.assertEqual(result["market_value"], 300)
        self.assertEqual(result["pnl_total"], 100)

    @mock.patch.object(fetch_data.time, "sleep", return_value=None)
    @mock.patch.object(fetch_data, "fetch_ta", return_value=None)
    @mock.patch.object(fetch_data, "safe_get_price", return_value={"price": "NaN"})
    def test_invalid_live_quote_does_not_replace_cached_price(self, _price, _ta, _sleep):
        result = fetch_data.enrich_holding(
            {"symbol": "AAPL", "name": "Apple", "cost": 100, "qty": 2},
            {"price": 150, "quote_fetched_at": "2026-01-01T00:00:00+00:00"},
        )
        self.assertEqual(result["quote_status"], "cache")
        self.assertEqual(result["price"], 150)
        self.assertEqual(result["quote_fetched_at"], "2026-01-01T00:00:00+00:00")

    @mock.patch.object(fetch_data.time, "sleep", return_value=None)
    @mock.patch.object(fetch_data, "fetch_ta", return_value=None)
    @mock.patch.object(fetch_data, "safe_get_price", return_value=None)
    def test_unavailable_quote_clears_stale_valuation(self, _price, _ta, _sleep):
        result = fetch_data.enrich_holding(
            {"symbol": "AAPL", "name": "Apple", "cost": 100, "qty": 2},
            {"price": "NaN", "market_value": 999, "pnl_total": 999},
        )
        self.assertEqual(result["quote_status"], "unavailable")
        self.assertIsNone(result["price"])
        self.assertIsNone(result["market_value"])
        self.assertIsNone(result["pnl_total"])
        self.assertEqual(result["cost_total"], 200)

    @mock.patch.object(fetch_data.time, "sleep", return_value=None)
    @mock.patch.object(
        fetch_data,
        "fetch_ta",
        return_value={"indicators": {"RSI": 50}, "summary": {"RECOMMENDATION": "BUY"}},
    )
    @mock.patch.object(
        fetch_data,
        "safe_get_price",
        return_value={
            "price": 120,
            "change": 2,
            "change_pct": 1.7,
            "previous_close": 118,
            "currency": "USD",
            "exchange": "NMS",
        },
    )
    def test_live_quote_recalculates_holding(self, _price, _ta, _sleep):
        result = fetch_data.enrich_holding(
            {"symbol": "AAPL", "name": "Apple", "cost": 100, "qty": 3}
        )
        self.assertEqual(result["quote_status"], "live")
        self.assertEqual(result["market_value"], 360)
        self.assertEqual(result["pnl_total"], 60)
        self.assertEqual(result["summary"]["RECOMMENDATION"], "BUY")

    def test_all_quotes_fail_keeps_original_quote_time(self):
        old_time = "2026-01-01T00:00:00+00:00"
        data = self.run_fetch_in_temporary_directory({
            "fetched_at": old_time,
            "holdings": [{"symbol": "AAPL", "price": 150, "currency": "USD"}],
            "fx_rates": {"usd_twd": 31.5},
            "snapshot": {"indices": []},
        })
        self.assertEqual(data["status"], "cache")
        self.assertEqual(data["fetched_at"], old_time)
        self.assertNotEqual(data["refresh_attempted_at"], old_time)
        self.assertEqual(data["holdings"][0]["quote_status"], "cache")
        self.assertEqual(data["holdings"][0]["quote_fetched_at"], old_time)
        self.assertEqual(data["fx_rates"]["status"], "cache")
        self.assertEqual(data["snapshot_status"], "cache")

    def test_all_quotes_fail_without_cache_is_unavailable(self):
        data = self.run_fetch_in_temporary_directory()
        self.assertEqual(data["status"], "unavailable")
        self.assertIsNone(data["fetched_at"])
        self.assertIsNone(data["fx_rates"]["usd_twd"])
        self.assertEqual(data["holdings"][0]["quote_status"], "unavailable")

    def test_live_holding_with_cached_fx_is_partial(self):
        data = self.run_fetch_in_temporary_directory(
            {"fx_rates": {"usd_twd": 31.5}},
            {"AAPL": {"price": 120, "currency": "USD"}},
        )
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["holdings"][0]["quote_status"], "live")
        self.assertEqual(data["fx_rates"]["usd_twd"], 31.5)
        self.assertEqual(data["fx_rates"]["status"], "cache")
        self.assertEqual(data["fetched_at"], data["refresh_attempted_at"])

    def test_malformed_cache_shapes_do_not_crash_fetch(self):
        data = self.run_fetch_in_temporary_directory({
            "holdings": None,
            "fx_rates": [],
            "watchlist": "bad",
            "snapshot": None,
        })
        self.assertEqual(data["status"], "unavailable")

    @mock.patch.object(fetch_data, "direct_yahoo_price", return_value={"price": 120})
    @mock.patch.object(fetch_data, "get_price", return_value={"price": None})
    def test_invalid_primary_quote_uses_yahoo_fallback(self, _primary, _fallback):
        self.assertEqual(fetch_data.safe_get_price("AAPL")["price"], 120)

    @mock.patch.object(fetch_data.urllib.request, "urlopen")
    def test_direct_yahoo_uses_current_market_price(self, urlopen):
        payload = {"chart": {"result": [{
            "meta": {"regularMarketPrice": 102, "previousClose": 100},
            "indicators": {"quote": [{"close": [98, 99]}]},
        }]}}
        response = mock.MagicMock()
        response.read.return_value = json.dumps(payload).encode("utf-8")
        urlopen.return_value.__enter__.return_value = response
        result = fetch_data.direct_yahoo_price("AAPL")
        self.assertEqual(result["price"], 102)
        self.assertEqual(result["previous_close"], 100)
        self.assertEqual(result["change_pct"], 2)

    def test_atomic_write_failure_preserves_previous_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "data.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"old": true}')
            with mock.patch.object(fetch_data.os, "replace", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    fetch_data.write_json_atomic(path, {"new": True})
            with open(path, "r", encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), {"old": True})
            self.assertEqual(os.listdir(directory), ["data.json"])

    def test_dividend_summary_uses_trailing_year_and_announced_future_date(self):
        def timestamp(year, month, day):
            return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp())

        result = fetch_data.summarize_dividends(
            [
                {"date": timestamp(2026, 9, 16), "amount": 7},
                {"date": timestamp(2026, 3, 17), "amount": 6},
                {"date": timestamp(2025, 9, 1), "amount": 5},
                {"date": timestamp(2026, 12, 1), "amount": 8},
                {"date": "bad", "amount": 100},
            ],
            price=2600,
            observed_at="2026-10-05T00:00:00+00:00",
        )
        self.assertEqual(result["annual_total"], 13)
        self.assertEqual(result["last_amount"], 7)
        self.assertEqual(result["last_date"], "2026-09-16")
        self.assertEqual(result["next_date"], "2026-12-01")
        self.assertEqual(result["count_5y"], 3)
        self.assertEqual(result["yield_pct"], 0.5)

    @mock.patch.object(fetch_data.time, "sleep", return_value=None)
    @mock.patch.object(fetch_data, "direct_yahoo_dividends", side_effect=OSError("offline"))
    def test_dividend_refresh_keeps_cache_and_clears_expired_next_date(
        self, _dividends, _sleep
    ):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "dividend.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({
                    "fetched_at": "2026-07-07T00:00:00+00:00",
                    "data": {
                        "AAPL": {
                            "annual_total": 1,
                            "next_date": "2026-08-01",
                            "dividends": [],
                        }
                    },
                }, handle)
            result = fetch_data.refresh_dividend_cache(
                [{"symbol": "AAPL", "price": 200}],
                path=path,
                observed_at="2026-10-05T00:00:00+00:00",
            )
        self.assertEqual(result["status"], "cache")
        self.assertEqual(result["fetched_at"], "2026-07-07T00:00:00+00:00")
        self.assertEqual(result["data"]["AAPL"]["status"], "cache")
        self.assertIsNone(result["data"]["AAPL"]["next_date"])

    @mock.patch.object(fetch_data.time, "sleep", return_value=None)
    def test_dividend_refresh_reports_partial_per_symbol_status(self, _sleep):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "dividend.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({
                    "fetched_at": "2026-09-01T00:00:00+00:00",
                    "data": {"MSFT": {"dividends": [], "annual_total": 3}},
                }, handle)
            with mock.patch.object(
                fetch_data,
                "direct_yahoo_dividends",
                side_effect=[[], OSError("offline")],
            ):
                result = fetch_data.refresh_dividend_cache(
                    [
                        {"symbol": "AAPL", "price": 200},
                        {"symbol": "MSFT", "price": 500},
                    ],
                    path=path,
                    observed_at="2026-10-05T00:00:00+00:00",
                )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["data"]["AAPL"]["status"], "live")
        self.assertEqual(result["data"]["MSFT"]["status"], "cache")


if __name__ == "__main__":
    unittest.main()
