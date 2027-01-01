"""Synthetic evidence only. No issuer imports, sockets, secrets or operational records."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from reconcile_input_fees import Incomplete, charges, compare


def sample():
    header = dict(version=1, unit="sat", window=41, rates_ppk=[1, 100, 200, 0], count=4)
    swap = dict(seq=1, ref=80, kind="swap")
    expense = dict(seq=2, ref=81, kind="expense", amount_sat=1)
    melt = dict(seq=3, ref=82, kind="melt")
    conversion = dict(seq=4, ref=83, kind="conversion", amount_sat=1)
    observed = dict(header, events=[
        dict(swap, counts=[1, 1, 1, 1], inputs_sat=4, outputs_sat=3, principal_sat=0, routing_sat=0),
        expense.copy(),
        dict(melt, counts=[1, 1, 1, 1], inputs_sat=5, outputs_sat=2, principal_sat=1, routing_sat=1),
        conversion.copy(),
    ])
    entries = dict(header, events=[
        dict(swap, posted_sat=[0, 0, 1, 0]), expense.copy(),
        dict(melt, posted_sat=[0, 0, 1, 0]), conversion.copy(),
    ], opening=dict(fees_sat=[0, 0, 0, 0], conversions_sat=0, expenses_sat=0),
        closing=dict(fees_sat=[0, 0, 2, 0], conversions_sat=1, expenses_sat=1))
    return observed, entries


class TestReconcile(unittest.TestCase):
    def test_exact_arithmetic(self):
        for rates, counts, expected in [
            ([500, 500], [1, 1], (1, [1, 0], [1, 1])),
            ([100, 200], [2, 1], (1, [1, 0], [1, 1])),
            ([0, 0], [1, 8], (0, [0, 0], [0, 0])),
            ([0, 1501, 500], [10, 1, 2], (3, [0, 2, 1], [0, 2, 1])),
        ]:
            self.assertEqual(charges(rates, counts), expected)

    def test_actual_routing_and_mint_charges_are_separate(self):
        pair = sample()
        original = copy.deepcopy(pair)
        result = compare(*pair)
        self.assertEqual(pair, original)
        self.assertEqual(result["result"], "matched_window")
        self.assertEqual(result["authority"], "none")
        self.assertEqual(result["routing_sat"], 1)
        self.assertEqual(result["conversions_sat"], 1)
        self.assertEqual(result["issuer_expenses_sat"], 1)
        self.assertEqual(result["observed_input_sat"], 2)
        self.assertEqual(result["posted_minus_observed_sat"], 0)

    def test_legacy_postings_with_exact_wallet_charge(self):
        obs, ledger = sample()
        ledger["events"][0]["posted_sat"] = [1, 1, 1, 0]
        ledger["closing"]["fees_sat"] = [1, 1, 2, 0]
        result = compare(obs, ledger)
        self.assertEqual(result["issues"], ["posting"])
        self.assertEqual(result["legacy_overcount_pattern"], 1)
        self.assertEqual(result["posted_minus_observed_sat"], 2)

    def test_no_netting_across_operations_or_keysets(self):
        obs, ledger = sample()
        # Total and terminal counters still match. Individual postings do not.
        ledger["events"][0]["posted_sat"] = [0, 0, 0, 0]
        ledger["events"][2]["posted_sat"] = [0, 0, 2, 0]
        result = compare(obs, ledger)
        self.assertEqual(result["posting_mismatches"], 2)
        self.assertEqual(result["posted_minus_observed_sat"], 0)
        self.assertEqual(result["result"], "hold")
        ledger["events"][2]["posted_sat"] = [1, 0, 1, 0]
        self.assertIn("counter_rollforward", compare(obs, ledger)["issues"])

    def test_observed_equation_and_conversion_order(self):
        obs, ledger = sample()
        obs["events"][2]["outputs_sat"] += 1
        result = compare(obs, ledger)
        self.assertIn("input_charge", result["issues"])
        self.assertIn("conversion_before_coverage", result["issues"])
        obs, ledger = sample()
        for report in (obs, ledger):
            events = report["events"]
            events[0], events[3] = events[3], events[0]
            events[0]["seq"], events[3]["seq"] = 1, 4
        self.assertEqual(compare(obs, ledger)["issues"], ["conversion_before_coverage"])

    def test_journal_and_baseline(self):
        obs, ledger = sample()
        ledger["events"][1]["amount_sat"] = 2
        self.assertEqual(compare(obs, ledger)["issues"], ["counter_rollforward", "journal_amount"])
        obs, ledger = sample()
        ledger["opening"]["conversions_sat"] = 1
        ledger["closing"]["conversions_sat"] = 2
        self.assertEqual(compare(obs, ledger)["issues"], ["unverified_opening"])

    def test_incomplete_holds(self):
        for mutation in (
            lambda a, b: b.update(window=42),
            lambda a, b: a.update(unit="msat"),
            lambda a, b: b["events"].pop(),
            lambda a, b: b["events"][1].update(ref=80),
            lambda a, b: a["events"][1].update(seq=1),
            lambda a, b: a["events"][0].update(kind="pending"),
            lambda a, b: a["events"][0].update(counts=[1]),
            lambda a, b: a["events"][0].update(counts=[1, 1, 1, 2]),
            lambda a, b: b["events"][0].update(posted_sat=[0, 0, True, 0]),
            lambda a, b: b.update(rates_ppk=[1, 101, 200, 0]),
            lambda a, b: b["events"][0].update(unexpected="private"),
            lambda a, b: a["events"][1].update(amount_sat=1.0),
            lambda a, b: a["events"][2].update(principal_sat=0),
            lambda a, b: b["closing"].update(expenses_sat=-1),
        ):
            pair = sample()
            mutation(*pair)
            with self.assertRaises(Incomplete):
                compare(*pair)

    def test_cli_reports_only_aggregates_and_exit_categories(self):
        with tempfile.TemporaryDirectory() as root:
            paths = [Path(root) / name for name in ["movements", "journal"]]
            tool = Path(__file__).with_name("reconcile_input_fees.py")
            a, b = sample()
            paths[0].write_text(json.dumps(a))
            paths[1].write_text(json.dumps(b))
            for code in (0, 1, 2):
                if code == 1:
                    b["closing"]["expenses_sat"] = 0
                    paths[1].write_text(json.dumps(b))
                elif code == 2:
                    paths[0].write_text('{"version":1,"version":"private"}')
                result = subprocess.run([sys.executable, "-I", "-B", tool, *paths], check=False,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, code)
                self.assertEqual(result.stderr, "")
                self.assertNotIn("private", result.stdout)
                self.assertNotIn('"ref"', result.stdout)
                self.assertNotIn("counts", result.stdout)
                self.assertEqual(json.loads(result.stdout)["authority"], "none")


if __name__ == "__main__":
    unittest.main()
