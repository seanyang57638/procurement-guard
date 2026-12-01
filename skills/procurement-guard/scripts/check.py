"""Exact procurement calculations on a single normalized evidence record."""
import argparse
import json
import re
import sys
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path


EXAMPLES = {
    "quote": dict(comparable=True, quantity=1000, minimum_order=500, quantity_accepted=None,
                  unit_price="2.15", freight=0, one_time_fee=80, currency="CNY"),
    "change": dict(new_total=700, net_received=400, in_transit=50,
                   supplier_quantity=300, supplier_basis="remaining_to_ship"),
    "expiry": dict(received_on="2026-06-01", expires_on="2026-11-28", minimum_days=180),
    "replacement": dict(free_replacement_confirmed=True, original_charge_verified=True,
                        linked=True, billed="90.00", credit="30.00", currency="CNY"),
}
FLAGS = {"quantity_accepted", "comparable", "free_replacement_confirmed", "original_charge_verified", "linked"}


def result(status, code, **details):
    return dict(status=status, code=code, **details)


def missing(fields):
    return result("needs_review", "missing_evidence", fields=fields)


def parse_field(field, value):
    if value is None:
        return None
    if field in FLAGS:
        if not isinstance(value, bool):
            raise ValueError(f"{field} must be true, false or null")
        return value
    if field in {"received_on", "expires_on"}:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError(f"{field} must be YYYY-MM-DD")
        return date.fromisoformat(value)
    if field == "currency":
        if not isinstance(value, str) or not re.fullmatch("[A-Z]{3}", value):
            raise ValueError("currency must be a three-letter uppercase code")
        return value
    if field == "supplier_basis":
        if value not in ("remaining_to_ship", "shipment", "total", "ambiguous"):
            raise ValueError("supplier_basis must be remaining_to_ship, shipment, total or ambiguous")
        return value
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", str(value)):
        raise ValueError(f"{field} must be a nonnegative plain decimal")
    number = Decimal(str(value))
    if field == "quantity" and number == 0:
        raise ValueError("quote quantity must be positive")
    if field == "minimum_days" and number != number.to_integral_value():
        raise ValueError("minimum_days must be a whole number")
    return number


def absent(data, fields):
    return [field for field in fields if data[field] is None]


def quote(data):
    if data["comparable"] is False:
        return result("needs_review", "terms_not_comparable")
    if data["quantity"] is not None and data["minimum_order"] is not None:
        if data["quantity"] < data["minimum_order"]:
            code = "acceptance_conflicts_with_minimum" if data["quantity_accepted"] else "below_minimum_order"
            return result("needs_review", code, minimum_order=data["minimum_order"])
    if data["quantity_accepted"] is False:
        return result("needs_review", "supplier_quantity_not_accepted")
    required = set(data) - {"quantity_accepted"}
    if data["quantity_accepted"] is True:
        required.remove("minimum_order")
    gaps = absent(data, sorted(required))
    if gaps:
        partial = missing(gaps)
        if set(gaps) <= {"freight", "one_time_fee", "currency"}:
            partial["goods"] = data["quantity"] * data["unit_price"]
            if data["currency"] is not None:
                partial["currency"] = data["currency"]
        return partial
    goods = data["quantity"] * data["unit_price"]
    return result("ok", "quote_total", goods=goods, freight=data["freight"],
                  one_time_fee=data["one_time_fee"], currency=data["currency"],
                  total=goods + data["freight"] + data["one_time_fee"])


def change(data):
    total = data["new_total"]
    if total is None:
        return missing(["new_total"])
    facts = {}
    if data["net_received"] is not None:
        remaining_receipt = total - data["net_received"]
        if remaining_receipt < 0:
            return result("difference", "already_over_received", over_received=-remaining_receipt)
        facts["remaining_to_receive"] = remaining_receipt
        if data["in_transit"] is not None:
            remaining_ship = remaining_receipt - data["in_transit"]
            facts["remaining_to_ship"] = max(Decimal(0), remaining_ship)
            if remaining_ship < 0:
                return result("difference", "in_transit_exceeds_remainder",
                              excess_in_transit=-remaining_ship, **facts)
    basis = data["supplier_basis"]
    if basis == "ambiguous":
        return result("needs_review", "ambiguous_supplier_basis", **facts)
    required = ["supplier_basis", "supplier_quantity"]
    if basis in ("remaining_to_ship", "shipment"):
        required.extend(["net_received", "in_transit"])
    gaps = absent(data, required)
    if gaps:
        return result("needs_review", "missing_evidence", fields=gaps, **facts)
    quantity = data["supplier_quantity"]
    if basis == "shipment":
        allowed = facts["remaining_to_ship"]
        over = max(Decimal(0), quantity - allowed)
        return result("difference" if over else "ok",
                      "shipment_exceeds_remaining" if over else "shipment_within_remaining",
                      basis=basis, shipment_quantity=quantity, excess=over,
                      beyond_this_shipment=max(Decimal(0), allowed - quantity), **facts)
    target = total if basis == "total" else facts["remaining_to_ship"]
    difference = quantity - target
    return result("difference" if difference else "ok",
                  "supplier_quantity_differs" if difference else "supplier_quantity_matches",
                  basis=basis, expected=target, difference=difference, **facts)


def expiry(data):
    gaps = absent(data, data)
    if gaps:
        return missing(gaps)
    remaining = (data["expires_on"] - data["received_on"]).days
    minimum = int(data["minimum_days"])
    return result("difference" if remaining < minimum else "ok",
                  "short_shelf_life" if remaining < minimum else "shelf_life_meets_minimum",
                  remaining_days=remaining, minimum_days=minimum,
                  shortfall_days=max(0, minimum - remaining))


def replacement(data):
    flags = ("free_replacement_confirmed", "original_charge_verified", "linked")
    unsupported = [field for field in flags if data[field] is False]
    if unsupported:
        return result("needs_review", "settlement_basis_unconfirmed", fields=unsupported)
    gaps = absent(data, data)
    if gaps:
        return missing(gaps)
    net = data["billed"] - data["credit"]
    if net < 0:
        code = "excess_credit"
    elif net > 0:
        code = "partially_credited" if data["credit"] else "uncredited_charge"
    else:
        code = "fully_credited" if data["billed"] else "no_charge"
    return result("difference" if net else "ok", code, billed=data["billed"],
                  credit=data["credit"], net_charge=net, currency=data["currency"])


CHECKS = {"quote": quote, "change": change, "expiry": expiry, "replacement": replacement}


def evaluate(record):
    if not isinstance(record, dict):
        raise ValueError("input must be one JSON object")
    kind = record.get("kind")
    if not isinstance(kind, str) or kind not in CHECKS:
        raise ValueError("kind must be one of " + ", ".join(CHECKS))
    unexpected = set(record) - {"kind"} - set(EXAMPLES[kind])
    if unexpected:
        raise ValueError("unknown fields: " + ", ".join(sorted(unexpected)))
    data = {key: parse_field(key, record.get(key)) for key in EXAMPLES[kind]}
    # Preserve all digits of products and additions, including mixed decimal scales.
    with localcontext() as context:
        numbers = [v.as_tuple() for v in data.values() if isinstance(v, Decimal)]
        context.prec = max(28, sum(len(n.digits) + abs(n.exponent) + 2 for n in numbers))
        return dict(kind=kind, **CHECKS[kind](data))


def unique_fields(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError(f"duplicate field: {key}")
        record[key] = value
    return record


def main():
    examples = "\n".join(json.dumps(dict(kind=k, **v)) for k, v in EXAMPLES.items())
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples (one object per invocation):\n" + examples +
               "\nUse null or omit fields for unknowns. Explicit 0 means verified zero."
               "\nFor quote, explicit quantity_accepted=true can establish eligibility when minimum_order is unknown."
               "\nFor change, use total for the whole order, remaining_to_ship for all remaining dispatches,"
               "\nshipment for this batch only, or ambiguous when unclear. Shipment checks the upper bound."
               "\nFor shipment, beyond_this_shipment is open quantity outside this batch."
               "\nExpiry uses expiration date minus receipt date in calendar days."
               "\nA positive change difference means supplier quantity exceeds the calculated target."
               "\nFor replacement, billed and credit are nonnegative amounts tied to the same charge.\nOriginal charge verified means previously settled or independently billed and reconciled this period."
               "\nExit 0: valid check, including findings. Exit 2: invalid input.")
    parser.add_argument("input", nargs="?", default="-", help="UTF-8 JSON file; default: stdin")
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read() if args.input == "-" else Path(args.input).read_bytes()
        record = json.loads(raw.decode("utf-8-sig"), parse_float=str, object_pairs_hook=unique_fields)
        answer = evaluate(record)
    except (ValueError, OSError) as error:
        print(json.dumps(dict(status="error", message=str(error))), file=sys.stderr)
        return 2
    print(json.dumps(answer, default=lambda number: format(number, "f"), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
