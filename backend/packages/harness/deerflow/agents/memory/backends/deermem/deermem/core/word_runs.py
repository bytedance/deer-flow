"""Script-aware word splitting for DeerMem's dependency-free tokenizers.

``re``'s ``\\w`` is the wrong tool for this on its own: it drops combining
marks (Devanagari vowel signs, Arabic diacritics, decomposed accents), which
shreds words into fragments, and it glues every script together, so a Latin
identifier next to kana or Hangul (``Pythonを``) stops being searchable.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterator

_MARK_CATEGORIES = frozenset({"Mn", "Mc", "Me"})
# Zero-width (non-)joiners sit inside words in Indic and Persian text.
_JOINERS = frozenset({"\u200c", "\u200d"})

_LATIN = 0
_OTHER = 1
_CJK = 2


def is_cjk_char(char: str) -> bool:
    """Han ideographs (BMP and supplementary planes), tokenized as bigrams."""
    return "\u3400" <= char <= "\u4dbf" or "\u4e00" <= char <= "\u9fff" or "\U00020000" <= char <= "\U0002fa1f"


def _is_word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _is_word_continuation(char: str) -> bool:
    """Combining marks and joiners stay attached to the word before them."""
    return char in _JOINERS or unicodedata.category(char) in _MARK_CATEGORIES


def _script_class(char: str) -> int:
    if char.isascii():
        return _LATIN
    return _LATIN if unicodedata.name(char, "").startswith("LATIN") else _OTHER


def iter_word_runs(text: str, *, join_spaced_cjk: bool = False) -> Iterator[tuple[bool, str]]:
    """Yield ``(is_cjk, run)`` for each word in ``text``.

    A run is a maximal sequence of one script class: CJK ideographs
    (``is_cjk_char``), Latin letters and digits (accented ones included),
    or any other script (Cyrillic, Hangul, kana, Arabic, Devanagari, ...).
    A change of class ends a run, so ``Pythonを`` yields ``Python`` and ``を``,
    while ``café`` and ``मुझे`` stay whole. Everything that is neither a word
    character nor a mark attached to one (spaces, punctuation) separates runs.

    With ``join_spaced_cjk`` a CJK run continues across whitespace into the
    next CJK character; the whitespace stays in the run for the caller to drop.
    """
    run: list[str] = []
    kind = _OTHER
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if is_cjk_char(char):
            char_kind = _CJK
        elif _is_word_char(char):
            char_kind = _script_class(char)
        elif run and _is_word_continuation(char):
            run.append(char)
            index += 1
            continue
        else:
            if join_spaced_cjk and run and kind == _CJK and char.isspace():
                end = index
                while end < length and text[end].isspace():
                    end += 1
                if end < length and is_cjk_char(text[end]):
                    run.append(text[index:end])
                    index = end
                    continue
            if run:
                yield kind == _CJK, "".join(run)
                run = []
            index += 1
            continue
        if run and char_kind != kind:
            yield kind == _CJK, "".join(run)
            run = []
        kind = char_kind
        run.append(char)
        index += 1
    if run:
        yield kind == _CJK, "".join(run)
