"""Replay the field case from the source CSVs.

Supplier wording, drawing approval, fee promises and batch concessions are
interpreted by the Skill. The explicitly numbered references below identify
its normalized inputs to the deterministic checks, not an NLP benchmark.
"""
import csv
import sys
import unittest
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/procurement-guard/scripts"))
from check import evaluate

DATA = ROOT / "examples/field-test"
EAST, WEST = "PO-582/10", "PO-583/10"


def records(filename):
    with (DATA / filename).open(encoding="utf-8-sig", newline="") as stream:
        return {row["记录定位"]: row for row in csv.DictReader(stream)}


class FieldCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.requests = records("01-请购.csv")
        cls.quotes = records("02-供应商原始报价.csv")
        cls.orders = records("03-审批与采购单.csv")
        cls.warehouse = records("04-仓库与物流.csv")
        cls.statement = records("05-供应商月结单.csv")

    def test_request_lineage(self):
        urgent, followup, west = (self.requests[key] for key in ("R01", "R02", "R03"))
        for field in ("需求来源", "成本中心", "收货点", "料号", "数量"):
            self.assertEqual(urgent[field], followup[field])
        self.assertNotEqual(west["需求来源"], urgent["需求来源"])
        self.assertEqual(self.requests["R04"]["状态"], "已关联原采购单")
        self.assertEqual(self.orders["T04"]["关联"], urgent["单号"] + "/" + urgent["行"])
        self.assertEqual(self.orders["T08"]["关联"], west["单号"] + "/" + west["行"])

    def test_quote_units_and_missing_freight(self):
        rolls = int(self.requests["R01"]["数量"])
        # Multipliers and divisors indexed by the supplier's actual unit and pack.
        conversions = {("每卷", "500米/卷"): (1, 1), ("每米", "500米/卷"): (500, 1),
                       ("每箱", "6卷/箱且每卷500米"): (1, 6)}
        freight = {"含运": 0, "每单另420元": 420, "待仓库核价": None}
        totals = {}
        for key, row in self.quotes.items():
            num, den = conversions[row["计价单位"], row["规格"]]
            qty, remainder = divmod(rolls * num, den)
            self.assertEqual(remainder, 0, row["报价单号"])
            minimum = {"12至100卷": 12, "60卷起": 60 * num, "整箱起售": 1}[row["批量条件"]]
            if row["批量条件"] == "12至100卷":
                self.assertLessEqual(rolls, 100)
            out = evaluate(dict(kind="quote", comparable=True, quantity=qty, minimum_order=minimum,
                                currency=row["报价货币"], unit_price=row["含税报价"],
                                one_time_fee=None if key == "Q03" else 0,
                                freight=freight[row["送北区东仓运费"]]))
            if key == "Q03":
                # Q03 excludes a plate fee only; other one-time extras remain unconfirmed.
                self.assertEqual((out["goods"], out["currency"]), (10200, "CNY"))
                self.assertEqual((out["status"], out["fields"]), ("needs_review", ["freight", "one_time_fee"]))
                self.assertNotIn("total", out)
            else:
                totals[key] = out["total"]
        self.assertEqual(totals, {"Q01": 10800, "Q02": 10920})

    def test_change_with_in_transit_and_partial_confirmation(self):
        # T10 approved total and J02/J04/J06 quantity meanings were read from prose.
        history = [row for row in self.warehouse.values()
                   if row["订单行"] == EAST and row["业务时点"] <= "2026-08-12 09:00"]
        received = sum(int(r["数量卷"]) for r in history if r["业务动作"] == "实收入仓")
        # W02 says the shipment was still in transit at this snapshot.
        transit = sum(int(r["数量卷"]) for r in history if r["业务动作"] == "出库发运")
        base = dict(kind="change", new_total=54, net_received=received, in_transit=transit)
        unclear = evaluate(dict(base, supplier_basis="ambiguous", supplier_quantity=24))
        first = evaluate(dict(base, supplier_basis="shipment", supplier_quantity=24))
        revised = evaluate(dict(base, supplier_basis="remaining_to_ship", supplier_quantity=18))
        dated_batch = evaluate(dict(base, supplier_basis="shipment", supplier_quantity=12))
        self.assertEqual(unclear["status"], "needs_review")
        self.assertEqual((first["remaining_to_receive"], first["remaining_to_ship"], first["excess"]),
                         (30, 18, 6))
        self.assertEqual(revised["difference"], 0)
        self.assertEqual(dated_batch["beyond_this_shipment"], 6)

    def test_actual_receipts_and_expiry(self):
        # T01 supplies the 150-day minimum. T04/T10 require east delivery on August 20.
        quantities = defaultdict(int)
        exceptions = []
        for row in self.warehouse.values():
            if row["业务动作"] != "实收入仓":
                continue
            quantities[row["订单行"]] += int(row["数量卷"])
            arrival = row["业务时点"].split()[0]
            out = evaluate(dict(kind="expiry", received_on=arrival, expires_on=row["到期日"],
                                minimum_days=150))
            if out["status"] == "difference":
                late = (date.fromisoformat(arrival) - date(2026, 8, 20)).days
                exceptions.append((row["批号"], int(row["数量卷"]), late, out["remaining_days"], out["shortfall_days"]))
        self.assertEqual(dict(quantities), {EAST: 54, WEST: 12})
        self.assertEqual(exceptions, [("E4", 6, 2, 120, 30)])
        self.assertEqual(self.warehouse["W08"]["批号"], exceptions[0][0])
        self.assertEqual(self.warehouse["W08"]["业务动作"], "单批让步验收")

    def test_month_end_credits_and_order_totals(self):
        posted = [r for r in self.statement.values() if r["记录状态"] == "已列本期"]
        balance = defaultdict(Decimal)
        for row in posted:
            amt = Decimal(row["带符号金额"])
            self.assertEqual(Decimal(row["数量"]) * Decimal(row["含税单价或单笔额"]), amt)
            balance[row["订单行"]] += amt
        replacement_receipt = self.warehouse["W10"]
        replacement_doc = replacement_receipt["凭证"].split("/")[0]
        charge, = [r for r in posted if r["订单行"] == EAST and r["关联仓单或凭证"] == replacement_doc]
        self.assertEqual(charge["数量"], replacement_receipt["数量卷"])
        # M02 and M05 identify the free replacement and the only posted east credit.
        east_credit, = [r for r in posted if r["订单行"] == EAST and r["关联仓单或凭证"] == "CN-E08"]
        self.assertIn(charge["账单行"], east_credit["摘要"])
        out = evaluate(dict(kind="replacement", free_replacement_confirmed=True,
                            original_charge_verified=True, linked=True, currency="CNY",
                            billed=charge["带符号金额"], credit=-Decimal(east_credit["带符号金额"])))
        self.assertEqual((out["code"], out["net_charge"]), ("partially_credited", 360))
        discount, = [r for r in posted if r["订单行"] == WEST and r["关联仓单或凭证"] == self.orders["T11"]["凭证"]]
        self.assertEqual(Decimal(discount["带符号金额"]), -180)
        self.assertEqual(dict(balance), {EAST: 10080, WEST: 1980})
        billed = sum(balance.values())
        self.assertEqual(billed, Decimal(self.statement["S06"]["带符号金额"]))
        self.assertEqual((billed, billed - out["net_charge"]), (12060, 11700))


if __name__ == "__main__":
    unittest.main()
