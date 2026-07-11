"""Shell command de-obfuscation for security classification (defense-in-depth).

Collapses encoding evasions so an obfuscated dangerous command matches the same
audit patterns as its plain form: zero-width characters, fullwidth ASCII, bidi
controls, variation selectors, and control characters all let an attacker make
``rm`` not look like ``rm`` to a regex while it still executes as ``rm`` in a
shell.

Adapted from OpenHands SDK (MIT):
  openhands/sdk/security/defense_in_depth/utils.py  (``_normalize`` + invisible sets)
Pure standard library (``re`` + ``unicodedata``) — no SDK/type coupling. Used for
CLASSIFICATION ONLY by :mod:`deerflow.agents.middlewares.sandbox_audit_middleware`;
the executed command bytes are never changed.

Codepoints are declared as integers and materialised via ``chr()`` so the source
stays pure-ASCII and reviewable — no literal invisible glyphs live in this file.
Informed by navi-sanitize (MIT, Project-Navi/navi-sanitize); logic inlined, no
dependency.
"""

from __future__ import annotations

import re
import unicodedata

# ---------------------------------------------------------------------------
# Invisible character codepoints (~200+ across 9 categories).
# ---------------------------------------------------------------------------

# Zero-width characters.
_ZERO_WIDTH_CPS = (
    0x200B,  # zero-width space
    0x200C,  # zero-width non-joiner
    0x200D,  # zero-width joiner
    0x200E,  # left-to-right mark
    0x200F,  # right-to-left mark
    0x2060,  # word joiner
    0xFEFF,  # BOM / zero-width no-break space
    0x180E,  # Mongolian vowel separator
)

# Format and control characters (invisible or near-invisible).
# NOTE: U+2028 (line separator) and U+2029 (paragraph separator) are deliberately
# excluded — they are whitespace-like and collapsed by the ``\s+`` stage, not
# deleted. Deleting them would merge tokens and bypass word-boundary regexes.
_FORMAT_CPS = (
    0x00AD,  # soft hyphen
    0x034F,  # combining grapheme joiner
    0x2009,  # thin space
    0x200A,  # hair space
    0xFFF9,  # interlinear annotation anchor
    0xFFFA,  # interlinear annotation separator
    0xFFFB,  # interlinear annotation terminator
    0xFFFC,  # object replacement character
    0x2061,  # function application (invisible)
    0x2062,  # invisible times
    0x2063,  # invisible separator
    0x2064,  # invisible plus
    0x206A,  # inhibit symmetric swapping (deprecated)
    0x206B,  # activate symmetric swapping (deprecated)
    0x206C,  # inhibit Arabic form shaping (deprecated)
    0x206D,  # activate Arabic form shaping (deprecated)
    0x206E,  # national digit shapes (deprecated)
    0x206F,  # nominal digit shapes (deprecated)
    0x2800,  # braille pattern blank
    0x1680,  # Ogham space mark
    0x115F,  # Hangul Choseong filler
    0x1160,  # Hangul Jungseong filler
    0x3164,  # Hangul filler
    0xFFA0,  # Halfwidth Hangul filler
    0x061C,  # Arabic letter mark
)

# Bidirectional override/isolate characters.
_BIDI_CPS = (
    0x202A,  # LRE
    0x202B,  # RLE
    0x202C,  # PDF
    0x202D,  # LRO
    0x202E,  # RLO
    0x2066,  # LRI
    0x2067,  # RLI
    0x2068,  # FSI
    0x2069,  # PDI
)

# Mongolian Free Variation Selectors.
_MONGOLIAN_FVS_CPS = (0x180B, 0x180C, 0x180D, 0x180F)

_ZERO_WIDTH: set[str] = {chr(c) for c in _ZERO_WIDTH_CPS}
_FORMAT_CHARS: set[str] = {chr(c) for c in _FORMAT_CPS}
_BIDI_CHARS: set[str] = {chr(c) for c in _BIDI_CPS}
_MONGOLIAN_FVS: set[str] = {chr(c) for c in _MONGOLIAN_FVS_CPS}

# Ranges compiled into regex character classes.
_VARIATION_SELECTOR_RANGE = (0xFE00, 0xFE0F)  # VS1-VS16
_VARIATION_SELECTOR_SUPP_RANGE = (0xE0100, 0xE01EF)  # VS17-VS256
_TAG_BLOCK_RANGE = (0xE0000, 0xE007F)  # Unicode Tag block
_C0_RANGES = [(0x0001, 0x0008), (0x000B, 0x000C), (0x000E, 0x001F)]
_DEL = "\x7f"  # DEL — not in C0 or C1 but equally invisible
_C1_RANGE = (0x0080, 0x009F)


def _char_class(chars: set[str]) -> str:
    return "[" + "".join(sorted(chars)) + "]"


def _range_class(lo: int, hi: int) -> str:
    return "[" + chr(lo) + "-" + chr(hi) + "]"


# Build a single compiled regex for all invisible characters.
_INVISIBLE_PATTERN = "|".join(
    [
        _char_class(_ZERO_WIDTH),
        _char_class(_FORMAT_CHARS),
        _char_class(_BIDI_CHARS),
        _char_class(_MONGOLIAN_FVS),
        _range_class(*_VARIATION_SELECTOR_RANGE),
        _range_class(*_TAG_BLOCK_RANGE),
        _range_class(*_VARIATION_SELECTOR_SUPP_RANGE),
        _range_class(*_C0_RANGES[0]),
        _range_class(*_C0_RANGES[1]),
        _range_class(*_C0_RANGES[2]),
        _range_class(*_C1_RANGE),
        re.escape(_DEL),
    ]
)

_INVISIBLE_RE: re.Pattern[str] = re.compile(_INVISIBLE_PATTERN)


def normalize_for_audit(command: str) -> str:
    """Collapse encoding evasions so dangerous commands match their patterns.

    Four stages:

    1. **Null bytes** — prevent C-level string truncation.
    2. **Invisible characters** — strip ~200+ chars across zero-width,
       format/control, bidi, variation selectors, tag block, C0, C1, DEL.
    3. **NFKC** — fullwidth ``\\uff52\\uff4d`` becomes ASCII ``rm``.
    4. **Whitespace collapse** — NFKC may introduce new whitespace.

    Does NOT cover Cyrillic homoglyphs or combining-mark evasion (out of scope;
    a follow-up concern). This is a classification helper only — it must never be
    used to rewrite a command that is actually executed.
    """
    # Stage 1: Null bytes
    command = command.replace("\x00", "")
    # Stage 2: Invisible characters (compiled regex)
    command = _INVISIBLE_RE.sub("", command)
    # Stage 3: NFKC normalization
    command = unicodedata.normalize("NFKC", command)
    # Stage 4: Collapse whitespace
    return re.sub(r"\s+", " ", command).strip()
