"""Tests for tidyfold.names (D4-D7).

Special characters are built from code points (``cp``), never written as raw characters,
so formatters and editors cannot turn them into invisible literals.
"""

import os
import random
import unicodedata

import pytest

from tidyfold.names import key, safe_dir, safe_text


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
    ],
)
def test_safe_dir_rejects(name):
    assert safe_dir(name) is False


def _oracle(name: str) -> bool:
    import re

    if not name:
        return False
    if re.search(r"[\x00-\x1f\x7f-\x9f]", name):
        return False
    for c in name:
        cat = unicodedata.category(c)
        if cat[0] == "C" and cat != "Cn":
            return False
        if cat in ("Zl", "Zp") or (cat == "Zs" and c != " "):
            return False
    if re.search(r"[/\\:]", name):
        return False
    if name in (".", ".."):
        return False
    if name[0] in "-.":
        return False
    return len(name.encode("utf-8", "surrogatepass")) <= 255


def test_safe_dir_matches_oracle_fuzz():
    pool = FUZZ_POOL + ASTRAL
    cases = fuzz_strings(2000, pool, maxlen=300)
    cases += fuzz_strings(500, pool, seed=1, maxlen=8)
    for s in cases:
        assert safe_dir(s) == _oracle(s), repr(s)
