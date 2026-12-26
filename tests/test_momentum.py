import json
import os
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta

from scripts import state_store
from scripts.agent import momentum
from scripts.agent.evidence import EvidenceBook
from scripts.agent.granville import TAIPEI
from scripts.agent.runner import run
from scripts.agent.tools import Toolbox

CODES = [str(1101 + i) for i in range(1200)]
FLAT = [100.0] * 24


def at(text):
    return datetime.fromisoformat(text).replace(hour=18, tzinfo=TAIPEI)


class World:
    """Fake public sources. Company 1101's revenue jumps in November 2026."""

    def __init__(self):
        self.asked, self.down, self.end, self.after = [], False, date(2026, 12, 24), {}

    def get(self, url, timeout=30):
        self.asked.append(url)
        if self.down:
            raise momentum.SourceError("官方來源暫時無法讀取")
        if "t21sc03" in url:
            market, year, month = re.search(r"t21/(\w+)/t21sc03_(\d+)_(\d+)_0", url).groups()
            position = (int(year) + 1911) * 12 + int(month) - 2025 * 12
            half = CODES[:600] if market == "sii" else CODES[600:]
            return "".join(f"<tr align=right><td>{c}</td><td>公司</td><td>{900000 if i == 0 and position >= 22 else 100000 + position * i:,.0f}</td><td>1</td><td>1</td><td>1</td><td>1</td></tr>" for i, c in zip(range(0 if market == "sii" else 600, 1200), half)).encode("cp950")
        listed = "twse" in url
        code, value = ("Code", "TradeValue") if listed else ("SecuritiesCompanyCode", "TransactionAmount")
        return json.dumps([{code: c, value: str(10 ** 9 - i)} for i, c in enumerate(CODES) if (i < 600) == listed]).encode()

    def fetch(self, url):
        symbol = re.search(r"chart/([^?]+)", url)[1]
        days = [self.end - timedelta(days=n) for n in range(320)][::-1]
        closes = [50 + n * 0.1 for n in range(320)]
        for n, day in enumerate(days):
            if day > date(2026, 12, 24):
                closes[n] = closes[n - 1] * self.after.get(symbol, 1.001)
        stamps = [int(datetime(d.year, d.month, d.day, 9, tzinfo=TAIPEI).timestamp()) for d in days]
        return {"chart": {"result": [{"timestamp": stamps, "indicators": {"quote": [{"close": closes, "volume": [1000] * 320}], "adjclose": [{"adjclose": closes}]}}]}}


class RuleTests(unittest.TestCase):
    def test_features_by_hand(self):
        revenue = [100.0] * 21 + [200.0] * 3
        closes = [100.0] * 250 + [95.0]
        self.assertEqual({k: round(v, 6) for k, v in momentum.features(closes, revenue).items()}, {"growth": 1.0, "peak": 200 * 3 / (200 * 2 + 100), "speedup": 1.0, "high": 0.95})

    def test_incomplete_or_broken_data_is_not_ranked(self):
        good = [100.0] * 251
        self.assertIsNotNone(momentum.features(good, FLAT))
        for closes, revenue in ((good[1:], FLAT), (good, FLAT[1:]), (good, [None] + FLAT[1:]), (good, [0.0] + FLAT[1:]), (good[:-1] + [120.0], FLAT)):
            self.assertIsNone(momentum.features(closes, revenue))

    def test_equal_values_share_a_rank(self):
        rows = [{"symbol": s, "growth": 1.0, "peak": 1.0, "speedup": 1.0, "high": h} for s, h in (("A", 1.0), ("B", 1.0), ("C", 0.5))]
        self.assertEqual([(row["symbol"], row["score"]) for row in momentum.rank(rows)], [("A", 62.5), ("B", 62.5), ("C", 25.0)])

    def test_only_published_revenue_is_used(self):
        self.assertEqual([momentum.period_of(date(*day)) for day in ((2026, 12, 10), (2026, 12, 11), (2026, 1, 5), (2026, 1, 31))], ["2026-10", "2026-11", "2025-11", "2025-12"])
        self.assertEqual((momentum.months_to("2026-02")[0], momentum.months_to("2026-02")[-1], len(momentum.months_to("2026-02"))), ("2024-03", "2026-02", 24))


class MonthlyTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path, self.research = (os.path.join(self.folder.name, name) for name in ("s.sqlite3", "r.sqlite3"))
        self.world, self.job = World(), momentum.Monthly()

    def start(self, day):
        return self.job.start(self.world.fetch, path=self.path, research_path=self.research, now=at(day), get=self.world.get, wait=True)

    def test_one_list_a_month_then_a_fixed_result(self):
        first = self.start("2026-12-26")
        self.assertEqual((first["status"], first["period"], first["as_of"], len(first["items"]), first["error"]), ("done", "2026-11", "2026-12-24", 30, None))
        self.assertEqual(first["items"][0]["symbol"], "1101.TW")
        self.assertNotIn("universe", first)
        self.assertIsNone(first["history"][0]["outcome"])
        asked = len(self.world.asked)
        self.start("2026-12-27")
        self.assertEqual(len(self.world.asked), asked)

        picks = {row["symbol"] for row in first["items"]}
        self.world.end, self.world.after = date(2027, 1, 4), {symbol: 1.01 for symbol in picks}
        weekly = self.start("2027-01-04")["history"][0]["outcome"]
        self.assertEqual((weekly["final"], weekly["through"], weekly["beat_average"], weekly["counted"]), (False, "2027-01-04", 30, 30))
        self.assertAlmostEqual(weekly["list_pct"], round((1.01 ** 10 - 1 - momentum.COST) * 100, 2))
        self.assertAlmostEqual(weekly["etf_pct"], round((1.001 ** 10 - 1) * 100, 2))

        self.world.end = date(2027, 1, 12)
        following = self.start("2027-01-12")
        self.assertEqual([row["period"] for row in following["history"]], ["2026-12", "2026-11"])
        self.assertTrue(following["history"][1]["outcome"]["final"])
        self.assertEqual({row["symbol"] for row in momentum.records(self.path)[1]["items"]}, picks)

    def test_an_outage_makes_no_list_and_keeps_the_old_one(self):
        self.world.down = True
        failed = self.start("2026-12-26")
        self.assertEqual((failed["status"], failed["updating"]), ("error", False))
        self.assertIn("月營收", failed["error"])
        self.world.down = False
        self.assertEqual(self.start("2026-12-26")["status"], "done")
        self.world.down = True
        later = self.start("2027-01-12")
        self.assertEqual((later["period"], later["outdated"]), ("2026-11", True))
        self.assertTrue(later["error"])

    def test_limit_up_entry_is_not_counted(self):
        self.start("2026-12-26")
        record = momentum.records(self.path)[0]
        symbol = record["items"][0]["symbol"]
        self.world.end, self.world.after = date(2026, 12, 30), {symbol: 1.099}
        result = momentum.outcome(record, momentum.price_history(record["universe"] + ["0050.TW"], self.world.fetch, at("2026-12-30")))
        self.assertEqual((result["locked"], result["counted"]), (1, 29))

    def test_agent_states_the_list_and_its_limits_itself(self):
        state_store.import_browser({"holdings": [{"symbol": "1101.TW", "name": "台泥", "qty": 1, "cost": 1}], "sltp": {}, "watchlist": []}, self.path)
        self.start("2026-12-26")
        book = EvidenceBook(date(2026, 12, 26))
        tools = Toolbox(book, "推薦我一檔新股票", None, None, state_path=self.path, research_path=self.research)
        replies = iter([{"tool_calls": [{"function": {"name": "monthly_list", "arguments": {}}}]}, {"content": "好"}] + [{"content": '{"claims":[]}'}] * 2)
        result = run("推薦我一檔新股票", tools, book, chat=lambda *a, **k: next(replies))
        text = " ".join(row["text"] for row in result["claims"])
        self.assertEqual(result["removed"], [])
        for part in ("名單第 1 名", "你已持有", "分散買 30 檔", "單檔只有"):
            self.assertIn(part, text)

    def test_agent_cannot_turn_one_name_into_a_tip(self):
        self.start("2026-12-26")
        book = EvidenceBook(date(2026, 12, 26))
        tools = Toolbox(book, "推薦我一檔新股票", None, None, state_path=self.path, research_path=self.research)
        tip = '{"claims":[{"kind":"advice","text":"可考慮短期買進 1101.TW","evidence":["E1"]},{"kind":"fact","text":"1101.TW 值得買進","evidence":["E1"]},{"kind":"fact","text":"1101.TW 名次第 1","evidence":["E1"]}]}'
        replies = iter([{"tool_calls": [{"function": {"name": "monthly_list", "arguments": {}}}]}, {"content": "好"}, {"content": tip}])
        result = run("推薦我一檔新股票", tools, book, chat=lambda *a, **k: next(replies))
        text = " ".join(row["text"] for row in result["claims"])
        self.assertNotRegex(text, "短期買進|值得買進")
        self.assertIn("名次第 1", text)
        self.assertIn("整組看", text)
        self.assertEqual(len(result["removed"]), 2)

    def test_requests_never_contain_holdings(self):
        state_store.import_browser({"holdings": [{"symbol": "SECRET.TW", "name": "x", "qty": 77123, "cost": 1}], "sltp": {}, "watchlist": []}, self.path)
        self.start("2026-12-26")
        self.assertFalse([url for url in self.world.asked if "SECRET" in url or "77123" in url])


if __name__ == "__main__":
    unittest.main()
