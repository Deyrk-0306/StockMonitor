import importlib.util
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

from scripts import state_store
from scripts.agent import granville, runner
from scripts.agent.evidence import EvidenceBook
from scripts.agent.tools import Toolbox

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2026, 12, 24, 18, tzinfo=granville.TAIPEI)


def walk(seed, days=260):
    source, price, rows = random.Random(seed), 100.0, []
    for _ in range(days):
        price *= 1 + source.gauss(0.0004, 0.014)
        rows.append(round(price, 2))
    return rows


def recovered():
    """A rising average, a short dip below it, then a close back above: buy 2."""
    closes = [100 + i * 0.3 for i in range(250)]
    average = sum(closes[-200:]) / 200
    return closes[:-6] + [average * 1.03, average * 1.02, average * 1.01, average * 0.98, average * 0.985, average * 1.02]


def dated(closes):
    return [{"date": (NOW - timedelta(days=len(closes) - 1 - i)).date().isoformat(), "close": value} for i, value in enumerate(closes)]


class GranvilleTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is needed to compare with the page")
    def test_same_result_as_the_page(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as handle:
            page = handle.read()
        code = re.search(r"var GRANVILLE_RULES=.*?\n}", page, re.S)[0]
        cases = [(walk(seed), period) for seed in range(150) for period in (20, 50, 200)] + [(recovered(), 200)]
        script = code + "\nlet t='';process.stdin.on('data',d=>t+=d).on('end',()=>console.log(JSON.stringify(JSON.parse(t).map(([c,p])=>{const r=granvilleSignals(c,{period:p,extreme:10,touch:1});return[r.rules.filter(x=>x.matched).map(x=>x.id),r.bias_pct,r.direction]}))))"
        output = json.loads(subprocess.run(["node", "-e", script], input=json.dumps(cases), capture_output=True, text=True, encoding="utf-8", check=True, timeout=30).stdout)
        seen = set()
        for (closes, period), (rules, bias, direction) in zip(cases, output):
            mine = granville.signals(closes, period)
            self.assertEqual((mine["rules"], mine["direction"]), (rules, direction))
            self.assertAlmostEqual(mine["bias_pct"], bias, places=8)
            seen |= set(rules)
        self.assertGreaterEqual(len(seen), 6)

    def test_scan_skips_gaps_and_never_pads(self):
        companies = [{"symbol": s, "name": s} for s in ("HIT", "FLAT", "SHORT", "GAP", "OLD")]
        gap = recovered()
        gap[-20] = None
        series = {"HIT": recovered(), "FLAT": [100.0] * 250, "SHORT": [1.0] * 50, "GAP": gap}
        rows = {symbol: dated(closes) for symbol, closes in series.items()} | {"OLD": dated(recovered() + [1.0] * 9)[:-9]}

        def fetch(url):
            day = rows[re.search(r"chart/(\w+)", url)[1]]
            return {"chart": {"result": [{"timestamp": [int(datetime.fromisoformat(r["date"] + "T09:00:00+08:00").timestamp()) for r in day], "indicators": {"quote": [{"close": [r["close"] for r in day]}]}}]}}
        symbols = [row["symbol"] for row in companies]
        result = granville.scan(companies, granville.history(symbols + ["GONE"], fetch, now=NOW), 200)
        self.assertEqual([(row["symbol"], row["rule"]) for row in result["items"]], [("HIT", 2)])
        self.assertEqual((result["checked"], result["matched"], result["as_of"]), (2, 1, "2026-12-24"))
        self.assertEqual(granville.scan(companies, {}, 200)["checked"], 0)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "numpy is only needed for the backtest")
    def test_backtest_uses_the_same_rules_and_no_future_prices(self):
        import numpy as np
        from scripts import granville_backtest as backtest
        for seed in range(4):
            closes = walk(seed, 320)
            for period in (20, 60, 200):
                found = backtest.entries(np.array([closes]).T, period)
                for i in range(period + 10, 320):
                    rules = [rule for rule in granville.signals(closes[:i + 1], period)["rules"] if rule <= 3]
                    self.assertEqual([rule for rule in (1, 2, 3) if found[rule][i, 0]], rules)
        prices = np.array([[100.0, 101.0, 102.0, 103.0, 104.0]]).T
        ahead = backtest.forward(prices, 2)[:, 0]
        self.assertAlmostEqual(ahead[0], (103 / 101 - 1) * 100)  # bought at the next close
        self.assertTrue(np.isnan(ahead[2:]).all())
        prices[3] = 50.0
        self.assertTrue(np.isnan(backtest.forward(prices, 2)[0, 0]))

    def test_track_record_comes_from_the_stored_backtest(self):
        self.assertGreater(granville.track_record(2, 200)["訊號次數"], 100)
        self.assertIsNone(granville.track_record(9, 200))
        self.assertIsNone(granville.track_record(2, 200, path="missing.json"))

    def test_signal_and_track_record_are_always_stated(self):
        book = EvidenceBook(NOW.date())
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "s.sqlite3")
            state_store.import_browser({"holdings": [{"symbol": "OWN.TW", "name": "已持有", "qty": 1, "cost": 1}], "sltp": {}, "watchlist": []}, path)
            tools = Toolbox(book, "葛蘭碧", None, None, state_path=path)
            replies = iter([{"tool_calls": [{"function": {"name": "scan_granville", "arguments": {}}}]}, {"content": "好"}] + [{"content": '{"claims":[]}'}] * 2)
            pool = [{"symbol": "AAA.TW", "name": "甲公司"}, {"symbol": "OWN.TW", "name": "已持有"}]
            with mock.patch.object(granville, "pool", return_value=pool), mock.patch.object(granville, "history", side_effect=lambda symbols, fetch: {s: dated(recovered()) for s in symbols}):
                result = runner.run("用葛蘭碧法則找股票", tools, book, chat=lambda *a, **k: next(replies))
        text = " ".join(claim["text"] for claim in result["claims"])
        self.assertEqual(result["removed"], [])
        for part in ("甲公司收盤", "買 2", "贏過同批股票平均", "沒有湊滿 3 檔"):
            self.assertIn(part, text)
        self.assertNotIn("已持有", text)

    def test_unfinished_bar_is_not_a_close(self):
        rows = dated([1.0, 2.0])
        self.assertEqual(len(granville.finished(rows, NOW)), 2)
        self.assertEqual(len(granville.finished(rows, NOW.replace(hour=13))), 1)


if __name__ == "__main__":
    unittest.main()
