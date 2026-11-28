"""Confirmed-feed collector allocation and replay checks using synthetic proofs."""
import hashlib
import importlib.util
from pathlib import Path
import runpy
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

store_module = runpy.run_path(str(Path(__file__).resolve().parents[1] / "breez-reserve/collector/claim_store.py"))
ClaimStore = store_module["ClaimStore"]
SplitRequired = store_module["SplitRequired"]
encode = store_module["encode"]


class OperatorTransfers(unittest.TestCase):
    @unittest.skipUnless(all(importlib.util.find_spec(name) for name in ("cashu", "bolt11", "collect")),
                         "run with the collector and its pinned dependencies on PYTHONPATH")
    def test_replacement_dispatch_reuses_the_unexpired_mint_quote_after_reopen(self):
        import collect

        with tempfile.TemporaryDirectory() as directory:
            store = ClaimStore(Path(directory))
            claim, feed, original, replacement = (str(uuid4()) for _ in range(4))
            preimage = bytes([1]) * 32
            payment_hash = hashlib.sha256(preimage).hexdigest()
            invoice_text = "replacement-fixture"
            invoice_digest = hashlib.sha256(invoice_text.encode()).hexdigest()
            now = int(time.time())
            old_hash, old_digest = "02" * 32, "03" * 32
            proofs = [{"secret": "fixture-replacement-input", "amount": 8, "id": "fixture"}]
            proof_digest = hashlib.sha256(encode(proofs).encode()).hexdigest()
            allocations = {claim: {"consumed_sats": 8, "evidence_digest": proof_digest}}
            store.prepare(claim, {"attribution": {"credit_pool": "herd"}}, list)
            store.record_invoice(claim, "claim-invoice", "01" * 32)
            store.record_proofs(claim, "01" * 32, proofs)
            store.reserve_payout(original, feed, old_hash, 6, 2, allocations,
                                 invoice_digest=old_digest)
            fence = store.record_payout_replacement_fence(original, {
                "disposition_id": original, "payment_hash": old_hash, "invoice_digest": old_digest,
                "inputs_sha256": proof_digest, "reserved_sat": 8, "split_fee_sat": 0, "observed_at": now,
            })
            fence_digest = hashlib.sha256(encode(fence).encode()).hexdigest()
            request = {"quote_invoice": invoice_text, "amount_sat": 5, "original_payout_id": original,
                       "fence_sha256": fence_digest}
            status = {"quote": "fixture-accepted-quote", "request": invoice_text, "unit": "sat",
                      "amount": 5, "state": "UNPAID", "fee_reserve": 2, "expiry": now + 600}
            invoice = SimpleNamespace(currency="bc", amount_msat=5000, payment_hash=payment_hash,
                                      expiry_time=now + 1200)
            mint = Mock()

            def response(value):
                result = Mock()
                result.raise_for_status.return_value.json.return_value = value
                return result

            def get(path):
                if path == "/v1/keysets":
                    return response({"keysets": [{"id": "fixture", "unit": "sat", "input_fee_ppk": 100}]})
                self.assertEqual(path, "/v1/melt/quote/bolt11/fixture-accepted-quote")
                return response(status)

            def post(path, *, json):
                if path == "/v1/melt/quote/bolt11":
                    self.assertEqual(json, {"request": invoice_text, "unit": "sat"})
                    return response(status)
                self.assertEqual(path, "/v1/melt/bolt11")
                self.assertEqual(json["quote"], status["quote"])
                self.assertEqual(json["inputs"], proofs)
                return response({"quote": status["quote"], "state": "PAID",
                                 "payment_preimage": preimage.hex(), "change": []})

            mint.get.side_effect = get
            mint.post.side_effect = post
            with patch.object(collect.bolt11, "decode", return_value=invoice):
                preview = collect.execute_payout(store, mint, request, "fixture", {})
                self.assertEqual((preview["routing_reserve_sat"], preview["input_fee_sat"]), (2, 1))
                store.db.close()
                store = ClaimStore(Path(directory))
                self.assertEqual(collect.execute_payout(store, mint, request, "fixture", {}), preview)
                store.bind_payout_replacement(original, replacement, fence_digest, payment_hash,
                                              invoice_digest, invoice.expiry_time, 5, 3)
                status["fee_reserve"] = 3
                with self.assertRaisesRegex(ValueError, "changed a retained payout replacement quote"):
                    collect.submit_payout(store, mint, replacement, invoice_text, "fixture", {})
                self.assertEqual(mint.post.call_count, 1)
                self.assertEqual(store.db.execute("SELECT count(*) FROM payout_melt").fetchone(), (0,))
                status["fee_reserve"] = 2
                paid = collect.submit_payout(store, mint, replacement, invoice_text, "fixture", {})
                self.assertEqual((paid["state"], paid["fee_sat"], paid["quote"]),
                                 ("PAID", 3, status["quote"]))
                self.assertEqual(collect.submit_payout(store, mint, replacement, invoice_text, "fixture", {}), paid)
                self.assertEqual([call.args[0] for call in mint.post.call_args_list],
                                 ["/v1/melt/quote/bolt11", "/v1/melt/bolt11"])
                store.db.close()

    def test_expired_payout_fence_preserves_reserved_inputs_and_refuses_late_melt(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ClaimStore(Path(directory))
            claim, feed, disposition = (str(uuid4()) for _ in range(3))
            proofs = [{"secret": "payout-fence-proof", "amount": 8, "id": "fixture"}]
            store.prepare(claim, {"attribution": {"credit_pool": "herd"}}, list)
            store.record_invoice(claim, "claim-invoice", "01" * 32)
            store.record_proofs(claim, "01" * 32, proofs)
            inputs_sha256 = hashlib.sha256(encode(proofs).encode()).hexdigest()
            allocations = {claim: {"consumed_sats": 8, "evidence_digest": inputs_sha256}}
            payment_hash, invoice_digest = "02" * 32, "03" * 32
            store.reserve_payout(disposition, feed, payment_hash, 6, 2, allocations,
                                 invoice_digest=invoice_digest)
            evidence = {"disposition_id": disposition, "payment_hash": payment_hash,
                        "invoice_digest": invoice_digest, "inputs_sha256": inputs_sha256,
                        "split_fee_sat": 0, "reserved_sat": 8, "observed_at": 123}
            with self.assertRaisesRegex(ValueError, "differs from the reservation"):
                store.record_payout_replacement_fence(disposition, {**evidence, "invoice_digest": "04" * 32})
            self.assertEqual(store.record_payout_replacement_fence(disposition, evidence), evidence)
            store.db.close()

            store = ClaimStore(Path(directory))
            self.assertEqual(store.payout_replacement_fence(disposition), evidence)
            self.assertEqual(store.record_payout_replacement_fence(disposition, evidence), evidence)
            with self.assertRaisesRegex(ValueError, "recovery evidence changed"):
                store.record_payout_replacement_fence(disposition, {**evidence, "observed_at": 124})
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fenced before replacement"):
                store.prepare_melt(disposition, payment_hash, "late-quote", list)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "evidence is retained"):
                store.db.execute("DELETE FROM payout_replacement_fence WHERE disposition_id=?", (disposition,))
            self.assertEqual(store.unquoted_payout_inputs(disposition, payment_hash, invoice_digest)[1], proofs)
            self.assertEqual(store.db.execute("SELECT count(*) FROM payout_melt_submission").fetchone(), (0,))

            replacement = str(uuid4())
            fence_sha256 = hashlib.sha256(encode(evidence).encode()).hexdigest()
            future = 1 << 40
            lost_binding = str(uuid4())
            self.assertTrue(store.retire_payout_replacement(
                disposition, lost_binding, "0a"*32, "0b"*32, 1))
            with self.assertRaisesRegex(ValueError, "retired before submission"):
                store.bind_payout_replacement(disposition, lost_binding, fence_sha256, "0a"*32,
                                              "0b"*32, future, 5, 3)
            with self.assertRaisesRegex(ValueError, "fee budget"):
                store.bind_payout_replacement(disposition, replacement, fence_sha256, "05" * 32,
                                              "06" * 32, future, 6, 3)
            with self.assertRaisesRegex(ValueError, "exact original payout fence"):
                store.bind_payout_replacement(disposition, replacement, "09" * 32, "05" * 32,
                                              "06" * 32, future, 5, 3)
            receipt = store.bind_payout_replacement(disposition, replacement, fence_sha256, "05" * 32,
                                                    "06" * 32, future, 5, 3)
            self.assertEqual(receipt["replacement_id"], replacement)
            store.db.close()
            store = ClaimStore(Path(directory))
            self.assertEqual(store.bind_payout_replacement(disposition, replacement, fence_sha256, "05" * 32,
                                                           "06" * 32, 1, 5, 3), receipt)
            with self.assertRaisesRegex(ValueError, "different replacement"):
                store.bind_payout_replacement(disposition, str(uuid4()), fence_sha256, "07" * 32,
                                              "08" * 32, future, 5, 3)
            self.assertEqual(store.reserve_payout(replacement, feed, "05" * 32, 5, 3, allocations,
                                                  invoice_digest="06" * 32), proofs)
            self.assertEqual(store.db.execute("SELECT disposition_id FROM disposition_input").fetchall(),
                             [(disposition,)])
            self.assertEqual(store.db.execute("SELECT disposition_id FROM payout_claim_allocation").fetchall(),
                             [(disposition,)])
            with self.assertRaisesRegex(ValueError, "lacks available payout inputs"):
                store.payout_inputs(feed, 1, allocations)
            store.prepare_melt(replacement, "05" * 32, "expired-prepared-quote", list)
            self.assertTrue(store.retire_payout_replacement(disposition, replacement, "05"*32, "06"*32, 1))
            store.db.close()
            store = ClaimStore(Path(directory))
            self.assertTrue(store.retire_payout_replacement(disposition, replacement, "05"*32, "06"*32, 1))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "retired before submission"):
                store.begin_melt_submission(replacement, "expired-prepared-quote")
            replacement = str(uuid4())
            store.bind_payout_replacement(disposition, replacement, fence_sha256, "07"*32,
                                          "08"*32, future, 5, 3)
            store.prepare_melt(replacement, "07" * 32, "replacement-quote", list)
            self.assertTrue(store.begin_melt_submission(replacement, "replacement-quote"))
            self.assertFalse(store.retire_payout_replacement(disposition, replacement, "07"*32, "08"*32, 1))
            change = [{"secret": "replacement-change", "amount": 2, "id": "fixture"}]
            store.record_melt_result(replacement, 1, "mock-preimage", change)
            store.record_melt_result(replacement, 1, "mock-preimage", change)
            self.assertEqual(store.db.execute("SELECT disposition_id,returned_sat FROM payout_claim_refund").fetchall(),
                             [(disposition, 2)])
            self.assertEqual(store.payout_inputs(feed, 2, allocations)[0], ["replacement-change"])
            store.db.close()

    def test_fee_preview_reselects_both_halves_of_each_split(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ClaimStore(Path(directory))
            feed, disposition = str(uuid4()), str(uuid4())
            allocations = {}
            inventory = (
                (25, ((16, "new"), (2, "new"), (16, "new"))),
                (8, ((4, "old"), (1, "new"), (4, "new"), (8, "new"), (4, "old"))),
            )
            for index, (budget, notes) in enumerate(inventory):
                claim = f"00000000-0000-0000-0000-{index + 1:012d}"
                proofs = [{"secret": f"{index}-{number}", "amount": amount, "id": keyset}
                          for number, (amount, keyset) in enumerate(notes)]
                payment_hash = f"{index + 1:064x}"
                store.prepare(claim, {"attribution": {"credit_pool": "herd"}}, list)
                store.record_invoice(claim, f"fixture-{index}", payment_hash)
                store.record_proofs(claim, payment_hash, proofs)
                allocations[claim] = {
                    "consumed_sats": budget,
                    "evidence_digest": hashlib.sha256(encode(proofs).encode()).hexdigest(),
                }

            rates = {"old": 400, "new": 200}
            before_preview = store.db.total_changes
            estimated = store.preview_payout_fee(feed, 28, allocations, "new", rates)
            self.assertEqual(store.db.total_changes, before_preview)
            self.assertEqual(estimated, 3)

            split_fees = 0
            for attempt in range(8):
                try:
                    proofs = store.reserve_payout(disposition, feed, "0a" * 32, 25, 3, allocations)
                except SplitRequired as plan:
                    secret, portion = plan.splits[0]
                    claim, amount = store.db.execute(
                        "SELECT request_id,amount_sat FROM collected_output WHERE secret=?", (secret,)
                    ).fetchone()
                    outputs = []
                    for side, half in enumerate((portion - 1, amount - portion)):
                        for bit in range(half.bit_length()):
                            if half & (1 << bit):
                                outputs.append({"secret": f"split-{attempt}-{side}-{bit}",
                                                "amount": 1 << bit, "id": "new"})
                    split_id = str(uuid4())
                    with store.write():
                        store.db.execute("INSERT INTO proof_disposition VALUES (?,'operator_transfer','{}')", (split_id,))
                        store.db.execute("INSERT INTO disposition_input VALUES (?,?)", (secret, split_id))
                        store.db.execute("INSERT INTO proof_split VALUES (?,'[]',1)", (secret,))
                        store.db.execute("INSERT INTO payout_split_cost VALUES (?,?,?,?,?,?)",
                                         (secret, disposition, feed, claim, 1, plan.binding))
                        store._index_outputs(claim, outputs)
                    split_fees += 1
                else:
                    break
            else:
                self.fail("Synthetic payout never reached an exact reservation")

            self.assertEqual(sum(proof["amount"] for proof in proofs) + split_fees, 28)
            melt_fee = (sum(rates[proof["id"]] for proof in proofs) + 999) // 1000
            self.assertGreater(split_fees, 1)
            self.assertEqual(estimated, split_fees + melt_fee)
            store.db.close()

    def test_reservation_survives_restart_with_and_without_member_rewards(self):
        for member in (0, 2):
            with self.subTest(member=member), tempfile.TemporaryDirectory() as directory:
                store = ClaimStore(Path(directory))
                claim, feed = str(uuid4()), str(uuid4())
                proofs = [{"secret": str(uuid4()), "amount": sats} for sats in (8, 2)]
                store.prepare(claim, {"attribution": {"credit_pool": "herd"}}, list)
                store.record_invoice(claim, "fixture", "01" * 32)
                store.record_proofs(claim, "01" * 32, proofs)
                allocations = {claim: {"consumed_sats": 10, "evidence_digest": hashlib.sha256(encode(proofs).encode()).hexdigest()}}
                operator = {"plan_hash": "02" * 32, "member_reserved_sat": member, "operator_sat": 10-member}
                terms = (feed, feed, "03" * 32, 9-member, 1, allocations)
                with self.assertRaises(ValueError):
                    store.reserve_payout(*terms, operator={**operator, "operator_sat": 11}, invoice_digest="04"*32)
                original = store.reserve_payout(*terms, operator=operator, invoice_digest="04"*32)
                self.assertEqual(sum(p["amount"] for p in original), 10-member)
                store.db.close()
                store = ClaimStore(Path(directory))
                self.assertEqual(original, store.reserve_payout(*terms, operator=operator, invoice_digest="04"*32))
                with self.assertRaises(ValueError):
                    store.reserve_payout(str(uuid4()), *terms[1:], operator=operator, invoice_digest="04"*32)
                with self.assertRaises(ValueError):
                    store.reserve_payout(*terms, operator=operator, invoice_digest="05"*32)
                if member:
                    reserved = store.reserve_payout(str(uuid4()), feed, "06"*32, member, 0, allocations)
                    self.assertEqual(sum(p["amount"] for p in reserved), member)
                self.assertEqual(store.db.execute("SELECT COUNT(*) FROM proof_disposition WHERE purpose='operator_transfer'").fetchone(), (1,))
                store.db.close()
