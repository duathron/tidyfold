"""Extension rules (A4a): files only, last extension, case-insensitive."""

import pytest

from tidyfold import rules
from tidyfold.taxonomy import Category

PHOTO = Category("Photo", "d", (".jpg", ".gz"))
SOUND = Category("Sound", "d", (".mp3", ".straße"))
CATS = (PHOTO, SOUND)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a.jpg", PHOTO),
        ("a.JPG", PHOTO),
        ("a.b.mp3", SOUND),
        ("a.mp3.jpg", PHOTO),
        ("a.tar.gz", PHOTO),
        ("a.STRASSE", SOUND),
        ("a.jpg.txt", None),
        ("a.jpeg", None),
        ("ajpg", None),
        ("jpg", None),
        (".jpg", None),
        ("a.jpg.", None),
        ("a.", None),
        ("", None),
    ],
)
def test_match(name, expected):
    assert rules.match(name, False, CATS) is expected


def test_folders_never_match():
    assert rules.match("a.jpg", True, CATS) is None


def test_no_categories():
    assert rules.match("a.jpg", False, ()) is None
