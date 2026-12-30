#!/usr/bin/env python3
"""Check a reported signed percentage change, not the truth of its inputs."""

import argparse
import json
import re
import sys
from fractions import Fraction


class ArithmeticParser(argparse.ArgumentParser):
    def error(self, message: str):
        # Malformed argv uses the same machine-readable contract as invalid values.
        raise ValueError(message)


def parse_decimal(value: str | None, name: str) -> tuple[Fraction, int]:
    if value is None or not value.strip():
        raise ValueError(f"{name} is missing")
    value = value.strip()
    if not re.fullmatch(r"[+-]?[0-9]{1,24}(?:\.[0-9]{1,12})?", value):
        raise ValueError(
            f"{name} must be a finite plain decimal (24 integer, 12 fractional digits maximum)"
        )
    return Fraction(value), len(value.partition(".")[2])


def format_scaled(value: int, places: int) -> str:
    sign = "-" if value < 0 else ""
    whole, fractional = divmod(abs(value), 10**places)
    if not places:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{fractional:0{places}d}"


def main() -> int:
    parser = ArithmeticParser(description=__doc__)
    parser.add_argument("--baseline", help="Original value; must be positive")
    parser.add_argument("--current", help="New value")
    parser.add_argument("--baseline-unit", help="Unit of the original value")
    parser.add_argument("--current-unit", help="Unit of the new value")
    parser.add_argument("--claimed-percent", help="Signed numeric percent, without %%")

    try:
        args = parser.parse_args()
        baseline, _ = parse_decimal(args.baseline, "baseline")
        current, _ = parse_decimal(args.current, "current")
        claimed, places = parse_decimal(args.claimed_percent, "claimed percent")
        if baseline == 0:
            raise ValueError("baseline is zero; the percentage denominator is zero")
        if baseline < 0:
            raise ValueError("baseline must be positive for this helper")
        baseline_unit = (args.baseline_unit or "").strip()
        current_unit = (args.current_unit or "").strip()
        if not baseline_unit or not current_unit:
            raise ValueError("both input units are required")
        if baseline_unit != current_unit:
            raise ValueError("input units differ; normalize compatible units first")
    except ValueError as exc:
        print(json.dumps({"arithmetic_status": "not_checkable", "reason": str(exc)}))
        print(f"not_checkable: {exc}", file=sys.stderr)
        return 2

    # Fraction arithmetic and rounding are exact, including near-half ties.
    scale = 10**places
    computed = round(100 * (current - baseline) / baseline * scale)
    matches = computed == claimed * scale
    print(
        json.dumps(
            {
                "arithmetic_status": "match" if matches else "mismatch",
                "computed_percent_change": format_scaled(computed, places),
                "reported_decimal_places": places,
            }
        )
    )
    if not matches:
        print(
            "mismatch: supplied values do not yield the reported percentage",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
