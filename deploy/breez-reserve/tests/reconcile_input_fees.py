#!/usr/bin/env python3
"""Compare two independently prepared sat fee histories. No wallet, DB or network access."""
import argparse
import json
from pathlib import Path


class Incomplete(ValueError):
    """Inputs cannot establish an unambiguous common interval."""


def require(ok):
    if not ok:
        raise Incomplete()


def fields(row, *names):
    require(type(row) is dict and row.keys() == set(names))


def number(value, minimum=0):
    require(type(value) is int and minimum <= value <= 2**63 - 1)
    return value


def vector(values, size):
    require(type(values) is list and len(values) == size)
    return [number(value) for value in values]


def read(path):
    def unique(pairs):
        row = dict(pairs)
        require(len(row) == len(pairs))
        return row

    with path.open("rb") as stream:
        raw = stream.read(16 * 1024 * 1024 + 1)
    require(len(raw) <= 16 * 1024 * 1024)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)


def header(report, *extra):
    fields(report, "version", "window", "unit", "rates_ppk", "count", "events", *extra)
    require(number(report["version"]) == 1 and report["unit"] == "sat")
    require(type(report["events"]) is list and len(report["events"]) == number(report["count"], 1))
    rates = report["rates_ppk"]
    require(type(rates) is list and 1 <= len(rates) <= 256)
    return number(report["window"], 1), report["count"], vector(rates, len(rates))


def counters(row, size):
    fields(row, "fees_sat", "conversions_sat", "expenses_sat")
    return (vector(row["fees_sat"], size), number(row["conversions_sat"]), number(row["expenses_sat"]))


def charges(rates, counts):
    """Independent integer reference. Slot order is ascending original keyset ID."""
    units = [rate * count for rate, count in zip(rates, counts, strict=True)]
    expected = -(-sum(units) // 1000)
    legacy = [-(-value // 1000) for value in units]
    split = [value // 1000 for value in units]
    # A stable sort preserves the keyset order for equal fractional remainders.
    order = sorted(range(len(units)), key=lambda i: units[i] % 1000, reverse=True)
    for slot in order[:expected - sum(split)]:
        split[slot] += 1
    return number(expected), split, legacy


def compare(movements, journal):
    window, count, rates = header(movements)
    require(header(journal, "opening", "closing") == (window, count, rates))
    size = len(rates)
    opening = counters(journal["opening"], size)
    closing = counters(journal["closing"], size)
    fees, converted, expenses = opening[0].copy(), opening[1], opening[2]
    issues = set()
    # Opening counters alone cannot prove what was earned before this window.
    if any(fees) or converted or expenses:
        issues.add("unverified_opening")
    expected_sat = charged_sat = posted_sat = 0
    mixed = legacy = bad_charge = bad_split = 0
    routing = conversions = costs = 0
    seen = set()
    for seq, (event, entry) in enumerate(zip(movements["events"], journal["events"], strict=True), 1):
        common = ("seq", "ref", "kind")
        for row in (event, entry):
            require(type(row) is dict and number(row.get("seq")) == seq)
            number(row.get("ref"), 1)
            require(row.get("kind") in ("swap", "melt", "conversion", "expense"))
        require(all(event[k] == entry[k] for k in common) and event["ref"] not in seen)
        seen.add(event["ref"])
        kind = event["kind"]
        if kind in ("swap", "melt"):
            fields(event, *common, "counts", "inputs_sat", "outputs_sat", "principal_sat", "routing_sat")
            fields(entry, *common, "posted_sat")
            counts = vector(event["counts"], size)
            posts = vector(entry["posted_sat"], size)
            inputs = number(event["inputs_sat"], 1)
            outputs = number(event["outputs_sat"])
            principal = number(event["principal_sat"])
            fee = number(event["routing_sat"])
            require(0 < sum(counts) <= inputs)
            if kind == "swap":
                require(outputs > 0 and principal == fee == 0)
            else:
                require(principal > 0)
            # Use actual change and route cost. The quoted reserve is not an expense.
            actual = inputs - outputs - principal - fee
            target, split, old = charges(rates, counts)
            if actual != target:
                bad_charge += 1
                issues.add("input_charge")
            if posts != split:
                bad_split += 1
                issues.add("posting")
                if posts == old and sum(old) > target:
                    legacy += 1
            mixed += sum(n > 0 for n in counts) > 1
            expected_sat += target
            charged_sat += actual
            posted_sat += sum(posts)
            routing += fee
            fees = [number(a + b) for a, b in zip(fees, posts, strict=True)]
        else:
            fields(event, *common, "amount_sat")
            fields(entry, *common, "amount_sat")
            value = number(event["amount_sat"], 1)
            recorded = number(entry["amount_sat"], 1)
            if value != recorded:
                issues.add("journal_amount")
            if kind == "expense":
                expenses = number(expenses + recorded)
                costs += value
            else:
                conversions += value
                converted = number(converted + recorded)
                # Subsequent earnings cannot cover an earlier unsupported conversion.
                if conversions + costs > min(charged_sat, expected_sat, posted_sat):
                    issues.add("conversion_before_coverage")
    if (fees, converted, expenses) != closing:
        issues.add("counter_rollforward")
    return {
        "result": "hold" if issues else "matched_window",
        "authority": "none", "issues": sorted(issues), "events": count,
        "mixed": mixed, "legacy_overcount_pattern": legacy,
        "charge_mismatches": bad_charge, "posting_mismatches": bad_split,
        "expected_input_sat": expected_sat, "observed_input_sat": charged_sat,
        "posted_input_sat": posted_sat, "posted_minus_observed_sat": posted_sat - charged_sat,
        "routing_sat": routing, "conversions_sat": conversions, "issuer_expenses_sat": costs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("movements", type=Path)
    parser.add_argument("journal", type=Path)
    args = parser.parse_args()
    try:
        report = compare(read(args.movements), read(args.journal))
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"result": "hold", "issues": ["incomplete_evidence"], "authority": "none"}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report["result"] == "matched_window" else 1


if __name__ == "__main__":
    raise SystemExit(main())
