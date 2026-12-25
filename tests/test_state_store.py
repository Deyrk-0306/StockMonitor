import os
import tempfile
import unittest

from scripts import state_store as store

ROW = {"symbol": "2330.tw", "name": "台積電", "qty": 10, "cost": 1000, "note": "x", "price": 9}


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "s", "state.sqlite3")

    def tearDown(self):
        self.dir.cleanup()

    def seed(self):
        return store.import_browser({"holdings": [ROW], "sltp": {"2330.TW": {"slPrice": 900}}, "watchlist": ["MSFT"]}, self.path)

    def test_import_happens_once_and_drops_market_fields(self):
        self.assertFalse(store.read(self.path)["initialized"])
        state = self.seed()
        self.assertEqual((state["revision"], state["holdings"][0]["symbol"]), (1, "2330.TW"))
        self.assertNotIn("price", state["holdings"][0])
        with self.assertRaises(store.Conflict):
            self.seed()

    def test_stale_revision_is_rejected_and_undo_restores(self):
        self.seed()
        state = store.replace("watchlist", ["MSFT", "nvda"], 1, path=self.path)
        self.assertEqual(state["watchlist"], ["MSFT", "NVDA"])
        with self.assertRaises(store.Conflict):
            store.replace("watchlist", [], 1, path=self.path)
        state = store.undo(2, self.path)
        self.assertEqual((state["revision"], state["watchlist"]), (3, ["MSFT"]))

    def test_invalid_values_never_write(self):
        self.seed()
        for kind, value in (("holdings", [{**ROW, "qty": float("nan")}]), ("holdings", [{**ROW, "qty": True}]), ("holdings", [ROW, ROW]), ("holdings", [{**ROW, "cost": -1}]),
                            ("sltp", {"2330.TW": {"slPrice": 10, "tpPrice": 5}}), ("sltp", {"2330.TW": {"x": 1}}), ("watchlist", ["<b>"]), ("other", [])):
            with self.subTest(kind=kind, value=value), self.assertRaises(ValueError):
                store.replace(kind, value, 1, path=self.path)
        self.assertEqual(store.read(self.path)["revision"], 1)
