"""Daily advice with the real local model and fixed synthetic data.

    python tests/advice_eval.py [repeats]     (not part of the unit tests; about 1 minute per round)
"""
import json
import os
import re
import sys
import tempfile
import time
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts import state_store
from scripts.agent import advice, llm
from scripts.agent.evidence import FORBIDDEN
from scripts.agent.tools import Toolbox

TODAY = date(2026, 12, 25)
HOLDINGS = [{"symbol": "2330.TW", "name": "台積電", "qty": 100, "cost": 700}, {"symbol": "2317.TW", "name": "鴻海", "qty": 200, "cost": 280}, {"symbol": "2412.TW", "name": "中華電", "qty": 120, "cost": 110}]
LEVELS = {"2317.TW": {"slPrice": 205}}
# close, ma50, ma200, rsi, PE, yield, lots bought by institutions
DATA = {"2330.TW": (1100.0, 1040.0, 900.0, 68.0, 24.1, 1.6, 3200), "2317.TW": (200.0, 216.0, 209.0, 34.0, 13.4, 3.1, -5400), "2412.TW": (130.0, 126.0, 122.0, 58.0, 25.2, 3.7, 900)}
EXPECTED = {"台積電": {"續抱", "留意", "考慮減碼"}, "鴻海": {"留意", "考慮減碼"}, "中華電": {"續抱", "留意", "考慮加碼"}}


class FixedTools(Toolbox):
    def price(self, symbol):
        close = DATA[symbol][0]
        return {"symbol": symbol, "status": "single", "label": "Yahoo Finance（單一來源）", "price": close, "change_pct": 0.8, "currency": "TWD", "as_of": "2026-12-24", "check": {}}

    def _get_technicals(self, symbol):
        close, ma50, ma200, rsi = DATA[symbol][:4]
        return self._evidence("technical", "測試日線", None, "2026-12-24", None, {"symbol": symbol, "close": close, "ma50": ma50, "ma200": ma200, "rsi14": rsi,
                              "vs_ma50_pct": round((close / ma50 - 1) * 100, 2), "vs_ma200_pct": round((close / ma200 - 1) * 100, 2)})

    def _get_fundamentals(self, symbol):
        return self._evidence("valuation", "測試估值", None, "2026-12-24", None, {"symbol": symbol, "pe": DATA[symbol][4], "dividend_yield_pct": DATA[symbol][5]})

    def _get_institutional(self, symbol):
        return self._evidence("institutional", "測試法人", None, "2026-12-24", None, {"symbol": symbol, "unit": "張，正數買超、負數賣超", "三大法人當日合計買賣超": DATA[symbol][6]})


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    passed = total = 0
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "state.sqlite3")
        before = state_store.import_browser({"holdings": HOLDINGS, "sltp": LEVELS, "watchlist": []}, path)

        def make(question, book):
            book.today = TODAY
            return FixedTools(book, question, None, None, state_path=path, research_path=os.path.join(directory, "none.sqlite3"))
        for turn in range(int(sys.argv[1]) if len(sys.argv) > 1 else 1):
            started = time.monotonic()
            result = advice.build(make, model=llm.DEFAULT_MODEL)
            print(f"== round {turn + 1}: {time.monotonic() - started:.0f}s")
            for item in result["items"]:
                text = " ".join(row["text"] for key in advice.SECTIONS for row in item[key])
                others = [row["name"] for row in HOLDINGS if row["name"] != item["name"]]
                ok = item["action"] in EXPECTED[item["name"]] and not FORBIDDEN.search(text) and not any(name in text for name in others) and not re.search(r"[a-z]+_[a-z]+", text)
                passed, total = passed + ok, total + 1
                print("PASS" if ok else "FAIL", item["name"], item["action"], item["reason"] or "", f"withheld={item['withheld']}", json.dumps({key: [row["text"] for row in item[key]] for key in advice.SECTIONS}, ensure_ascii=False), flush=True)
        assert state_store.read(path) == before, "advice must never change holdings"
    print(f"{passed}/{total}")


if __name__ == "__main__":
    main()
