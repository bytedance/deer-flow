"""Render a compaction-eval scorecard as a terminal table + markdown."""

from __future__ import annotations

import json
import sys
from pathlib import Path

# "before tail" is recall on the questions every policy answers from its summary: the
# comparison of summary quality. "tail" is recall on the exam's kept tail, a sanity check.
HEADERS = ("policy", "recall", "before tail", "tail", "tokens before", "tokens after", "kept", "sec")


def _pct(value) -> str:
    return "-" if value is None else f"{value}%"


def _rows(summaries: list[dict]) -> list[tuple[str, ...]]:
    rows = []
    for s in sorted(summaries, key=lambda s: -s["recall_pct"]):
        before = s.get("before_tokens", 0)
        after = s.get("after_tokens", 0)
        kept = f"{100 * after / before:.1f}%" if before else "?"
        recall = f"{s['recall_pct']}%"
        if s.get("repetitions", 1) > 1:  # mean, then the range over repetitions
            recall += f" ({s['recall_pct_min']}-{s['recall_pct_max']}, n={s['repetitions']})"
        rows.append(
            (
                s["policy"],
                recall,
                _pct(s.get("recall_pct_before")),
                _pct(s.get("recall_pct_tail")),
                f"{before:,}",
                f"{after:,}",
                kept,
                str(s.get("compress_seconds", "-")),
            )
        )
    return rows


def render_report(summaries: list[dict], md_path: Path) -> Path:
    """Print the comparison table and write it as markdown to ``md_path``."""
    rows = _rows(summaries)

    widths = [max(len(HEADERS[i]), *(len(r[i]) for r in rows)) for i in range(len(HEADERS))]
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(HEADERS))
    print(line)
    print("-" * len(line))
    for r in rows:
        print("  ".join(r[i].ljust(widths[i]) for i in range(len(HEADERS))))

    md = ["| " + " | ".join(HEADERS) + " |", "|" + "|".join("---" for _ in HEADERS) + "|"]
    for r in rows:
        md.append("| " + " | ".join(r) + " |")
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"\nmarkdown -> {md_path}")
    return md_path


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: report.py <results_dir>")
    out_dir = Path(sys.argv[1])
    cards = sorted(out_dir.glob("scorecard-*.json"), key=lambda p: p.stat().st_mtime)
    if not cards:
        sys.exit(f"no scorecard-*.json in {out_dir}")
    card = cards[-1]
    render_report(json.loads(card.read_text(encoding="utf-8")), card.with_suffix(".md"))


if __name__ == "__main__":
    main()
