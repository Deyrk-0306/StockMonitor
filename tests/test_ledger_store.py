import copy
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from scripts import ledger_store as ledger


def entry(kind="deposit", **values):
    return {"date": "2020-01-01", "kind": kind, "currency": "TWD", **values}


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "private.sqlite3")

    def preview(self, action, payload):
        return ledger.preview(action, payload, path=self.path)

    def commit(self, preview, **overrides):
        request = {k: preview[k] for k in ["action", "payload", "revision", "preview_id"]}
        return ledger.commit({**request, "consent": True, **overrides}, path=self.path)

    def add(self, kind="deposit", **values):
        return self.commit(self.preview("append", entry(kind, **values)))

    def test_empty_and_preview_are_read_only_not_default_portfolio(self):
        self.assertEqual(ledger.profile(path=self.path)["records"], [])
        p = self.preview("append", entry(amount="1000"))
        self.assertEqual(p["after"]["balances"]["TWD"]["cash"], "1000")
        self.assertEqual(p["before"]["balances"], {})
        self.assertFalse(os.path.exists(self.path))
        with self.assertRaises(ValueError):
            self.commit(p, consent=False)
        self.assertFalse(os.path.exists(self.path))

    def test_average_cost_fees_tax_cash_and_full_exit(self):
        self.add(amount="10000")
        self.add("buy", symbol="2330.TW", quantity="10", price="100", fees="10")
        self.add("buy", symbol="2330.TW", quantity="10", price="200", fees="10")
        result = self.add("sell", symbol="2330.TW", quantity="5", price="300", fees="5", taxes="5")
        self.assertEqual(result["balances"]["TWD"]["cash"], "8470")
        self.assertEqual(result["balances"]["TWD"]["realized_trading_pnl"], "735")
        self.assertEqual(result["positions"][0]["cost_basis"], "2265")
        self.assertEqual(result["positions"][0]["average_cost"], "151")
        result = self.add("sell", symbol="2330.TW", quantity="15", price="300")
        self.assertEqual(result["positions"][0]["quantity"], "0")
        self.assertEqual(result["positions"][0]["cost_basis"], "0")
        self.assertIsNone(result["positions"][0]["average_cost"])

    def test_dividends_standalone_fees_and_currencies_not_blended(self):
        self.add(amount="1000")
        self.add("dividend", symbol="2330.TW", amount="10.25")
        self.add("fee", amount="0.25")
        self.add("withdraw", amount="100")
        result = self.add(currency="USD", amount="30")
        self.assertEqual(result["balances"]["TWD"]["cash"], "910")
        self.assertEqual(result["balances"]["TWD"]["realized_trading_pnl"], "0")
        self.assertEqual(result["balances"]["TWD"]["dividends"], "10.25")
        self.assertEqual(result["balances"]["USD"]["cash"], "30")

    def test_no_short_or_negative_cash_and_backdated_replay(self):
        self.add(amount="1000", date="2020-02-01")
        for row in [entry("buy", symbol="2330.TW", quantity="1", price="100", date="2020-01-01"),
                    entry("buy", symbol="2330.TW", quantity="20", price="100"),
                    entry("sell", symbol="2330.TW", quantity="1", price="100"),
                    entry("withdraw", amount="1001"), entry("withdraw", currency="USD", amount="1")]:
            with self.assertRaises(ValueError):
                self.preview("append", row)
        self.assertEqual(ledger.profile(path=self.path)["record_count"], 1)

    def test_void_is_reversible_but_cannot_break_dependent_history(self):
        result = self.add(amount="1000")
        deposit_id = result["records"][0]["id"]
        result = self.add("buy", symbol="2330.TW", quantity="1", price="100")
        buy_id = result["records"][1]["id"]
        with self.assertRaises(ValueError):
            self.preview("void", {"id": deposit_id})
        result = self.commit(self.preview("void", {"id": buy_id}))
        self.assertEqual(result["active_count"], 1)
        self.assertEqual(result["record_count"], 2)
        self.assertTrue(result["records"][1]["voided"])
        self.assertEqual(self.commit(self.preview("unvoid", {"id": buy_id}))["active_count"], 2)

    def test_revision_payload_pin_and_double_commit(self):
        p = self.preview("append", entry(amount="100"))
        with self.assertRaises(ledger.Conflict):
            self.commit(p, payload=ledger.normalize_entry(entry(amount="200")))
        self.commit(p)
        with self.assertRaises(ledger.Conflict):
            self.commit(p)
        self.assertEqual(ledger.profile(path=self.path)["record_count"], 1)

    def test_concurrent_commits_only_one_revision_wins(self):
        self.add(amount="1000")
        p = self.preview("append", entry("withdraw", amount="100"))
        def run(_):
            try:
                self.commit(p)
                return "ok"
            except ledger.Conflict:
                return "conflict"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(run, range(2))), ["ok", "conflict"])

    def test_backup_merge_preserves_local_and_deduplicates_and_conflicts(self):
        self.add(amount="1000")
        backup = ledger.export_backup(path=self.path)
        old = copy.deepcopy(backup)
        self.add(amount="50")
        p = self.preview("restore", backup)
        self.assertEqual(p["changed_count"], 0)
        self.assertEqual(self.commit(p)["record_count"], 2)
        self.assertEqual(backup, old)
        backup["records"][0]["note"] = "changed"
        with self.assertRaises(ledger.Conflict):
            self.preview("restore", backup)

    def test_backup_restore_into_fresh_file_replays_exactly(self):
        self.add(amount="1000")
        self.add("buy", symbol="2330.TW", quantity="0.1", price="3.333333", fees="0.01")
        backup = ledger.export_backup(path=self.path)
        second_path = os.path.join(self.temp.name, "restored.sqlite3")
        p = ledger.preview("restore", backup, path=second_path)
        result = ledger.commit({**{k: p[k] for k in ["action", "payload", "revision", "preview_id"]}, "consent": True}, path=second_path)
        self.assertEqual(result, ledger.profile(path=self.path))

    def test_invalid_numbers_fields_dates_and_symbols_rejected(self):
        for value in [True, None, "NaN", "Infinity", "-1", "0", "0.0000001", "1e100", [], {}]:
            with self.assertRaises(ValueError, msg=str(value)):
                self.preview("append", entry(amount=value))
        for patch in [{"date": "2999-01-01"}, {"date": "2020-1-1"}, {"date": "2020-02-30"}, {"prompt": "secret"},
                      {"currency": "EUR"}, {"kind": {}}, {"currency": {}}, {"note": "x"*81}, {"symbol": "2330.TW"}, {"price": "1"}]:
            with self.assertRaises(ValueError):
                self.preview("append", entry(amount="100", **patch))
        for symbol in ["../secret", "<img>", "", "A A"]:
            with self.assertRaises(ValueError):
                self.preview("append", entry("buy", symbol=symbol, quantity="1", price="1"))

    def test_malformed_backup_and_duplicate_ids_are_rejected(self):
        self.add(amount="1000")
        backup = ledger.export_backup(path=self.path)
        for invalid in [{}, {"format": "portfolio", "records": []}, {**backup, "records": backup["records"]*2},
                        {**backup, "records": [{**backup["records"][0], "voided": "false"}]},
                        {**backup, "records": [{**backup["records"][0], "created_at": "yesterday"}]}]:
            with self.assertRaises(ValueError):
                self.preview("restore", invalid)

    def test_maximal_export_fits_import_and_http_limits(self):
        raw = ledger.normalize_entry(entry(amount="1", note="字"*80))
        records = [{**raw, "id": f"{i:032x}", "created_at": "2020-01-01T00:00:00+00:00", "voided": False} for i in range(ledger.MAX_RECORDS)]
        backup = {"format": ledger.FORMAT, "exported_at": "2020-01-01T00:00:00+00:00", "records": records}
        self.assertLess(len(json.dumps(backup, ensure_ascii=False, indent=2).encode()), 220*1024)
        p = self.preview("restore", backup)
        self.commit(p)
        with self.assertRaises(ValueError):
            self.preview("append", entry(amount="1"))

    def test_duplicate_economic_entries_warn_without_silently_dropping_real_trades(self):
        self.add(amount="1000.0", note="first")
        p = self.preview("append", entry(amount="1000.00", note="second"))
        self.assertEqual(p["possible_duplicate_count"], 1)
        self.assertEqual(p["changed_count"], 1)
        self.assertEqual(self.commit(p)["record_count"], 2)

    def test_cash_plus_remaining_cost_reconciles_to_contributions_and_realized_cash_items(self):
        from decimal import Decimal
        self.add(amount="10000")
        self.add("buy", symbol="2330.TW", quantity="7", price="3.333333", fees="0.1")
        self.add("sell", symbol="2330.TW", quantity="3", price="4.111111", fees="0.1", taxes="0.05")
        self.add("dividend", symbol="2330.TW", amount="0.25")
        result = self.add("fee", amount="0.05")
        b = {k: Decimal(v) for k, v in result["balances"]["TWD"].items()}
        lhs = b["cash"] + Decimal(result["positions"][0]["cost_basis"]) - b["deposits"] + b["withdrawals"]
        rhs = b["realized_trading_pnl"] + b["dividends"] - b["standalone_fees"]
        self.assertLessEqual(abs(lhs-rhs), Decimal("0.000001"))

    def test_opening_stock_does_not_spend_cash_or_invent_profit(self):
        result = self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        b = result["balances"]["TWD"]
        self.assertEqual(b["cash"], "0")
        self.assertEqual(b["deposits"], "0")
        self.assertEqual(b["realized_trading_pnl"], "0")
        self.assertEqual(b["opening_cost_basis"], "1000")
        self.assertEqual(result["positions"][0]["average_cost"], "100")
        self.assertEqual(result["history_scope"]["opening_date"], "2020-01-01")
        self.assertEqual(result["history_scope"]["opening_cash_currencies"], [])
        self.assertEqual(result["history_scope"]["opening_position_counts"], {"TWD": 1})
        self.assertIn("不是區間績效", result["history_scope"]["note"])
        self.assertEqual(result["version"], ledger.FORMAT)

    def test_opening_stock_sales_and_new_purchases_reconcile(self):
        from decimal import Decimal
        self.add("opening_cash", amount="100")
        self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        self.add("sell", symbol="2330.TW", quantity="4", price="150", fees="1", taxes="1")
        result = self.add("buy", symbol="2330.TW", quantity="2", price="200", fees="2")
        b = {k: Decimal(v) for k, v in result["balances"]["TWD"].items()}
        pos = result["positions"][0]
        self.assertEqual(pos["quantity"], "8")
        self.assertEqual(pos["cost_basis"], "1002")
        self.assertEqual(b["cash"], Decimal("296"))
        self.assertEqual(b["deposits"], 0)
        self.assertEqual(b["realized_trading_pnl"], Decimal("198"))
        self.assertEqual(b["cash"]+Decimal(pos["cost_basis"])-b["opening_cash"]-b["opening_cost_basis"], b["realized_trading_pnl"])

    def test_opening_values_must_be_known_but_explicit_zero_is_allowed(self):
        for row in [entry("opening_cash"), entry("opening_cash", amount=""),
                    entry("opening_position", symbol="2330.TW", quantity="1"),
                    entry("opening_position", symbol="2330.TW", quantity="0", amount="10"),
                    entry("opening_position", symbol="2330.TW", quantity="1", amount="-1"),
                    entry("opening_position", symbol="2330.TW", quantity="1", amount="10", price="10"),
                    entry("opening_position", symbol="2330.TW", quantity="1", amount="10", fees="1")]:
            with self.assertRaises(ValueError):
                self.preview("append", row)
        self.add("opening_cash", amount="0")
        result = self.add("opening_position", symbol="2330.TW", quantity="1", amount="0")
        self.assertEqual(result["positions"][0]["average_cost"], "0")
        self.assertEqual(result["history_scope"]["opening_cash_currencies"], ["TWD"])

    def test_one_opening_date_and_unique_active_opening_per_asset_currency(self):
        self.add("opening_cash", amount="100")
        self.add("opening_cash", amount="5", currency="USD")
        self.add("opening_position", symbol="2330.TW", quantity="1", amount="100")
        for row in [entry("opening_cash", amount="100"),
                    entry("opening_position", symbol="2330.TW", quantity="2", amount="200"),
                    entry("opening_position", symbol="2317.TW", quantity="1", amount="50", date="2020-01-02"),
                    entry("deposit", amount="10", date="2019-12-31")]:
            with self.assertRaises(ValueError):
                self.preview("append", row)
        self.add("opening_position", symbol="NVDA", quantity="1", amount="5", currency="USD")

    def test_cannot_add_opening_snapshot_later_than_existing_transactions(self):
        self.add(amount="1000")
        with self.assertRaises(ValueError):
            self.preview("append", entry("opening_cash", amount="100", date="2020-01-02"))

    def test_openings_on_same_day_replay_before_trades_regardless_of_entry_order(self):
        self.add(amount="1000")
        self.add("buy", symbol="2330.TW", quantity="2", price="100")
        result = self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        self.assertEqual(result["positions"][0]["quantity"], "12")
        self.assertEqual(result["positions"][0]["cost_basis"], "1200")
        self.assertEqual(result["balances"]["TWD"]["cash"], "800")

    def test_opening_void_restore_and_merge_keep_replay_constraints(self):
        result = self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        opening_id = result["records"][0]["id"]
        backup = ledger.export_backup(path=self.path)
        result = self.add("sell", symbol="2330.TW", quantity="1", price="200")
        with self.assertRaises(ValueError):
            self.preview("void", {"id": opening_id})
        self.commit(self.preview("void", {"id": result["records"][1]["id"]}))
        self.commit(self.preview("void", {"id": opening_id}))
        self.assertIsNone(ledger.profile(path=self.path)["history_scope"]["opening_date"])
        self.commit(self.preview("unvoid", {"id": opening_id}))
        duplicate = copy.deepcopy(backup)
        duplicate["records"][0]["id"] = "f"*32
        with self.assertRaises(ValueError):
            self.preview("restore", duplicate)

    def test_v1_backup_compatibility_and_v2_opening_backup_round_trip(self):
        self.add(amount="1000")
        legacy = ledger.export_backup(path=self.path)
        legacy["format"] = ledger.LEGACY_FORMAT
        self.assertEqual(self.preview("restore", legacy)["changed_count"], 0)
        result = self.add("opening_position", symbol="2330.TW", quantity="2", amount="100")
        backup = ledger.export_backup(path=self.path)
        fresh = os.path.join(self.temp.name, "v2.sqlite3")
        p = ledger.preview("restore", backup, path=fresh)
        restored = ledger.commit({**{k: p[k] for k in ["action", "payload", "revision", "preview_id"]}, "consent": True}, path=fresh)
        self.assertEqual(restored, result)
        backup["format"] = ledger.LEGACY_FORMAT
        with self.assertRaises(ValueError):
            self.preview("restore", backup)

    def test_split_and_reverse_split_preserve_cost_cash_and_existing_realized_pnl(self):
        self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        result = self.add("split", symbol="2330.TW", split_new="4", split_old="1", date="2020-01-02", note="manual source reference")
        self.assertEqual(result["positions"][0]["quantity"], "40")
        self.assertEqual(result["positions"][0]["average_cost"], "25")
        self.assertEqual(result["positions"][0]["cost_basis"], "1000")
        self.assertEqual(result["balances"]["TWD"]["cash"], "0")
        self.assertEqual(result["balances"]["TWD"]["realized_trading_pnl"], "0")
        self.add("sell", symbol="2330.TW", quantity="8", price="30", fees="1", taxes="1", date="2020-01-02")
        result = self.add("split", symbol="2330.TW", split_new="1", split_old="4", date="2020-01-03", note="manual source reference")
        self.assertEqual(result["positions"][0]["quantity"], "8")
        self.assertEqual(result["positions"][0]["average_cost"], "100")
        self.assertEqual(result["positions"][0]["cost_basis"], "800")
        self.assertEqual(result["balances"]["TWD"]["cash"], "238")
        self.assertEqual(result["balances"]["TWD"]["realized_trading_pnl"], "38")

    def test_split_replays_before_same_day_trades_not_on_newly_bought_shares(self):
        self.add("opening_cash", amount="1000")
        self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        self.add("buy", symbol="2330.TW", quantity="2", price="100", date="2020-01-02")
        result = self.add("split", symbol="2330.TW", split_new="4", split_old="1", date="2020-01-02", note="manual")
        self.assertEqual(result["positions"][0]["quantity"], "42")
        self.assertEqual(result["positions"][0]["cost_basis"], "1200")
        self.assertEqual(result["balances"]["TWD"]["cash"], "800")

    def test_split_duplicate_day_and_opening_day_are_rejected(self):
        self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        with self.assertRaises(ValueError):
            self.preview("append", entry("split", symbol="2330.TW", split_new="4", split_old="1", note="manual"))
        self.add("split", symbol="2330.TW", split_new="4", split_old="1", date="2020-01-02", note="manual")
        with self.assertRaises(ValueError):
            self.preview("append", entry("split", symbol="2330.TW", split_new="2", split_old="1", date="2020-01-02", note="manual"))

    def test_split_requires_existing_position_not_cash_or_same_day_purchase(self):
        self.add(amount="1000")
        self.add("buy", symbol="2330.TW", quantity="1", price="100", date="2020-01-02")
        for symbol, day in [("2330.TW", "2020-01-02"), ("2317.TW", "2020-01-03")]:
            with self.assertRaises(ValueError):
                self.preview("append", entry("split", symbol=symbol, split_new="4", split_old="1", date=day, note="manual"))

    def test_split_ratio_validated_and_reduced_without_ambiguous_money_fields(self):
        normalized = ledger.normalize_entry(entry("split", symbol="2330.TW", split_new="8.0", split_old="2", note="manual"))
        self.assertEqual((normalized["split_new"], normalized["split_old"]), ("4", "1"))
        for patch in [{"split_new": "0"}, {"split_new": True}, {"split_old": "NaN"}, {"split_new": "1.5"},
                      {"split_new": "1000001"}, {"split_new": "1"}, {"fees": "1"}, {"amount": "1"}, {"quantity": "1"}, {"note": ""}]:
            raw = entry("split", symbol="2330.TW", split_new="4", split_old="1", note="manual")
            with self.assertRaises(ValueError):
                ledger.normalize_entry({**raw, **patch})
        with self.assertRaises(ValueError):
            ledger.normalize_entry(entry(amount="1", split_new="4"))

    def test_split_fractional_shares_are_exact_or_fail_without_rounding(self):
        self.add("opening_position", symbol="2330.TW", quantity="5", amount="1000")
        result = self.add("split", symbol="2330.TW", split_new="1", split_old="2", date="2020-01-02", note="fraction retained per manual source")
        self.assertEqual(result["positions"][0]["quantity"], "2.5")
        self.assertEqual(result["positions"][0]["average_cost"], "400")
        self.assertIn("現金替代", result["corporate_action_note"])
        revision = result["revision"]
        with self.assertRaises(ValueError):
            self.preview("append", entry("split", symbol="2330.TW", split_new="1", split_old="3", date="2020-01-03", note="manual"))
        self.assertEqual(ledger.profile(path=self.path)["revision"], revision)

    def test_split_cannot_overflow_supported_quantity(self):
        self.add("opening_position", symbol="2330.TW", quantity="1000000000000", amount="0")
        with self.assertRaises(ValueError):
            self.preview("append", entry("split", symbol="2330.TW", split_new="1000000", split_old="1", date="2020-01-02", note="manual"))

    def test_split_void_and_backup_versions_preserve_dependencies(self):
        self.add("opening_position", symbol="2330.TW", quantity="10", amount="1000")
        v2 = ledger.export_backup(path=self.path)
        v2["format"] = ledger.PRIOR_FORMAT
        self.assertEqual(self.preview("restore", v2)["changed_count"], 0)
        result = self.add("split", symbol="2330.TW", split_new="4", split_old="1", date="2020-01-02", note="manual")
        split_id = result["records"][-1]["id"]
        result = self.add("sell", symbol="2330.TW", quantity="20", price="30", date="2020-01-02")
        with self.assertRaises(ValueError):
            self.preview("void", {"id": split_id})
        backup = ledger.export_backup(path=self.path)
        other = os.path.join(self.temp.name, "split-restored.sqlite3")
        p = ledger.preview("restore", backup, path=other)
        restored = ledger.commit({**{k: p[k] for k in ["action", "payload", "revision", "preview_id"]}, "consent": True}, path=other)
        self.assertEqual(result, restored)
        backup["format"] = ledger.PRIOR_FORMAT
        with self.assertRaises(ValueError):
            self.preview("restore", backup)

    def test_fx_updates_both_cash_ledgers_without_fake_external_contributions(self):
        self.add(amount="1000")
        result = self.add("fx", amount="600", to_currency="USD", to_amount="19.5", note="synthetic bank receipt")
        tw, us = result["balances"]["TWD"], result["balances"]["USD"]
        self.assertEqual(tw["cash"], "400")
        self.assertEqual(tw["deposits"], "1000")
        self.assertEqual(tw["withdrawals"], "0")
        self.assertEqual(tw["fx_out"], "600")
        self.assertEqual(us["cash"], "19.5")
        self.assertEqual(us["deposits"], "0")
        self.assertEqual(us["fx_in"], "19.5")
        self.assertEqual(us["realized_trading_pnl"], "0")
        self.assertIn("不算外匯損益", result["fx_note"])

    def test_fx_can_fund_foreign_trades_and_round_trip_without_mixing_currencies(self):
        from decimal import Decimal
        self.add(amount="1000")
        self.add("fx", amount="600", to_currency="USD", to_amount="19.5", note="receipt")
        self.add("buy", symbol="NVDA", currency="USD", quantity="1", price="10", fees="0.5")
        self.add("sell", symbol="NVDA", currency="USD", quantity="1", price="12", fees="0.1")
        result = self.add("fx", currency="USD", amount="10", to_currency="TWD", to_amount="300", note="receipt")
        self.assertEqual(result["balances"]["USD"]["cash"], "10.9")
        self.assertEqual(result["balances"]["TWD"]["cash"], "700")
        self.assertEqual(result["balances"]["USD"]["realized_trading_pnl"], "1.4")
        for currency in ["TWD", "USD"]:
            b = {k: Decimal(v) for k, v in result["balances"][currency].items()}
            cost = sum(Decimal(p["cost_basis"]) for p in result["positions"] if p["currency"] == currency)
            self.assertEqual(b["cash"]+cost-b["deposits"]+b["withdrawals"]+b["fx_out"]-b["fx_in"], b["realized_trading_pnl"])

    def test_fx_requires_distinct_known_currencies_actual_positive_amounts_and_no_extra_fees(self):
        raw = entry("fx", amount="100", to_currency="USD", to_amount="3", note="receipt")
        for patch in [{"to_currency": "TWD"}, {"to_currency": "EUR"}, {"to_currency": {}}, {"to_amount": "0"},
                      {"to_amount": "-1"}, {"to_amount": True}, {"to_amount": "NaN"}, {"to_amount": "0.0000001"},
                      {"amount": "0"}, {"fees": "1"}, {"taxes": "1"}, {"quantity": "1"}, {"symbol": "NVDA"},
                      {"rate": "30"}, {"note": ""}]:
            with self.assertRaises(ValueError):
                ledger.normalize_entry({**raw, **patch})
        with self.assertRaises(ValueError):
            ledger.normalize_entry(entry(amount="100", to_amount="3"))

    def test_fx_insufficient_funds_and_backdating_fail_without_any_write(self):
        result = self.add(amount="1000", date="2020-01-02")
        for row in [entry("fx", amount="1", to_currency="USD", to_amount="1", note="receipt"),
                    entry("fx", amount="1001", to_currency="USD", to_amount="100", date="2020-01-02", note="receipt"),
                    entry("fx", amount="1", currency="USD", to_currency="TWD", to_amount="100", date="2020-01-02", note="receipt")]:
            with self.assertRaises(ValueError):
                self.preview("append", row)
        self.assertEqual(ledger.profile(path=self.path), result)

    def test_fx_void_cannot_remove_funding_for_later_foreign_purchases(self):
        self.add(amount="1000")
        result = self.add("fx", amount="100", to_currency="USD", to_amount="3", note="receipt")
        fx_id = result["records"][-1]["id"]
        result = self.add("buy", symbol="NVDA", currency="USD", quantity="1", price="2")
        with self.assertRaises(ValueError):
            self.preview("void", {"id": fx_id})
        self.commit(self.preview("void", {"id": result["records"][-1]["id"]}))
        result = self.commit(self.preview("void", {"id": fx_id}))
        self.assertEqual(result["balances"]["TWD"]["cash"], "1000")
        result = self.commit(self.preview("unvoid", {"id": fx_id}))
        self.assertEqual(result["balances"]["USD"]["cash"], "3")

    def test_fx_backup_legacy_rejection_and_preview_pinning(self):
        self.add(amount="1000")
        p = self.preview("append", entry("fx", amount="100", to_currency="USD", to_amount="3", note="receipt"))
        with self.assertRaises(ledger.Conflict):
            self.commit(p, payload={**p["payload"], "to_amount": "4"})
        result = self.commit(p)
        backup = ledger.export_backup(path=self.path)
        other = os.path.join(self.temp.name, "fx-restored.sqlite3")
        p = ledger.preview("restore", backup, path=other)
        restored = ledger.commit({**{k: p[k] for k in ["action", "payload", "revision", "preview_id"]}, "consent": True}, path=other)
        self.assertEqual(result, restored)
        for old_format in [ledger.LEGACY_FORMAT, ledger.PRIOR_FORMAT]:
            backup["format"] = old_format
            with self.assertRaises(ValueError):
                self.preview("restore", backup)

    def test_fx_duplicate_warning_includes_destination_and_exact_micro_amounts(self):
        self.add(amount="1")
        self.add("fx", amount="0.000001", to_currency="USD", to_amount="0.000002", note="receipt")
        p = self.preview("append", entry("fx", amount="0.000001", to_currency="USD", to_amount="0.000002", note="receipt 2"))
        self.assertEqual(p["possible_duplicate_count"], 1)
        result = self.commit(p)
        self.assertEqual(result["balances"]["TWD"]["cash"], "0.999998")
        self.assertEqual(result["balances"]["USD"]["cash"], "0.000004")

    def test_corrupt_stored_json_identity_or_values_are_never_empty_success(self):
        import sqlite3
        from contextlib import closing
        result = self.add(amount="1000")
        record = result["records"][0]
        p = self.preview("append", entry(amount="1"))
        for body in ["broken", json.dumps({**record, "id": "f"*32}),
                     json.dumps({**record, "amount": "-1"}), json.dumps({**record, "note": " not canonical "})]:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE ledger_entries SET body=?", (body,))
            with self.assertRaises(ledger.StorageCorruption):
                ledger.profile(path=self.path)
            with self.assertRaises(ledger.StorageCorruption):
                self.commit(p)
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("SELECT body FROM ledger_entries").fetchone()[0], body)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE ledger_entries SET body=?", (json.dumps(record),))
        self.assertEqual(ledger.profile(path=self.path), result)
