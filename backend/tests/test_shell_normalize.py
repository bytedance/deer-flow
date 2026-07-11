"""Tests for deerflow.agents.middlewares._shell_normalize.

The de-obfuscator collapses encoding evasions (zero-width chars, fullwidth ASCII,
bidi controls, control chars, null bytes) so an obfuscated dangerous command folds
to the same plain form its audit patterns expect. Adapted from OpenHands SDK (MIT).

Every obfuscated input is built from ``chr(0x...)`` codepoint constants so the
source stays pure-ASCII and each hidden character is explicit and reviewable.
"""

from __future__ import annotations

import time

from deerflow.agents.middlewares._shell_normalize import normalize_for_audit

# Invisible / evasion codepoints, named explicitly.
ZWSP = chr(0x200B)  # zero-width space
ZWNJ = chr(0x200C)  # zero-width non-joiner
ZWJ = chr(0x200D)  # zero-width joiner
WORD_JOINER = chr(0x2060)
BOM = chr(0xFEFF)  # zero-width no-break space
RLO = chr(0x202E)  # right-to-left override
PDF = chr(0x202C)  # pop directional formatting
VS16 = chr(0xFE0F)  # variation selector-16
LINE_SEP = chr(0x2028)
PARA_SEP = chr(0x2029)


def _fullwidth(ascii_text: str) -> str:
    """Map ASCII (0x21-0x7E) to the fullwidth block (offset 0xFEE0)."""
    return "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in ascii_text)


FW_SEMICOLON = chr(0xFF1B)  # fullwidth semicolon


def test_strips_zero_width_inside_token():
    assert normalize_for_audit(f"r{ZWSP}m -rf /") == "rm -rf /"


def test_strips_various_zero_width_and_joiners():
    obf = f"r{ZWNJ}m{ZWJ} -{WORD_JOINER}rf{BOM} /"
    assert normalize_for_audit(obf) == "rm -rf /"


def test_nfkc_folds_fullwidth_to_ascii():
    assert normalize_for_audit(f"{_fullwidth('rm')} -rf /") == "rm -rf /"


def test_nfkc_folds_fullwidth_separator():
    assert normalize_for_audit(f"echo x{FW_SEMICOLON}rm -rf /") == "echo x;rm -rf /"


def test_strips_null_byte():
    assert normalize_for_audit("r\x00m x") == "rm x"


def test_strips_bidi_override():
    assert normalize_for_audit(f"{RLO}rm{PDF} x") == "rm x"


def test_strips_variation_selector():
    assert normalize_for_audit(f"rm{VS16} -rf /") == "rm -rf /"


def test_strips_del_and_c0_controls():
    assert normalize_for_audit("r\x7fm\x01 x") == "rm x"


def test_collapses_whitespace():
    assert normalize_for_audit("echo    a\t\tb") == "echo a b"


def test_line_separators_collapse_not_delete():
    # U+2028 / U+2029 are whitespace-like: collapsed to a single space, NOT deleted
    # (deleting would merge tokens and bypass word-boundary detectors).
    assert normalize_for_audit(f"echo a{LINE_SEP}b{PARA_SEP}c") == "echo a b c"


def test_benign_ascii_passthrough_idempotent():
    cmd = "cat report.txt"
    assert normalize_for_audit(cmd) == cmd
    assert normalize_for_audit(normalize_for_audit(cmd)) == cmd


def test_preserves_legitimate_unicode_filename_content():
    # A real (visible) fullwidth filename folds under NFKC but stays a coherent
    # non-dangerous token — the point is it is not corrupted into control chars.
    out = normalize_for_audit(f"cat {_fullwidth('report')}.txt")
    assert out == "cat report.txt"


def test_linear_time_on_adversarial_invisible_dense_input():
    # Adversarial: a large blob DENSE in invisible chars actually exercises the
    # invisible-strip alternation regex + NFKC (the expensive paths), unlike an
    # all-ASCII blob. Guards against an O(n^2) regex regression in _INVISIBLE_RE.
    blob = (ZWSP + "a" + BOM + _fullwidth("b") + RLO + "c" + PDF) * 5_000  # ~35K chars
    start = time.perf_counter()
    out = normalize_for_audit(blob)
    elapsed_ms = (time.perf_counter() - start) * 1000
    assert elapsed_ms < 300, f"normalize too slow ({elapsed_ms:.1f}ms) — possible quadratic regression"
    # sanity: invisibles gone, only the visible letters remain
    assert set(out) <= {"a", "b", "c"}
