"""Boundary and hostile inputs for the calculation, alert and answer-check code."""
import http.client
import json
import math
import random
import threading
import unittest

from scripts import api_server, state_store
from scripts.agent import granville, momentum, patrol, prices
from scripts.agent.evidence import EvidenceBook, gate
from scripts.agent.tools import ToolError, technicals


def rows(closes):
    return [{"date": str(index), "close": close} for index, close in enumerate(closes)]


def chart(closes):
    return {"chart": {"result": [{"meta": {"exchangeTimezoneName": "Asia/Taipei"}, "timestamp": list(range(1, len(closes) + 1)), "indicators": {"quote": [{"close": closes}]}}]}}


class CalculationTests(unittest.TestCase):
    def test_rsi_at_its_limits(self):
        for closes, expected in (([100.0] * 60, 50.0), ([100 + i for i in range(60)], 100.0), ([1000 - i for i in range(60)], 0.0)):
            self.assertEqual(technicals(rows(closes))["rsi14"], expected)

    def test_history_length_boundary(self):
        with self.assertRaises(ToolError):
            technicals(rows([1.0] * 20))
        self.assertEqual(technicals(rows([1.0] * 21))["return_20d_pct"], 0)
        self.assertNotIn("ma200", technicals(rows([1.0] * 199)))
        self.assertEqual(technicals(rows([1.0] * 200))["ma200"], 1.0)

    def test_impossible_prices_count_as_missing(self):
        self.assertEqual([row["close"] for row in prices.daily_rows(chart([0, -5, None, math.nan, math.inf, 7.5]))], [7.5])

    def test_large_amounts_are_written_in_full(self):
        self.assertEqual([prices.plain(v) for v in (12345.67, 1234567.5, 100.0, 0.05, 5)], ["12345.67", "1234567.5", "100", "0.05", "5"])

    def test_monthly_rule_refuses_broken_series(self):
        good, revenue = [100.0] * momentum.BARS, [1] * momentum.MONTHS
        self.assertIsNotNone(momentum.features(good, revenue))
        for bad in (math.nan, math.inf, 0, -1, None):
            self.assertIsNone(momentum.features([bad] + good[1:], revenue))
            self.assertIsNone(momentum.features(good, revenue[1:] + [bad]))
        self.assertIsNone(momentum.features(good[1:], revenue))
        self.assertEqual(momentum.rank([]), [])

    def test_granville_needs_full_history(self):
        self.assertIsNone(granville.signals([100.0] * 209))
        self.assertEqual(granville.signals([100.0] * 210)["rules"], [])


class AlertTests(unittest.TestCase):
    def alerts(self, price, change=0.0, stop=100, target=200):
        state = {"holdings": [{"symbol": "2330.TW", "name": "x"}], "sltp": {"2330.TW": {"slPrice": stop, "tpPrice": target}}}
        found = {"2330.TW": {"price": price, "change_pct": change, "label": "x", "status": "single", "url": None, "as_of": "2026-12-24"}}
        return patrol.inspect(state, found, {})["alerts"]

    def test_alerts_fire_exactly_at_the_level(self):
        for price, change, kinds in ((100, 0, ["stop_loss"]), (100.01, 0, []), (200, 0, ["take_profit"]), (199.99, 0, []), (150, 5, ["move"]), (150, 4.99, []), (150, -5, ["move"])):
            with self.subTest(price=price, change=change):
                self.assertEqual([row["type"] for row in self.alerts(price, change)], kinds)

    def test_alert_text_keeps_every_digit(self):
        self.assertIn("1234567.5", self.alerts(1234567.5, stop=1234567.5, target=None)[0]["text"])


class StateTests(unittest.TestCase):
    def test_numbers_outside_the_range_are_refused(self):
        self.assertEqual([state_store.number(v, "x") for v in (0, 1e12)], [0, 1e12])
        for bad in (-1, 1e12 + 1, 10 ** 400, math.nan, math.inf, True, "5", None):
            with self.subTest(bad=str(bad)[:20]), self.assertRaises(ValueError):
                state_store.number(bad, "x")

    def test_holding_count_boundary(self):
        many = [{"symbol": f"{1000 + i}.TW", "qty": 1, "cost": 1} for i in range(201)]
        self.assertEqual(len(state_store.clean("holdings", many[:200])), 200)
        with self.assertRaises(ValueError):
            state_store.clean("holdings", many)


class AnswerCheckTests(unittest.TestCase):
    def setUp(self):
        self.book = EvidenceBook()
        self.book.add("technical", "x", None, "2026-12-24", None, {"close": 100.0, "ma20": 99.0, "rsi14": 50})

    def check(self, text):
        return gate({"claims": [{"kind": "fact", "text": text, "evidence": ["E1"]}]}, self.book)["claims"]

    def test_random_text_never_crashes(self):
        letters, pick = "台積電本益比毛利率股價%0123456789.,-+。，若跌破高於日均線持續買超今天E1[]（）()\n\x00😀 ", random.Random(1)
        for _ in range(3000):
            self.check("".join(pick.choice(letters) for _ in range(pick.randint(0, 80))))

    def test_very_long_text_and_numbers(self):
        self.assertEqual(self.check("9" * 600), [])
        for text in ("-" * 600, "1," * 300, "上漲" * 300, "（" * 600, "台積電" * 50000):
            self.check(text)


class HostileRequestTests(unittest.TestCase):
    def test_broken_bodies_get_a_client_error_and_the_server_stays_up(self):
        server = api_server.LocalThreadingHTTPServer(("127.0.0.1", 0), api_server.QuoteAPIHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        bodies = (b"", b"{", b"[]", b"null", b"[" * 100000, b'{"a":' * 30000, b'{"question":NaN}', b'{"question":' + b"9" * 5000 + b"}", b"\xff\xfe")
        for path in ("/api/agent", "/api/state", "/api/ledger/preview", "/api/research/screens"):
            for body in bodies:
                with self.subTest(path=path, body=body[:14]):
                    link = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    link.request("POST", path, body, {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}", "Host": f"127.0.0.1:{port}"})
                    reply = link.getresponse()
                    self.assertTrue(400 <= reply.status < 500, reply.status)
                    self.assertIn("error", json.loads(reply.read()))
                    link.close()


if __name__ == "__main__":
    unittest.main()
