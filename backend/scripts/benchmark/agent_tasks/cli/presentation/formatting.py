"""Formatting for terminal summaries."""

import unicodedata


def _visible(char: str) -> bool:
    """A printable character, or a space separator such as the ideographic space of a CJK path.

    Control characters, line and paragraph separators and format characters
    are not: they can move the cursor or reorder the line.
    """
    return char.isprintable() or unicodedata.category(char) == "Zs"


def plain(text: str) -> str:
    """Keep paths and config-derived labels on a single terminal line."""
    return "".join(char if _visible(char) else "?" for char in text)


def fields(rows: list[tuple[str, str]]) -> str:
    width = max(len(label) for label, _ in rows)
    return "\n".join(f"  {label:<{width}}  {plain(value)}" for label, value in rows)


def table(headers: list[str], rows: list[list[str]], *, text: tuple[int, ...] = ()) -> str:
    """Labels in the first column on the left, figures in the others on the right.

    ``text`` names the further columns that hold words, which read from the left.
    """
    cells = [[plain(cell) for cell in row] for row in (headers, *rows)]
    widths = [max(len(row[column]) for row in cells) for column in range(len(headers))]
    lines = []
    for row in cells:
        parts = [cell.ljust(width) if column == 0 or column in text else cell.rjust(width) for column, (cell, width) in enumerate(zip(row, widths, strict=True))]
        lines.append(("  " + "  ".join(parts)).rstrip())
    return "\n".join(lines)


def next_command(command: str) -> str:
    if not all(_visible(char) for char in command):
        return "Next  Command omitted because a path or argument contains control characters."
    return f"Next  uv run python -m scripts.benchmark.agent_tasks {command}"


def duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}m{seconds:02d}s"


def tokens(value: int | None, complete: bool) -> str:
    if value is None:
        return "N/A"
    return f"{value:,}" if complete else f">={value:,}"
