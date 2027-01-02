"""Derive the benchmark CSV from the downloaded UQV100 query-variations file.

The benchmark never downloads data. The caller downloads
uqv100-query-variations-and-estimates.tsv (Figshare article 3180694, version 4,
file id 5515937) and passes its path with --input.

The input is verified against a pinned SHA-256 before it is parsed. For each
backstory the five most frequent distinct human queries are kept, where queries
are normalized (Unicode NFKC, lower-cased, whitespace collapsed) before they are
counted, so spelling-case and spacing variants of one query count once. Ties
break on ascending query text, so the same input always yields the same file.
"""

import argparse
import csv
import hashlib
import io
import sys
import unicodedata
from collections import Counter
from datetime import date
from pathlib import Path

FILENAME = "uqv100-query-variations-and-estimates.tsv"
EXPECTED_SHA256 = "e09413bf5fed8b648c77a23e790bec6a8f910e7a36da65bd45f3e4bcb7e11df0"
OUTPUT_NAME = "uqv100_evaluation_dataset.csv"
OUTPUT_COLUMNS = ["UQV100Id", "Backstory", "Top 5 SpelledNormQueries"]
SOURCE_COLUMNS = ["UQV100Id", "Backstory", "SpelledNormQuery"]
TOP_N = 5
SEPARATOR = "|"
RUNS_DIR = Path(__file__).resolve().parent / "runs"


def normalize(query: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", query).casefold().split())


def read_verified(path: Path, expected_sha256: str | None = None) -> bytes:
    expected_sha256 = expected_sha256 or EXPECTED_SHA256
    data = path.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha256.lower():
        raise ValueError(f"{path} is not the pinned UQV100 file: SHA-256 {actual}, expected {expected_sha256}")
    return data


def derive(data: bytes) -> list[dict[str, str]]:
    """Return one row per backstory, in first-appearance order."""
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), delimiter="\t")
    missing = [c for c in SOURCE_COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"missing columns: {', '.join(missing)}")
    backstories: dict[str, str] = {}
    counts: dict[str, Counter[str]] = {}
    for row in reader:  # only the three kept columns are read; the rest are dropped
        uid = row["UQV100Id"]
        backstories.setdefault(uid, row["Backstory"].strip())
        query = normalize(row["SpelledNormQuery"])
        counts.setdefault(uid, Counter())
        if query:
            counts[uid][query] += 1
    rows = []
    for uid, backstory in backstories.items():
        freq = counts[uid]
        top = sorted(freq, key=lambda q: (-freq[q], q))[:TOP_N]
        rows.append({OUTPUT_COLUMNS[0]: uid, OUTPUT_COLUMNS[1]: backstory, OUTPUT_COLUMNS[2]: SEPARATOR.join(top)})
    return rows


def write_csv(rows: list[dict[str, str]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def output_path(runs_dir: Path | None = None, today: date | None = None) -> Path:
    runs_dir = runs_dir or RUNS_DIR
    return runs_dir / (today or date.today()).strftime("%d-%m-%y") / "dataset" / OUTPUT_NAME


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--input", type=Path, required=True, help=f"Path to {FILENAME}, downloaded manually from Figshare article 3180694, version 4")
    args = parser.parse_args(argv)
    try:
        rows = derive(read_verified(args.input.expanduser()))
        out = output_path()
        write_csv(rows, out)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"path: {out}")
    print(f"rows: {len(rows)}")
    print(f"sha256: {hashlib.sha256(out.read_bytes()).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
