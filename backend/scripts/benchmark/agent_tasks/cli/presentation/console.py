"""Choose terminal features separately for results on stdout and progress on stderr."""

import os
import sys
from typing import TextIO


def diagnostic(message: str) -> None:
    # print(file=None) falls back to stdout, which belongs to the result.
    if sys.stderr is not None:
        try:
            print(message, file=sys.stderr)
        except (AttributeError, OSError, ValueError):
            pass


def interactive(stream: TextIO | None) -> bool:
    try:
        return stream is not None and stream.isatty() and os.environ.get("TERM") != "dumb" and os.name != "nt"
    except (AttributeError, OSError, ValueError):
        return False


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


def fit(text: str, width: int) -> tuple[str, int]:
    """Clip at a terminal cell boundary so wide labels cannot wrap a frame."""
    if text.isascii():
        return text[:width], min(len(text), width)
    import unicodedata

    used = 0
    for index, char in enumerate(text):
        cells = 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if used + cells > width:
            return text[:index], used
        used += cells
    return text, used
