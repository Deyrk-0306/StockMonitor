import copy
import unittest
from unittest import mock

from scripts import ledger_market_refresh as service, ledger_store


class LedgerMarketRefreshTests(unittest.TestCase):
    def profile(self):
        return {"revision": "a"*64, "positions": [{"symbol": "TEST"+str(i), "quantity": "999", "cost_basis": "PRIVATE_COST"} for i in range(18)], "note": "PRIVATE_NOTE"}

    def test_consent_revision_and_batch_validate_before_source_access(self):
        profile = self.profile()
        with mock.patch.object(ledger_store, "profile", return_value=profile), mock.patch.object(service.market_store, "get_chart") as source:
            for revision, offset, consent in [("a"*64, 0, False), ("a"*64, True, True), ("a"*64, 1, True), ("a"*64, 40, True), ("wrong", 0, True)]:
                with self.assertRaises(ValueError):
                    service.refresh(revision, offset, consent, mock.Mock())
            with self.assertRaises(ledger_store.Conflict):
                service.refresh("b"*64, 0, True, mock.Mock())
            source.assert_not_called()

    def test_only_selected_public_symbols_are_sent_to_chart_service(self):
        profile = self.profile()
        original = copy.deepcopy(profile)
        fetch = mock.Mock()
        with mock.patch.object(ledger_store, "profile", return_value=profile), mock.patch.object(service.market_store, "get_chart", return_value={"cache": {"status": "live", "fetched_at": "now", "snapshot_id": 1}}) as source:
            result = service.refresh(profile["revision"], 8, True, fetch)
        self.assertEqual(source.call_count, 8)
        self.assertCountEqual([call.args[0] for call in source.call_args_list], ["TEST"+str(i) for i in range(8,16)])
        self.assertTrue(all(call.args[1:] == ("3mo", "1d", fetch) for call in source.call_args_list))
        self.assertNotIn("PRIVATE", str(result))
        self.assertEqual(result["next_offset"], 16)
        self.assertEqual(profile, original)

    def test_failure_retains_status_and_changed_ledger_does_not_mix_versions(self):
        profile = self.profile()
        with mock.patch.object(ledger_store, "profile", side_effect=[profile, {**profile, "revision": "b"*64}]), mock.patch.object(service.market_store, "get_chart", side_effect=OSError("source failure")):
            result = service.refresh(profile["revision"], 16, True, mock.Mock())
        self.assertTrue(result["ledger_changed"])
        self.assertEqual(result["status"], "partial_or_failed")
        self.assertEqual(len(result["results"]), 2)
        self.assertIsNone(result["next_offset"])
        self.assertTrue(all(r["status"] == "failed_or_missing" for r in result["results"]))
