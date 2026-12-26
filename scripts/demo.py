"""Fills an empty demo folder with fictional holdings. Used by demo.bat; never touches real data."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts import state_store  # noqa: E402

HOLDINGS = [("2330.TW", "台積電", 200, 1850), ("0050.TW", "元大台灣50", 3000, 78), ("2603.TW", "長榮", 1000, 205), ("2412.TW", "中華電", 1000, 140), ("2891.TW", "中信金", 5000, 52),
            ("NVDA", "輝達", 60, 185), ("AAPL", "蘋果", 15, 262), ("VOO", "標普 500 ETF", 10, 640)]


def seed(path=None):
    if not os.environ.get("STOCKMONITOR_DEMO") or not os.environ.get("STOCKMONITOR_STATE_DIR"):
        raise SystemExit("示範資料只能寫入示範資料夾，請用 demo.bat 啟動")
    if state_store.read(path)["initialized"]:
        return False
    state_store.import_browser({"holdings": [{"symbol": symbol, "name": name, "qty": qty, "cost": cost} for symbol, name, qty, cost in HOLDINGS],
                                "sltp": {"2330.TW": {"slPrice": 1700, "tpPrice": 2600}}, "watchlist": ["2454.TW", "2308.TW"]}, path)
    return True


if __name__ == "__main__":
    seed()
