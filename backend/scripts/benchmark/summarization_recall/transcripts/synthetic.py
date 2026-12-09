"""Synthetic transcript generator for compaction eval harness.

It generates a small synthetic transcript so CI smoke tests run without real data.
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any

# One fact is planted every 10th turn, so 150 turns plant 15: one per question
# at the runner's default ``--questions 15``.
DEFAULT_TURNS = 150


def synthetic_transcript(n_turns: int = DEFAULT_TURNS, seed: int = 7) -> list[dict[str, Any]]:
    """Deterministic fake transcript with plantable facts for smoke tests.

    Every 10th turn plants a distinctive fact ("The deploy code for region
    N is XYZ") so smoke tests can assert recall mechanics without an LLM.
    """
    rng = random.Random(seed)
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "You are a test agent."},
        {"role": "user", "content": "Work through the checklist and remember the codes."},
    ]
    for i in range(n_turns):
        fact = ""
        if i % 10 == 0:
            fact = f" The deploy code for region {i // 10} is Z{rng.randint(1000, 9999)}."
        msgs.append(
            {
                "role": "assistant",
                "content": f"Working on step {i}.{fact}",
                "tool_calls": [
                    {
                        "id": f"c{i}",
                        "function": {"name": "terminal", "arguments": json.dumps({"command": f"echo step {i}"})},
                    }
                ],
            }
        )
        msgs.append(
            {
                "role": "tool",
                "tool_call_id": f"c{i}",
                "content": ("step output " * 200) + f"result-{i}",
            }
        )
    msgs.append({"role": "assistant", "content": "Checklist complete."})
    return msgs


def write_synthetic_transcript(path: Path, n_turns: int = DEFAULT_TURNS, seed: int = 7) -> Path:
    """Generate the deterministic synthetic transcript and write it to ``path``.

    The file is labelled ``"synthetic": true`` with its generator settings, which
    the runner copies into the run metadata.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"synthetic": True, "generator": {"n_turns": n_turns, "seed": seed}, "messages": synthetic_transcript(n_turns, seed)}
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return path


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Write the synthetic transcript to a JSON file.")
    ap.add_argument("--out", required=True, help="output path, e.g. runs/synthetic_transcript.json")
    ap.add_argument("--turns", type=int, default=DEFAULT_TURNS)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    print(f"wrote {write_synthetic_transcript(Path(a.out), a.turns, a.seed)}")
