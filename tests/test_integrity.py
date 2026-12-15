import unittest
from datetime import timedelta
from engine import (
    load_transactions,
    validate_inventory,
    validate_price_coverage,
    today_pst,
)


class TestDataIntegrity(unittest.TestCase):
    def setUp(self):
        self.transactions = load_transactions()
        self.today = today_pst()
        self.yesterday = (self.today - timedelta(days=1)).strftime("%Y-%m-%d")

    def test_inventory_validation_current_data(self):
        """Current transactions should have no negative inventory."""
        is_valid, msg = validate_inventory(self.transactions)
        self.assertTrue(is_valid, f"Inventory validation failed: {msg}")
        self.assertEqual(msg, "")

    def test_inventory_validation_catches_negative(self):
        """Synthetic transaction selling 999 items should fail inventory validation."""
        bad_sale = {
            "id": "synthetic-bad-sale",
            "date_received": self.yesterday,
            "type": "SELL",
            "items": [
                {
                    "categoryId": "3",
                    "group_id": "23651",
                    "product_id": "565630",
                    "quantity": 999999,
                    "price_per_item": 10.0,
                }
            ],
        }
        is_valid, msg = validate_inventory(self.transactions, new_txn=bad_sale)
        self.assertFalse(is_valid)
        self.assertIn("goes to", msg)

    def test_price_coverage_bounds(self):
        """Check that future transactions are ignored when as_of_date is in the past."""
        synthetic_future_tx = {
            "id": "synthetic-future-txn",
            "date_received": (self.today + timedelta(days=30)).strftime("%Y-%m-%d"),
            "type": "BUY",
            "items": [
                {
                    "categoryId": "3",
                    "group_id": "23651",
                    "product_id": "565630",
                    "quantity": 1,
                    "price_per_item": 1.0,
                }
            ],
        }
        # Should not flag future transaction when checking as_of_date = yesterday
        is_valid, missing_owned, missing_tx = validate_price_coverage(
            [synthetic_future_tx], as_of_date=self.yesterday
        )
        self.assertTrue(is_valid)
        self.assertEqual(missing_owned, [])
        self.assertEqual(missing_tx, [])

    def test_price_coverage_detects_missing_transaction_price(self):
        """A past transaction with an unpriced item must be detected."""
        synthetic_past_tx = {
            "id": "synthetic-unpriced-past-txn",
            "date_received": "2020-01-01",
            "type": "BUY",
            "items": [
                {
                    "categoryId": "3",
                    "group_id": "23651",
                    "product_id": "565630",
                    "quantity": 1,
                    "price_per_item": 1.0,
                }
            ],
        }
        txns = list(self.transactions) + [synthetic_past_tx]
        is_valid, missing_owned, missing_tx = validate_price_coverage(
            txns, as_of_date=self.yesterday
        )
        self.assertFalse(is_valid)
        self.assertTrue(any(item[0] == "synthetic-unpriced-past-txn" for item in missing_tx))

    def test_deduplicate_phrase(self):
        from transaction_manager import deduplicate_phrase
        self.assertEqual(
            deduplicate_phrase("Ascended Heroes Ascended Heroes Booster Bundle"),
            "Ascended Heroes Booster Bundle"
        )
        self.assertEqual(
            deduplicate_phrase("Phantasmal Flames Phantasmal Flames Booster Box"),
            "Phantasmal Flames Booster Box"
        )
        self.assertEqual(
            deduplicate_phrase("Surging Sparks Surging Sparks Elite Trainer Box"),
            "Surging Sparks Elite Trainer Box"
        )
        self.assertEqual(
            deduplicate_phrase("151 151 Booster Bundle"),
            "151 Booster Bundle"
        )
        self.assertEqual(
            deduplicate_phrase("Ascended Heroes Booster Bundle"),
            "Ascended Heroes Booster Bundle"
        )

    def test_pid_654160_price_coverage_on_2026_01_05(self):
        """PID 654160 (Phantasmal Flames Booster Bundle) on 2026-01-05 must succeed price coverage check."""
        pid_654160_txns = [
            t for t in self.transactions
            if any(str(it.get("product_id")) == "654160" for it in t.get("items", []))
        ]
        self.assertTrue(len(pid_654160_txns) > 0, "No transactions found with PID 654160")
        is_valid, missing_owned, missing_tx = validate_price_coverage(
            pid_654160_txns, as_of_date="2026-01-05"
        )
        self.assertTrue(
            is_valid,
            f"Price coverage check failed for PID 654160 on 2026-01-05. missing_owned: {missing_owned}, missing_tx: {missing_tx}"
        )

    def test_pid_704190_and_704191_price_coverage_from_2026_12_07(self):
        """PIDs 704190 ([Day]) and 704191 ([Night]) must have mappings and price coverage from 2026-12-07 through 2026-12-10."""
        from engine import get_mapping
        expected_products = [
            ("704190", "30th Celebration Ultra-Premium Collection [Day]"),
            ("704191", "30th Celebration Ultra-Premium Collection [Night]"),
        ]
        for pid, expected_name in expected_products:
            with self.subTest(pid=pid):
                mapping = get_mapping("24722", pid)
                self.assertIsNotNone(mapping)
                self.assertEqual(mapping.get("name"), expected_name)
                self.assertEqual(str(mapping.get("categoryId")), "3")

                synthetic_tx = [{
                    "id": f"synthetic-{pid}-txn",
                    "date_received": "2026-12-07",
                    "type": "BUY",
                    "items": [{
                        "categoryId": 3,
                        "group_id": "24722",
                        "product_id": pid,
                        "name": expected_name,
                        "quantity": 1,
                    }],
                }]
                is_valid, missing_owned, missing_tx = validate_price_coverage(
                    synthetic_tx, as_of_date="2026-12-10"
                )
                self.assertTrue(
                    is_valid,
                    f"Price coverage check failed for PID {pid} on 2026-12-07..2026-12-10. missing_owned: {missing_owned}, missing_tx: {missing_tx}",
                )

    def test_item_normalization_canonicalizes_group_id(self):
        """Items with missing or mismatched group_id must be canonicalized from mappings."""
        from engine import normalize_transactions_for_pricing
        txns_missing_gid = [{
            "id": "synthetic-missing-gid",
            "date_received": "2026-01-05",
            "type": "BUY",
            "items": [{"product_id": "654160", "categoryId": 3, "quantity": 1}],
        }]
        norm = normalize_transactions_for_pricing(txns_missing_gid)
        self.assertEqual(norm[0]["items"][0]["group_id"], "24448")
        is_valid, missing_owned, missing_tx = validate_price_coverage(norm, as_of_date="2026-01-05")
        self.assertTrue(is_valid)

        txns_mismatched_gid = [{
            "id": "synthetic-mismatched-gid",
            "date_received": "2026-01-05",
            "type": "BUY",
            "items": [{"product_id": "654160", "group_id": "2374", "categoryId": 3, "quantity": 1}],
        }]
        norm2 = normalize_transactions_for_pricing(txns_mismatched_gid)
        self.assertEqual(norm2[0]["items"][0]["group_id"], "24448")
        is_valid2, missing_owned2, missing_tx2 = validate_price_coverage(norm2, as_of_date="2026-01-05")
        self.assertTrue(is_valid2)

    def test_no_future_transaction_dates_in_current_data(self):
        """No stored transaction should have a future date_received or date_purchased."""
        today_str = self.today.strftime("%Y-%m-%d")
        for txn in self.transactions:
            self.assertLessEqual(
                txn.get("date_received", ""),
                today_str,
                f"Transaction {txn.get('id')} has future date_received {txn.get('date_received')}",
            )
            if txn.get("date_purchased"):
                self.assertLessEqual(
                    txn["date_purchased"],
                    today_str,
                    f"Transaction {txn.get('id')} has future date_purchased {txn['date_purchased']}",
                )

    def test_transaction_manager_rejects_future_dates(self):
        """add_transaction and edit_transaction must reject future received or purchased dates."""
        from transaction_manager import add_transaction, edit_transaction

        future_str = (self.today + timedelta(days=1)).strftime("%Y-%m-%d")
        today_str = self.today.strftime("%Y-%m-%d")
        sample_item = {
            "categoryId": 3,
            "group_id": "23651",
            "product_id": "565630",
            "name": "Surging Sparks Elite Trainer Box",
            "quantity": 1,
        }

        ok_rec, msg_rec, _ = add_transaction(
            {
                "type": "BUY",
                "date_purchased": today_str,
                "date_received": future_str,
                "amount": 50.0,
                "items": [sample_item],
            },
            fetch_prices=False,
            rebuild_summary=False,
        )
        self.assertFalse(ok_rec)
        self.assertIn("future", msg_rec.lower())

        ok_pur, msg_pur, _ = add_transaction(
            {
                "type": "BUY",
                "date_purchased": future_str,
                "date_received": today_str,
                "amount": 50.0,
                "items": [sample_item],
            },
            fetch_prices=False,
            rebuild_summary=False,
        )
        self.assertFalse(ok_pur)
        self.assertIn("future", msg_pur.lower())

        existing_id = self.transactions[0]["id"]
        ok_edit, msg_edit, _ = edit_transaction(
            existing_id,
            {
                "type": "BUY",
                "date_purchased": future_str,
                "date_received": today_str,
                "amount": 50.0,
                "items": [sample_item],
            },
        )
        self.assertFalse(ok_edit)
        self.assertIn("future", msg_edit.lower())

    def test_transaction_forms_toggle_hidden_required_inputs(self):
        """Hidden amount and standard qty inputs must disable required state for OPEN/TRADE."""
        import os
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel_path in ("docs/add-transaction.html", "templates/transaction_form.html"):
            with self.subTest(path=rel_path):
                with open(os.path.join(base_dir, rel_path), "r", encoding="utf-8") as fh:
                    html = fh.read()
                self.assertIn("amountInput.required = showAmount;", html)
                self.assertIn("amountInput.disabled = !showAmount;", html)
                self.assertIn("stdFields.querySelectorAll('.std-qty')", html)


if __name__ == "__main__":
    unittest.main()

