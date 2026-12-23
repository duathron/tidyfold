"""Tests for the collision decision (A13)."""

import unicodedata

import pytest

from tidyfold.collision import resolve
from tidyfold.plan import Row


def row(src="a.txt", dst="Papiere", kind="file"):
    return Row(1, 1, "", src, kind, 1, 2, 3, 4, dst, "model", 90, True, kind == "dir", "")


@pytest.mark.parametrize(
    ("got", "want"),
    [
        (resolve(row(), [], set()), "ok"),
        (resolve(row(), ["b.txt"], {"b.txt"}), "ok"),
        (resolve(row(), ["a.txt"], set()), "exists"),
        (resolve(row(), ["A.TXT"], set()), "exists"),
        (resolve(row(), [], {"a.txt"}), "same_target"),
        (resolve(row(src="x/A.txt"), [], {"a.txt"}), "same_target"),
        (resolve(row(src="Papiere/a.txt"), ["a.txt"], set()), "already_there"),
        (resolve(row(src="papiere/a.txt"), [], set()), "already_there"),
        (resolve(row(src="Papiere", kind="dir"), [], set()), "into_itself"),
        (resolve(row(src="PAPIERE", dst="Papiere/Alt", kind="dir"), [], set()), "into_itself"),
        (resolve(row(src="Pap", kind="dir"), [], set()), "ok"),
        (resolve(row(src="Papiere/Alt", dst="Papiere", kind="dir"), [], set()), "already_there"),
        (resolve(row(src="Papiere/Alt/x", dst="Papiere"), [], set()), "ok"),
    ],
)
def test_resolve(got, want):
    assert got == want


def test_unicode_form_alone_is_the_same_name():
    composed = unicodedata.normalize("NFC", "Bücher.txt")
    decomposed = unicodedata.normalize("NFD", composed)
    assert composed != decomposed
    assert resolve(row(src=composed), [decomposed], set()) == "exists"
    assert resolve(row(src=decomposed), [], {"bücher.txt"}) == "same_target"


def test_a_row_without_destination_is_refused():
    with pytest.raises(ValueError, match="without destination"):
        resolve(row(dst=None), [], set())
