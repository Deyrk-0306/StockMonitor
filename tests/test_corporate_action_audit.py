import copy
import unittest
from datetime import datetime, timezone, timedelta

from scripts import corporate_action_audit as store


def split(day="2025-06-18", numerator=4, denominator=1):
    stamp = int(datetime.fromisoformat(day + "T09:00:00+08:00").timestamp())
    return {"kind": "splits", "timestamp": stamp, "numerator": numerator, "denominator": denominator}


class CorporateActionAuditTests(unittest.TestCase):
    def audit(self, events, **kwargs):
        return store.audit("0050.TW", events, window_start="2024-10-21", window_end="2026-10-20", **kwargs)

    def test_known_case_traceable_and_detached(self):
        facts = store.verified_records()
        self.assertEqual(facts[0]["numerator"], 4)
        self.assertEqual(facts[0]["comparison_date"], "2025-06-18")
        self.assertEqual(facts[0]["nav_operation_date"], "2025-06-11")
        self.assertIsNone(facts[0]["ex_date"])
        self.assertTrue(all(source["url"].startswith("https://www.twse.com.tw/") for source in facts[0]["sources"]))
        facts[0]["numerator"] = 9
        self.assertEqual(store.verified_records()[0]["numerator"], 4)

    def test_same_ratio_and_date_match_without_global_certification(self):
        events = [split(numerator=8, denominator=2)]
        before = copy.deepcopy(events)
        result = self.audit(events, source_status="live")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(events, before)
        self.assertFalse(result["backtest_eligible"])
        self.assertFalse(result["adjustments_applied"])
        self.assertFalse(result["complete_event_history"])

    def test_ratio_inverse_is_conflict_not_equivalent(self):
        result = self.audit([split(numerator=1, denominator=4)])
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["records"][0]["reason"], "ratio_conflict_at_trading_date_anchor")

    def test_operational_or_claimed_ex_date_not_first_trading_day(self):
        event = split("2025-06-11")
        event["date_basis"] = "ex_date"
        result = self.audit([event])
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["records"][0]["reason"], "date_semantics_need_review")
        self.assertEqual(result["records"][0]["observed"][0]["date"], "2025-06-11")

    def test_no_event_is_not_source_failure_or_unknown_coverage(self):
        self.assertEqual(self.audit([])["status"], "missing_source_event")
        for events, status in [(None, "available"), ([], "stale"), ([], "unavailable"), ([], "missing")]:
            with self.subTest(events=events, status=status):
                self.assertEqual(self.audit(events, source_status=status)["status"], "source_unavailable")
        self.assertEqual(store.audit("0050.TW", [])["status"], "coverage_unknown")
        result = store.audit("0050.TW", [], window_start="2025-10-23", window_end="2026-10-23")
        self.assertEqual(result["status"], "out_of_scope")

    def test_other_symbol_and_dividends_do_not_claim_verified_absence(self):
        self.assertEqual(store.audit("2330.TW", [])["status"], "out_of_scope")
        event = split()
        event["kind"] = "dividends"
        self.assertEqual(self.audit([event])["status"], "missing_source_event")

    def test_invalid_payloads_fail_closed(self):
        for event in [split(numerator=0), split(denominator=True), split(numerator=float("nan")), {"kind": "splits", "timestamp": "2025-06-18"}]:
            with self.subTest(event=event), self.assertRaises(ValueError):
                self.audit([event])
        for args in [{"window_start": "2025-01-01"}, {"window_start": "2026-01-01", "window_end": "2025-01-01"}, {"source_status": "unknown"}]:
            with self.assertRaises(ValueError):
                store.audit("0050.TW", [], **args)

    def test_observation_uses_taipei_date_not_utc_date(self):
        event = split()
        event["timestamp"] = int(datetime(2025, 6, 17, 17, tzinfo=timezone.utc).timestamp())
        self.assertEqual(self.audit([event])["status"], "matched")


if __name__ == "__main__":
    unittest.main()
