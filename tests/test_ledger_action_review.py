import copy
import unittest
from datetime import datetime

from scripts import ledger_action_review as review


class LedgerActionReviewTests(unittest.TestCase):
    def event(self, day="2026-10-20", new=4, old=1):
        return {"kind": "splits", "timestamp": int(datetime.fromisoformat(day+"T01:00:00+00:00").timestamp()), "numerator": new, "denominator": old}

    def source(self, events):
        return {"symbol": "2330.TW", "snapshot_id": 5, "fetched_at": "2026-10-28T00:00:00+00:00", "source_url": "https://query1.finance.yahoo.com/", "split_events": events}

    def records(self, new="4", old="1", day="2026-10-20"):
        return [{"id": "opening", "kind": "opening_position", "date": "2026-10-01", "currency": "TWD", "symbol": "2330.TW", "voided": False},
                {"id": "split", "kind": "split", "date": day, "currency": "TWD", "symbol": "2330.TW", "split_new": new, "split_old": old, "voided": False}]

    def test_exact_date_and_normalized_ratio_are_comparison_only_and_do_not_mutate(self):
        records, sources = self.records(), [self.source([self.event(new=8, old=2)])]
        before = copy.deepcopy((records, sources))
        report = review.compare(records, sources, today="2026-10-28")
        self.assertEqual(report["rows"][0]["status"], "same_date_ratio_needs_review")
        self.assertFalse(report["changes_applied"])
        self.assertFalse(report["complete_event_history"])
        self.assertEqual((records, sources), before)

    def test_same_day_ratio_conflict_and_voided_entry_is_not_a_match(self):
        records = self.records(new="2")
        result = review.compare(records, [self.source([self.event()])], today="2026-10-28")
        self.assertEqual(result["rows"][0]["status"], "ratio_conflict")
        records[-1]["voided"] = True
        self.assertEqual(review.compare(records, [self.source([self.event()])], today="2026-10-28")["rows"][0]["status"], "source_only_needs_review")

    def test_different_dates_are_not_silently_paired_and_source_absence_is_unknown(self):
        rows = review.compare(self.records(day="2026-10-21"), [self.source([self.event()])], today="2026-10-28")["rows"]
        self.assertEqual([r["status"] for r in rows], ["source_only_needs_review", "ledger_only_coverage_unknown"])
        self.assertEqual(review.compare(self.records(), [], today="2026-10-28")["rows"][0]["status"], "ledger_only_coverage_unknown")

    def test_before_opening_future_and_multiple_source_events_require_review(self):
        sources = [self.source([self.event("2026-09-30"), self.event("2026-10-29"), self.event(), self.event(new=2)])]
        statuses = {r["status"] for r in review.compare(self.records(), sources, today="2026-10-28")["rows"]}
        self.assertEqual(statuses, {"source_before_book_start", "future_source_event", "multiple_source_events_same_day"})

    def test_empty_is_not_certification_and_display_limit_is_explicit(self):
        result = review.compare([], [], today="2026-10-28")
        self.assertEqual(result["rows"], [])
        self.assertFalse(result["complete_event_history"])
        result = review.compare(self.records(), [self.source([self.event()]*90)], today="2026-10-28")
        self.assertEqual(len(result["rows"]), 80)
        self.assertEqual(result["total_observed_rows"], 90)
        self.assertTrue(result["truncated"])
        source = self.source([]); source["split_events_truncated"] = True
        self.assertTrue(review.compare([], [source], today="2026-10-28")["truncated"])


if __name__ == "__main__":
    unittest.main()
