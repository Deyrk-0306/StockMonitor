import os
import tempfile
import unittest
from unittest import mock

from scripts import demo, state_store


class DemoTests(unittest.TestCase):
    def test_demo_never_writes_outside_its_own_folder(self):
        with mock.patch.dict(os.environ), self.assertRaises(SystemExit):
            os.environ.pop("STOCKMONITOR_STATE_DIR", None)
            os.environ["STOCKMONITOR_DEMO"] = "1"
            demo.seed()

    def test_demo_is_filled_once_and_keeps_later_edits(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"STOCKMONITOR_STATE_DIR": folder, "STOCKMONITOR_DEMO": "1"}):
            self.assertTrue(demo.seed())
            state = state_store.read()
            self.assertEqual(len(state["holdings"]), len(demo.HOLDINGS))
            state_store.replace("holdings", [], state["revision"])
            self.assertFalse(demo.seed())
            self.assertEqual(state_store.read()["holdings"], [])


if __name__ == "__main__":
    unittest.main()
