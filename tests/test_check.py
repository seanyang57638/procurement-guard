"""Regression checks for the published JSON calculator and its CLI."""
import importlib.util
import json
import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills/procurement-guard/scripts/check.py"
SPEC = importlib.util.spec_from_file_location("procurement_check", SCRIPT)
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)


def check(kind, **overrides):
    fields = dict(CHECK.EXAMPLES[kind])
    fields.update(overrides)
    return CHECK.evaluate(dict(kind=kind, **fields))


class QuoteTests(unittest.TestCase):
    def test_freight_and_once_only_fee(self):
        out = check("quote", quantity=1000, unit_price="2.15", freight="0.23", one_time_fee=80)
        self.assertEqual(out["total"], Decimal("2230.23"))

    def test_unknown_freight_is_not_free(self):
        out = check("quote", freight=None)
        self.assertEqual((out["status"], out["fields"]), ("needs_review", ["freight"]))

    def test_terms_and_moq(self):
        self.assertEqual(check("quote", comparable=False)["code"], "terms_not_comparable")
        self.assertEqual(check("quote", minimum_order=1001)["code"], "below_minimum_order")
        self.assertEqual(check("quote", minimum_order=1000)["status"], "ok")

    def test_specific_quantity_accepted_without_general_minimum(self):
        self.assertEqual(check("quote", minimum_order=None, quantity_accepted=True)["status"], "ok")
        self.assertEqual(check("quote", minimum_order=None)["fields"], ["minimum_order"])
        out = check("quote", minimum_order=1100, quantity_accepted=True)
        self.assertEqual(out["code"], "acceptance_conflicts_with_minimum")
        self.assertEqual(check("quote", quantity_accepted=False)["code"], "supplier_quantity_not_accepted")

    def test_large_exact_product(self):
        out = check("quote", quantity="999999999999999999999999999999", unit_price="0.00000001",
                    minimum_order=0, freight="0.00000001", one_time_fee=0)
        self.assertEqual(out["total"], Decimal("10000000000000000000000"))


class ChangeTests(unittest.TestCase):
    def test_remaining_to_ship_excludes_in_transit(self):
        out = check("change")
        self.assertEqual((out["remaining_to_receive"], out["expected"], out["difference"]), (300, 250, 50))

    def test_confirmation_of_total_compares_like_with_like(self):
        self.assertEqual(check("change", supplier_basis="total", supplier_quantity=700)["status"], "ok")
        self.assertEqual(check("change", supplier_basis="total", supplier_quantity=300)["difference"], -400)

    def test_total_needs_no_logistics_snapshot(self):
        for qty, status in [(700, "ok"), (600, "difference")]:
            with self.subTest(qty=qty):
                out = check("change", net_received=None, in_transit=None,
                            supplier_basis="total", supplier_quantity=qty)
                self.assertEqual((out["status"], out["expected"]), (status, 700))
        out = check("change", new_total=430, supplier_quantity=430, supplier_basis="total")
        self.assertEqual(out["code"], "in_transit_exceeds_remainder")

    def test_one_shipment_only_checks_upper_bound(self):
        for qty, status, excess, outside in [(100, "ok", 0, 150), (250, "ok", 0, 0),
                                            (260, "difference", 10, 0)]:
            with self.subTest(qty=qty):
                out = check("change", supplier_basis="shipment", supplier_quantity=qty)
                self.assertEqual((out["status"], out["excess"], out["beyond_this_shipment"]),
                                 (status, excess, outside))
        self.assertEqual(check("change", supplier_basis="shipment", in_transit=None)["fields"], ["in_transit"])

    def test_ambiguous_and_missing(self):
        self.assertEqual(check("change", supplier_basis="ambiguous")["code"], "ambiguous_supplier_basis")
        self.assertEqual(check("change", in_transit=None)["status"], "needs_review")
        self.assertEqual(check("change", net_received=None)["fields"], ["net_received"])

    def test_material_already_received_or_in_transit(self):
        self.assertEqual(check("change", new_total=350, supplier_quantity=None)["over_received"], 50)
        self.assertEqual(check("change", new_total=430, supplier_basis="ambiguous")["excess_in_transit"], 20)

    def test_cancel_entire_unfulfilled_quantity(self):
        out = check("change", new_total=0, net_received=0, in_transit=0, supplier_quantity=0)
        self.assertEqual((out["status"], out["remaining_to_ship"]), ("ok", 0))


class ExpiryTests(unittest.TestCase):
    def test_threshold_and_one_day_short(self):
        self.assertEqual(check("expiry")["status"], "ok")
        self.assertEqual(check("expiry", expires_on="2026-11-27")["shortfall_days"], 1)

    def test_arrived_after_expiry(self):
        self.assertEqual(check("expiry", expires_on="2026-05-31")["remaining_days"], -1)

    def test_missing_contract_and_impossible_date(self):
        self.assertEqual(check("expiry", minimum_days=None)["status"], "needs_review")
        with self.assertRaises(ValueError):
            check("expiry", expires_on="2026-02-29")


class ReplacementTests(unittest.TestCase):
    def test_all_credit_states(self):
        for billed, credit, code, net in [(0, 0, "no_charge", 0), (90, 0, "uncredited_charge", 90),
                                          (90, 30, "partially_credited", 60), (90, 90, "fully_credited", 0),
                                          (90, 95, "excess_credit", -5)]:
            with self.subTest(code=code):
                out = check("replacement", billed=billed, credit=credit)
                self.assertEqual((out["code"], out["net_charge"]), (code, net))

    def test_unconfirmed_link_or_absent_credit(self):
        self.assertEqual(check("replacement", linked=False)["status"], "needs_review")
        self.assertEqual(check("replacement", original_charge_verified=None)["fields"], ["original_charge_verified"])
        self.assertEqual(check("replacement", credit=None)["fields"], ["credit"])


class InputTests(unittest.TestCase):
    def test_invalid_values(self):
        for kind, bad in [("quote", {"quantity": 0}), ("change", {"net_received": -1}),
                          ("expiry", {"minimum_days": "1.5"}), ("replacement", {"credit": True}),
                          ("quote", {"comparable": "true"}), ("change", {"supplier_basis": "guess"}),
                          ("quote", {"currency": "?"}), ("expiry", {"days": 80})]:
            with self.subTest(kind=kind, bad=bad), self.assertRaises(ValueError):
                check(kind, **bad)

    def test_stdin_and_difference_exit_code(self):
        example = dict(kind="change", **CHECK.EXAMPLES["change"])
        run = self.cli(json.dumps(example))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["difference"], "50")

    def test_bad_json_duplicate_key_and_unknown_rule(self):
        for raw in ["{", '{"kind":"change","new_total":4,"new_total":40}', '{"kind":"unknown"}']:
            with self.subTest(raw=raw):
                run = self.cli(raw)
                self.assertEqual(run.returncode, 2)
                self.assertEqual(json.loads(run.stderr)["status"], "error")

    @staticmethod
    def cli(raw):
        return subprocess.run([sys.executable, "-B", str(SCRIPT), "-"], input=raw, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
