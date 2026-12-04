"""Tests for tidyfold.names (D4-D7).

Special characters are built from code points (``cp``), never written as raw characters,
so formatters and editors cannot turn them into invisible literals.
"""

import os
import random
import re
import unicodedata

import pytest

from tidyfold.names import key, labels, safe_dir, safe_text


def cp(*points: int | str) -> str:
    """Build a string from code points; str items pass through."""
    return "".join(p if isinstance(p, str) else chr(p) for p in points)


# u+XXXX names used below
RLO, ZWSP, NBSP, LRM, RLI = 0x202E, 0x200B, 0x00A0, 0x200E, 0x2067
EM_SPACE, LSEP, PSEP, PUA, TAG_A, LONE_SURR = 0x2003, 0x2028, 0x2029, 0xE000, 0xE0041, 0xDC80
A_UML, O_UML, U_UML, SZ, EURO, A_UML_UP = 0xE4, 0xF6, 0xFC, 0xDF, 0x20AC, 0xC4
EMOJI = 0x1F600

FUZZ_POOL = (
    "".join(chr(c) for c in range(0x20, 0x7F))
    + "/\\:.-"
    + cp(0, "\n", RLO, ZWSP, NBSP, LONE_SURR)
    + cp(A_UML, O_UML, U_UML, SZ, EURO)
)
ASTRAL = cp(EMOJI, TAG_A)


def fuzz_strings(n: int, pool: str, seed: int = 0, maxlen: int = 12) -> list[str]:
    rng = random.Random(seed)
    return ["".join(rng.choice(pool) for _ in range(rng.randint(0, maxlen))) for _ in range(n)]


def test_key_safe_text_total_and_idempotent():
    for s in fuzz_strings(2000, FUZZ_POOL + ASTRAL):
        k = key(s)
        assert key(k) == k
        assert isinstance(safe_text(s), bool)


def test_key_case():
    assert key("Rechnung.PDF") == key("rechnung.pdf")


def test_key_nfd_nfc():
    nfd = unicodedata.normalize("NFD", cp(A_UML_UP, "rger"))
    assert nfd != cp(A_UML_UP, "rger")
    assert key(nfd) == key(cp(A_UML, "rger"))


def test_key_sharp_s_overmatch_documented():
    assert key(cp("Stra", SZ, "e")) == key("STRASSE")


def test_key_idempotent_mixed():
    samples = [
        cp("A"), cp("a", 0x308), cp(0xC4), cp(0x1E9E), cp(0x130), cp("i", 0x307), cp(0xFB01),
        cp(0x3A3, 0x3C3, 0x3C2), cp(0x1C5), cp("e", 0x301), cp(0xE9), "ss", "SS", cp(SZ),
        "", " ", cp(0x212B), cp(0xC5), cp("A", 0x30A), cp(0x1E9B, 0x323),
    ]  # fmt: skip
    assert len(samples) == 20
    for s in samples:
        assert key(key(s)) == key(s)


@pytest.mark.parametrize("s", ["Rechnung 2024.pdf", cp("M", U_UML, "ller_", A_UML_UP, "rger")])
def test_safe_text_ok(s):
    assert safe_text(s) is True


@pytest.mark.parametrize(
    "s",
    [
        "a\nb",
        cp("a", 0, "b"),
        cp("a", RLO, "b"),
        cp("a", ZWSP, "b"),
        cp("a", TAG_A, "b"),
        cp("a", NBSP, "b"),
        cp("a", EM_SPACE, "b"),
        cp("a", LSEP, "b"),
        cp("a", PSEP, "b"),
        cp("a", PUA, "b"),
        cp("a", LRM, "b"),
        cp("a", RLI, "b"),
        cp("a", LONE_SURR, "b"),
        cp("a", 0x3164, "b"),
        cp("a", 0x2800, "b"),
        cp("a", 0x034F, "b"),
        cp("a", 0xFE0F, "b"),
        cp("a", 0xFFA0, "b"),
        cp("a", 0x115F, "b"),
        cp("a", 0x1160, "b"),
        cp("a", 0x17B4, "b"),
        cp("a", 0x17B5, "b"),
        cp("a", 0x180B, "b"),
        cp("a", 0x180F, "b"),
        cp("a", 0xFE00, "b"),
        cp("a", 0xE0100, "b"),
        cp("a", 0xE01EF, "b"),
        os.fsdecode(b"\xff"),
        b"a\xffb".decode("utf-8", "surrogateescape"),
    ],
)
def test_safe_text_rejects(s):
    assert safe_text(s) is False


# ---- Task 2: safe_dir ----


@pytest.mark.parametrize(
    "name",
    [
        "Finanzen",
        cp("Finanzen & Vertr", A_UML, "ge"),
        "Cyber Security",
        cp(A_UML) * 127,
        cp(A_UML) * 127 + "a",
        "a b",
    ],
)
def test_safe_dir_accepts(name):
    assert safe_dir(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "a/b",
        "a\\b",
        "a:b",
        ".",
        "..",
        "",
        "-x",
        ".hidden",
        cp(A_UML) * 128,
        "a" * 256,
        cp("x", RLO),
        cp("x", LONE_SURR),
        " ",
        "  x",
        " x",
        "x ",
        "a  b",
        "x.",
        "x..",
    ],
)
def test_safe_dir_rejects(name):
    assert safe_dir(name) is False


_INVISIBLE_LS = {
    0x115F,
    0x1160,
    0x1361,
    0x2422,
    0x2800,
    0x303F,
    0x3164,
    0xA8F9,
    0xFFA0,
    0x10AF6,
    0x1144E,
    0x11945,
    0x11C44,
    0x11C45,
    0x11F48,
    0x13441,
    0x13442,
    0x1D159,
}


def _char_ok(c: str) -> bool:
    if c == " ":
        return True
    return unicodedata.category(c)[0] in "LNPS" and ord(c) not in _INVISIBLE_LS


def test_safe_text_exhaustive_matches_allow_list():
    for c in range(0x110000):
        if 0xD800 <= c <= 0xDFFF:
            continue
        assert safe_text(chr(c)) == _char_ok(chr(c)), hex(c)


@pytest.mark.parametrize(
    "s",
    [
        cp(0x16FE4),
        cp(0x0378),
        cp(0x0301),
        cp("e", 0x301),
        cp(0xE0001),
        cp(0xFE0F),
        cp(0x3164),
        cp(0x2800),
    ],
)
def test_safe_text_allow_list_rejects(s):
    assert safe_text(s) is False


@pytest.mark.parametrize(
    "s",
    [
        cp("Caf", 0xE9),
        cp("M", 0xFC, "ller"),
        cp("Finanzen & Vertr", 0xE4, "ge"),
        "2024 Steuer",
        "C++ / Notizen",
    ],
)
def test_safe_text_allow_list_accepts(s):
    assert safe_text(s) is True


def test_safe_dir_rejects_slash_text():
    assert safe_text("C++ / Notizen") is True
    assert safe_dir("C++ / Notizen") is False


_DIR_PUNCT = "-_&+.,()'"


def _dir_char_ok(c: str) -> bool:
    if c == " " or c in "0123456789" or c in _DIR_PUNCT:
        return True
    return unicodedata.category(c).startswith("L") and unicodedata.name(c, "").startswith("LATIN ")


@pytest.mark.parametrize(
    "name",
    [
        cp(0x2422),
        cp(0xFFFC),
        cp("a", 0xFF0F),
        cp("a", 0xFF1A),
        cp("a", 0x2024),
        cp(0x424),
        cp(0x4E2D),
        cp("e", 0x301),
        "a/b",
    ],
)
def test_safe_dir_strict_latin_rejects(name):
    assert safe_dir(name) is False


@pytest.mark.parametrize(
    "name",
    [
        cp("Caf", 0xE9),
        cp("M", 0xFC, "ller"),
        cp("Stra", 0xDF, "e"),
        cp("Finanzen & Vertr", 0xE4, "ge"),
        "C++ (Notizen)",
        "2024 Steuer",
        "Bob's Docs",
    ],
)
def test_safe_dir_strict_latin_accepts(name):
    assert safe_dir(name) is True


def test_safe_dir_exhaustive_allow_list():
    for c in range(0x110000):
        ch = chr(c)
        got = safe_dir("x" + ch)
        if not _dir_char_ok(ch):
            assert got is False, hex(c)
        elif ch not in ". ":
            assert got is True, hex(c)


def _oracle(name: str) -> bool:
    if not name:
        return False
    if unicodedata.normalize("NFC", name) != name:
        return False
    if not all(_dir_char_ok(c) for c in name):
        return False
    if re.search(r"[/\\:]", name):
        return False
    if name in (".", ".."):
        return False
    if name[0] in "-." or name[-1] in ". " or name[0] == " " or "  " in name:
        return False
    return len(name.encode("utf-8", "surrogatepass")) <= 255


def test_safe_dir_matches_oracle_fuzz():
    pool = FUZZ_POOL + ASTRAL
    cases = fuzz_strings(2000, pool, maxlen=300)
    cases += fuzz_strings(500, pool, seed=1, maxlen=8)
    for s in cases:
        assert safe_dir(s) == _oracle(s), repr(s)


# ---- Task 3: labels ----

LABEL_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")


def test_labels_slugs():
    names = [cp("Finanzen & Vertr", A_UML, "ge"), "Medien"]
    assert labels(names) == {names[0]: "finanzen_vertrage", "Medien": "medien"}
    assert labels([cp("Stra", SZ, "e")]) == {cp("Stra", SZ, "e"): "strasse"}
    assert labels(["2024 Steuer"]) == {"2024 Steuer": "c_2024_steuer"}
    assert labels([cp(EURO) * 3]) == {cp(EURO) * 3: "c"}


def test_labels_istanbul_no_underscore():
    n = cp(0x130, "stanbul")
    assert labels([n]) == {n: "istanbul"}


def test_labels_collisions():
    assert labels(["Foto-Archiv", "Foto Archiv!"]) == {
        "Foto-Archiv": "foto_archiv",
        "Foto Archiv!": "foto_archiv_2",
    }
    for names in (["a", "a!", "a_2"], ["a_2", "a", "a!"]):
        out = labels(names)
        assert len(set(out.values())) == 3
    e3 = cp(EURO) * 3
    assert labels([e3, "$$$"]) == {e3: "c", "$$$": "c_2"}


def test_labels_length_and_many_collisions():
    out = labels(["x" * 60])
    assert len(out["x" * 60]) <= 24
    names = ["y" * 30 + "!" * i for i in range(15)]
    out = labels(names)
    vals = list(out.values())
    assert len(set(vals)) == 15
    assert all(len(v) <= 24 and LABEL_RE.fullmatch(v) for v in vals)


def test_labels_fuzz_valid_and_distinct():
    raw = fuzz_strings(1500, FUZZ_POOL + cp(EMOJI), seed=0, maxlen=15)
    seen: dict[str, str] = {}
    for s in raw:
        seen.setdefault(key(s), s)
    names = list(seen.values())[:500]
    assert len(names) == 500
    out = labels(names)
    assert list(out) == names
    vals = list(out.values())
    assert len(set(vals)) == len(vals)
    for v in vals:
        assert LABEL_RE.fullmatch(v), v


def test_labels_errors():
    with pytest.raises(ValueError):
        labels([])
    with pytest.raises(ValueError) as ei:
        labels(["Medien", "medien"])
    assert "Medien" in str(ei.value) and "medien" in str(ei.value)


def test_labels_many_same_base_linear():
    import time

    names = ["a" + chr(0x4E00 + i) for i in range(5000)]
    t = time.process_time()
    out = labels(names)
    assert time.process_time() - t < 1.0
    assert len(set(out.values())) == 5000


def test_labels_truncation_trailing_underscore_stripped():
    name = "a" * 23 + "_b"
    out = labels([name, name + "!"])
    for v in out.values():
        assert not v.endswith("_")
        assert "__" not in v
    assert out[name] == "a" * 23
    assert out[name + "!"] == "a" * 22 + "_2"


_BLANK_NAME = re.compile(r"FILLER|BLANK|FILL SPACE|WORDSPACE|NULL NOTEHEAD")

_VISIBLE_BLANK = (
    0x115F,
    0x1160,
    0x1361,
    0x2422,
    0x2800,
    0x303F,
    0x3164,
    0xA8F9,
    0xFFA0,
    0x10AF6,
    0x1144E,
    0x11945,
    0x11C44,
    0x11C45,
    0x11F48,
    0x13441,
    0x13442,
    0x1D159,
)


def test_blank_set_is_the_name_derivation():
    derived = {
        c
        for c in range(0x110000)
        if not 0xD800 <= c <= 0xDFFF
        and unicodedata.category(chr(c))[0] in "LNPS"
        and _BLANK_NAME.search(unicodedata.name(chr(c), ""))
    }
    from tidyfold import names

    assert derived == names._INVISIBLE


@pytest.mark.parametrize("point", _VISIBLE_BLANK)
def test_safe_text_refuses_visible_blank(point):
    assert safe_text(chr(point)) is False
    assert safe_text("a" + chr(point) + "b") is False


def test_safe_text_still_allows_plain_names():
    assert safe_text("Steuern 2024") is True
    assert safe_text(cp("", A_UML, "-", SZ, "_", U_UML)) is True
