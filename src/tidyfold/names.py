"""Pure name decisions (D4-D7): equality key, safe chars, safe dir, model labels."""

import re
import unicodedata
from collections.abc import Sequence

_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Zl", "Zp"})


def key(name: str) -> str:
    """Name equality key: NFC + casefold + NFC. Over-matches on purpose ("ß" == "ss")."""
    folded = unicodedata.normalize("NFC", name).casefold()
    return unicodedata.normalize("NFC", folded)


def safe_text(s: str) -> bool:
    """True iff no control/format/private/surrogate/line-sep char and no space but U+0020."""
    for c in s:
        cat = unicodedata.category(c)
        if cat in _BAD_CATEGORIES or (cat == "Zs" and c != " "):
            return False
    return True


def safe_dir(name: str) -> bool:
    """True iff `name` is exactly one safe path component (<= 255 UTF-8 bytes)."""
    return (
        bool(name)
        and safe_text(name)
        and not any(c in "/\\:" for c in name)
        and name not in (".", "..")
        and name[0] not in "-."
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
    out: dict[str, str] = {}
    for name in names:
        base = _slug(name)[:_MAX_LABEL].rstrip("_")
        candidate = base
        n = 1
        while candidate in used:
            n += 1
            suffix = f"_{n}"
            candidate = base[: _MAX_LABEL - len(suffix)].rstrip("_") + suffix
        used.add(candidate)
        out[name] = candidate
    return out
