"""Mention boundaries shared by worker, skill and extension edit replay."""

import unicodedata
from collections.abc import Iterator


def iter_mention_starts(text: str) -> Iterator[tuple[int, str]]:
    """Yield each candidate @ offset and its opening Markdown markers."""
    cursor = 0
    while (at := text.find("@", cursor)) != -1:
        cursor = at + 1
        # Each marker run can precede only one @, so these walks never overlap.
        start = at
        while start and text[start - 1] in "*_~`":
            start -= 1
        # Match the composer's picker boundaries (mentions/query.ts).
        if start == 0 or text[start - 1].isspace() or text[start - 1] in "（(，,。:：":
            yield at, text[start:at]


def _continues_label(char: str) -> bool:
    # The composer's right boundary: a letter, mark, number, "_" or "-".
    return char in "_-" or unicodedata.category(char)[0] in "LMN"


def ends_mention_label(text: str, end: int, opening: str) -> bool:
    """Whether a label that stops at end is the whole mention.

    The markers that close an opening run, as in "_@name_", also end it, but
    "_@name_extra" is still a longer name.
    """
    if end == len(text) or not _continues_label(text[end]):
        return True
    closing = opening[::-1]
    after = end + len(closing)
    return bool(closing) and text.startswith(closing, end) and (after == len(text) or not _continues_label(text[after]))
