"""Show the single publication point and the IDs needed for a later invocation."""

import json
from pathlib import Path

from .console import diagnostic


def present(root: Path, events: list[dict], *, machine: bool) -> None:
    if machine:
        print(json.dumps({"archive": str(root), "events": events}, indent=2))
        return
    for event in events:
        print(event["stage"], event["status"], event["id"])
        if event["stage"] == "plan" and event.get("design"):
            print("Design", root / "designs" / event["design"])
        if event.get("recorded"):
            print("Run", root / "runs" / event["run"])
        if event.get("reason"):
            diagnostic(event["reason"])
    print("Index", root / "index.md")
