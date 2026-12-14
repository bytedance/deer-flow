"""Choose terminal features separately for results on stdout and progress on stderr."""

import os
import sys
from typing import TextIO


def interactive(stream: TextIO) -> bool:
    return stream.isatty() and os.environ.get("TERM") != "dumb" and os.name != "nt"


def terminal_size(stream: TextIO) -> tuple[int, int]:
    try:
        columns, lines = os.get_terminal_size(stream.fileno())
    except (AttributeError, OSError, ValueError):
        columns = lines = 0
    # Never wrap or scroll by writing the bottom right cell.
    return max(1, (columns or 80) - 1), max(1, (lines or 24) - 1)


def title(text: str) -> str:
    if interactive(sys.stdout) and "NO_COLOR" not in os.environ:
        return f"\033[1;32m{text}\033[0m"
    return text
