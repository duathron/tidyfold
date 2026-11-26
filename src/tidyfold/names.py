"""Pure name decisions (D4-D7): equality key, safe chars, safe dir, model labels."""

import unicodedata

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
