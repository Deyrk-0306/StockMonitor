import copy
import os
import tempfile
import unittest
from contextlib import closing
from unittest import mock

from scripts import institutional_store as store, research_store


def twse(day="20261022", code="2330", foreign="1,234", trust="0"):
    return {"stat": "OK", "date": day, "hints": "單位：股",
            "fields": ["證券代號", "證券名稱", *store.TWSE_FIELDS.values()],
            "data": [[code, "台積電", foreign, "-2", trust, "--", "1,232"]]}


def tpex(day="1151022", code="6488"):
    row = {"Date": day, "SecuritiesCompanyCode": code, "CompanyName": "環球晶"}
    row.update(dict(zip(store.TPEX_FIELDS.values(), ["-1234", "2", "0", "--", "-1232"])))
    return [row]


class InstitutionalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "research.sqlite3")

    def test_two_market_units_sign_zero_and_missing(self):
        day, rows = store.normalize("TWSE", twse())
        self.assertEqual(day, "2026-10-22")
        self.assertEqual(rows[0]["symbol"], "2330.TW")
        self.assertEqual(rows[0]["values"]["foreign_ex_dealers"], 1234)
        self.assertEqual(rows[0]["values"]["foreign_dealers"], -2)
        self.assertEqual(rows[0]["values"]["trust"], 0)
        self.assertIsNone(rows[0]["values"]["dealer"])
        day, rows = store.normalize("TPEx", tpex())
        self.assertEqual(day, "2026-10-22")
        self.assertEqual(rows[0]["symbol"], "6488.TWO")
        self.assertEqual(rows[0]["values"]["foreign_ex_dealers"], -1234)

    def test_malformed_sources_rejected(self):
        cases = []
        for key, value in [("stat", "很抱歉"), ("hints", "單位：張"), ("date", "20260230"), ("data", [])]:
            item = twse()
            item[key] = value
            cases.append(("TWSE", item))
        for value in ["NaN", "Infinity", "1.5", True, "abc"]:
            cases.append(("TWSE", twse(foreign=value)))
        missing = tpex()
        del missing[0][store.TPEX_FIELDS["trust"]]
        cases.extend([("TPEx", missing), ("TPEx", tpex()+tpex(day="1151021", code="3105")), ("TPEx", tpex()+tpex()), ("TWSE", twse(code="../x"))])
        for market, payload in cases:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                store.normalize(market, payload)

    def test_immutable_versions_reversion_and_history(self):
        self.assertFalse(store.profile("2330.TW", path=self.path)["ready"])
        first = store.save_snapshot("TWSE", twse(), path=self.path, fetched_at="2026-10-22T08:00:00+00:00")
        same = store.save_snapshot("TWSE", twse(), path=self.path, fetched_at="2026-10-22T08:01:00+00:00")
        self.assertFalse(same["changed"])
        self.assertEqual(first["snapshot_id"], same["snapshot_id"])
        changed = store.save_snapshot("TWSE", twse(foreign="500"), path=self.path, fetched_at="2026-10-22T08:02:00+00:00")
        self.assertNotEqual(first["snapshot_id"], changed["snapshot_id"])
        store.save_snapshot("TWSE", twse(), path=self.path, fetched_at="2026-10-22T08:03:00+00:00")
        store.save_snapshot("TWSE", twse(day="20261020", foreign="-10"), path=self.path)
        result = store.profile("2330.TW", path=self.path)
        self.assertTrue(result["ready"])
        self.assertEqual(result["unit"], "shares")
        self.assertEqual(result["current"]["values"]["foreign_ex_dealers"], 1234)
        self.assertEqual(result["current"]["source"]["snapshot_id"], first["snapshot_id"])
        self.assertEqual([day["reported_date"] for day in result["history"]], ["2026-10-22", "2026-10-20"])
        self.assertFalse(result["backtest_eligible"])
        with closing(research_store._connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM institutional_snapshots").fetchone()[0], 3)

    def test_latest_company_absence_not_replaced_by_old_row(self):
        store.save_snapshot("TWSE", twse(day="20261021"), path=self.path)
        store.save_snapshot("TWSE", twse(code="2317"), path=self.path)
        result = store.profile("2330.TW", path=self.path)
        self.assertFalse(result["ready"])
        self.assertEqual(result["status"], "company_not_in_source")
        self.assertIsNone(result["current"]["values"])

    def test_update_success_request_and_failed_cache_preservation(self):
        session = mock.Mock()
        session.get.return_value.json.return_value = twse()
        updated = store.update_market("TWSE", path=self.path, requested_date="2026-10-22", session=session)
        self.assertTrue(updated["ok"])
        self.assertEqual(session.get.call_args.kwargs["params"]["date"], "20261022")
        before = copy.deepcopy(store.profile("2330.TW", path=self.path))
        session.get.side_effect = TimeoutError("secret never echoed")
        failed = store.update_market("TWSE", path=self.path, requested_date="2026-10-22", session=session)
        self.assertFalse(failed["ok"])
        self.assertNotIn("secret", str(failed))
        self.assertEqual(before, store.profile("2330.TW", path=self.path))
        session.get.side_effect = None
        session.get.return_value.json.return_value = twse(day="20261021")
        self.assertFalse(store.update_market("TWSE", path=self.path, requested_date="2026-10-22", session=session)["ok"])
        self.assertEqual(before, store.profile("2330.TW", path=self.path))

    def test_a_day_without_trading_steps_back_but_a_requested_day_does_not(self):
        session, closed = mock.Mock(), {"stat": "很抱歉，沒有符合條件的資料!"}
        asked = []
        def get(_url, params, timeout):
            asked.append(params["date"])
            reply = mock.Mock()
            reply.json.return_value = twse(day=params["date"]) if len(asked) == 3 else closed
            return reply
        session.get.side_effect = get
        updated = store.update_market("TWSE", path=self.path, session=session)
        self.assertTrue(updated["ok"])
        self.assertEqual(updated["reported_date"].replace("-", ""), asked[2])
        self.assertEqual(len(set(asked)), 3)
        asked.clear()
        self.assertFalse(store.update_market("TWSE", path=self.path, requested_date="2026-10-25", session=session)["ok"])
        self.assertEqual(asked, ["20261025"])

    def test_tpex_latest_endpoint_and_input_validation(self):
        session = mock.Mock()
        session.get.return_value.json.return_value = tpex()
        self.assertTrue(store.update_market("TPEx", path=self.path, session=session)["ok"])
        self.assertIsNone(session.get.call_args.kwargs["params"])
        self.assertTrue(store.profile("6488.TWO", path=self.path)["ready"])
        with self.assertRaises(ValueError):
            store.update_market("TPEx", requested_date="2026-10-22")
        for symbol in ["AAPL", "../../secret", "2330"]:
            with self.assertRaises(ValueError):
                store.profile(symbol, path=self.path)
        for limit in [True, 0, 61, "20"]:
            with self.assertRaises(ValueError):
                store.profile("2330.TW", limit=limit, path=self.path)


if __name__ == "__main__":
    unittest.main()
