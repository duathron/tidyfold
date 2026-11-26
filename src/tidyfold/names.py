"""Pure name decisions (D4-D7): equality key, safe chars, safe dir, model labels.

Known open (accepted): Windows-reserved names (CON, a*b, ...) are allowed; targets are
macOS/Linux only. Reserved decision-model words as labels are checked in A8.
"""

import re
import unicodedata
from collections.abc import Sequence

_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Zl", "Zp"})

# Unicode Default_Ignorable_Code_Point / invisible fillers outside the categories above
# (source: Unicode DerivedCoreProperties.txt, Default_Ignorable_Code_Point), plus U+2800.
_INVISIBLE_RANGES = (
    (0x034F, 0x034F),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x2800, 0x2800),  # braille blank, not Default_Ignorable but renders empty
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFFA0, 0xFFA0),
    (0xE0100, 0xE01EF),
)


def _invisible(c: str) -> bool:
    return any(lo <= ord(c) <= hi for lo, hi in _INVISIBLE_RANGES)


def key(name: str) -> str:
    """Name equality key: NFC + casefold + NFC. Over-matches on purpose ("ß" == "ss")."""
    folded = unicodedata.normalize("NFC", name).casefold()
    return unicodedata.normalize("NFC", folded)


def safe_text(s: str) -> bool:
    """True iff no control/format/private/surrogate/line-sep char and no space but U+0020."""
    for c in s:
        cat = unicodedata.category(c)
        if cat in _BAD_CATEGORIES or (cat == "Zs" and c != " ") or _invisible(c):
            return False
    return True


def safe_dir(name: str) -> bool:
    """True iff `name` is exactly one safe path component (<= 255 UTF-8 bytes)."""
    return (
        bool(name)
        and safe_text(name)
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
