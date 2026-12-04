"""Pure name decisions (D4-D7): equality key, safe chars, safe dir, model labels.

Known open (accepted): Windows-reserved names (CON, a*b, ...) are allowed; targets are
macOS/Linux only. Reserved decision-model words as labels are checked in A8.
"""

import re
import unicodedata
from collections.abc import Sequence

# Visible-blank code points the L/N/P/S allow-list would otherwise admit (letters, punctuation
# and symbols that render as nothing). Each entry is named in `unicodedata.name`:
_INVISIBLE = frozenset(
    {
        0x115F,  # HANGUL CHOSEONG FILLER
        0x1160,  # HANGUL JUNGSEONG FILLER
        0x1361,  # ETHIOPIC WORDSPACE
        0x2422,  # BLANK SYMBOL
        0x2800,  # BRAILLE PATTERN BLANK
        0x303F,  # IDEOGRAPHIC HALF FILL SPACE
        0x3164,  # HANGUL FILLER
        0xA8F9,  # DEVANAGARI GAP FILLER
        0xFFA0,  # HALFWIDTH HANGUL FILLER
        0x10AF6,  # MANICHAEAN PUNCTUATION LINE FILLER
        0x1144E,  # NEWA GAP FILLER
        0x11945,  # DIVES AKURU GAP FILLER
        0x11C44,  # BHAIKSUKI GAP FILLER-1
        0x11C45,  # BHAIKSUKI GAP FILLER-2
        0x11F48,  # KAWI PUNCTUATION SPACE FILLER
        0x13441,  # EGYPTIAN HIEROGLYPH FULL BLANK
        0x13442,  # EGYPTIAN HIEROGLYPH HALF BLANK
        0x1D159,  # MUSICAL SYMBOL NULL NOTEHEAD
    }
)


def key(name: str) -> str:
    """Name equality key: NFC + casefold + NFC. Over-matches on purpose ("ß" == "ss")."""
    folded = unicodedata.normalize("NFC", name).casefold()
    return unicodedata.normalize("NFC", folded)


def safe_text(s: str) -> bool:
    """True iff every char is U+0020 or a visible letter, number, punctuation or symbol.

    Allow-list on `unicodedata.category`: L*, N*, P*, S* plus U+0020, minus the visible-blank
    code points in `_INVISIBLE`. Everything else (M*, C*, Z* but U+0020, unassigned Cn) is refused.
    Conservative by design: names that need combining marks (Devanagari, Thai, decomposed
    accents) are refused as tidyfold-created category folder names; NFC-composed Latin
    accents (a-umlaut, e-acute) are single L* chars and stay allowed. `safe_dir` only
    governs folders tidyfold creates.
    """
    return all(
        c == " " or (unicodedata.category(c)[0] in "LNPS" and ord(c) not in _INVISIBLE) for c in s
    )


_DIR_PUNCT = frozenset("-_&+.,()'")


def _dir_char_ok(c: str) -> bool:
    if c == " " or c in "0123456789" or c in _DIR_PUNCT:
        return True
    return unicodedata.category(c).startswith("L") and unicodedata.name(c, "").startswith("LATIN ")


def safe_dir(name: str) -> bool:
    """True iff `name` is exactly one safe path component (<= 255 UTF-8 bytes).

    Owner decision 2026-11-26: folder names tidyfold creates use a strict Latin allow-list.
    Every char must be a Latin letter (category L*, Unicode name starts with "LATIN "),
    an ASCII digit, U+0020 or one of `- _ & + . , ( ) '`; the name must already be NFC.
    Non-Latin category names (Cyrillic, CJK, ...) are refused by design. `safe_text` stays
    the looser display check and is still applied first.
    """
    return (
        bool(name)
        and unicodedata.normalize("NFC", name) == name
        and safe_text(name)
        and all(_dir_char_ok(c) for c in name)
        and not any(c in "/\\:" for c in name)
        and name not in (".", "..")
        and name[0] not in "-. "
        and name[-1] not in ". "
        and "  " not in name
        and len(name.encode("utf-8", "surrogatepass")) <= 255
    )


_MAX_LABEL = 24
_NON_SLUG = re.compile(r"[^a-z0-9]+")


def _slug(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name.casefold())
    stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    slug = _NON_SLUG.sub("_", stripped).strip("_")
    if not slug:
        return "c"
    if slug[0].isdigit():
        return "c_" + slug
    return slug


def labels(names: Sequence[str]) -> dict[str, str]:
    """Map each name to a unique model label matching [a-z][a-z0-9_]{0,23}.

    Raises ValueError for an empty set or for names with equal key().
    """
    if not names:
        raise ValueError("labels: empty option set")
    by_key: dict[str, str] = {}
    for name in names:
        k = key(name)
        if k in by_key:
            raise ValueError(f"labels: names with equal key: {by_key[k]!r} and {name!r}")
        by_key[k] = name
    used: set[str] = set()
    next_n: dict[str, int] = {}
    out: dict[str, str] = {}
    for name in names:
        base = _slug(name)[:_MAX_LABEL].rstrip("_")
        candidate = base
        n = next_n.get(base, 1)
        while candidate in used:
            n += 1
            suffix = f"_{n}"
            candidate = base[: _MAX_LABEL - len(suffix)].rstrip("_") + suffix
        next_n[base] = n
        used.add(candidate)
        out[name] = candidate
    return out
