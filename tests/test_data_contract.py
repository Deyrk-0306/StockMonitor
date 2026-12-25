import json
import math
import os
import unittest
from datetime import datetime


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VALID_STATUSES = {"live", "partial", "cache", "unavailable"}


def load_json(filename):
    with open(os.path.join(PROJECT_ROOT, filename), "r", encoding="utf-8") as handle:
        return json.load(handle)


class DataContractTests(unittest.TestCase):
    def test_portfolio_cache_has_consistent_shape(self):
        data = load_json("tests/fixtures/portfolio.json")
        self.assertIn(data.get("status"), VALID_STATUSES)
        self.assertIn(data.get("snapshot_status"), VALID_STATUSES)
        self.assertIn(data.get("fx_rates", {}).get("status"), VALID_STATUSES)

        holdings = data.get("holdings")
        self.assertIsInstance(holdings, list)
        symbols = [holding.get("symbol") for holding in holdings]
        self.assertTrue(all(isinstance(symbol, str) and symbol for symbol in symbols))
        self.assertEqual(len(symbols), len(set(symbols)))

        for timestamp_key in ("fetched_at", "refresh_attempted_at"):
            value = data.get(timestamp_key)
            if value is not None:
                datetime.fromisoformat(value.replace("Z", "+00:00"))

        rate = data.get("fx_rates", {}).get("usd_twd")
        if rate is not None:
            self.assertTrue(math.isfinite(rate) and rate > 0)

        for holding in holdings:
            for key in ("cost", "qty"):
                value = holding.get(key)
                self.assertIsInstance(value, (int, float))
                self.assertTrue(math.isfinite(value) and value >= 0)
            for key in ("price", "market_value", "pnl_total", "pnl_pct"):
                value = holding.get(key)
                if value is not None:
                    self.assertIsInstance(value, (int, float))
                    self.assertTrue(math.isfinite(value))

    def test_dividend_symbols_belong_to_portfolio(self):
        data = load_json("tests/fixtures/portfolio.json")
        dividends = load_json("tests/fixtures/dividend.json")
        self.assertIn(dividends.get("status"), VALID_STATUSES)
        self.assertEqual(dividends.get("schema_version"), 2)
        for timestamp_key in ("fetched_at", "refresh_attempted_at"):
            value = dividends.get(timestamp_key)
            if value is not None:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
        portfolio_symbols = {holding["symbol"] for holding in data["holdings"]}
        dividend_data = dividends.get("data", {})
        self.assertIsInstance(dividend_data, dict)
        self.assertTrue(set(dividend_data).issubset(portfolio_symbols))
        for symbol, entry in dividend_data.items():
            self.assertIn(entry.get("status"), VALID_STATUSES, symbol)
            self.assertIsInstance(entry.get("dividends"), list, symbol)
            self.assertEqual(entry.get("yield_basis"), "trailing_12_months", symbol)
            for key in ("annual_total", "last_amount", "yield_pct"):
                value = entry.get(key)
                if value is not None:
                    self.assertIsInstance(value, (int, float), f"{symbol}.{key}")
                    self.assertTrue(math.isfinite(value) and value >= 0, f"{symbol}.{key}")


if __name__ == "__main__":
    unittest.main()
