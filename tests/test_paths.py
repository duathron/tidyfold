import os
from pathlib import Path

import pytest

from tidyfold.paths import existing_parent, is_within


def test_child_and_same(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    assert is_within(tmp_path / "a" / "b", tmp_path / "a")
    assert is_within(tmp_path / "a", tmp_path / "a")
    assert not is_within(tmp_path / "a", tmp_path / "a" / "b")


def test_string_prefix_sibling(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "bc").mkdir()
    assert not is_within(tmp_path / "a" / "bc", tmp_path / "a" / "b")


def test_symlink_inner(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / "a")
    assert is_within(tmp_path / "link" / "x", tmp_path / "a")


def test_missing_inner_raises(tmp_path):
    (tmp_path / "a").mkdir()
    with pytest.raises(OSError):
        is_within(tmp_path / "a" / "nope", tmp_path / "a")


def test_dangling_symlink_raises(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "d").symlink_to(tmp_path / "gone")
    with pytest.raises(OSError):
        is_within(tmp_path / "a" / "d", tmp_path / "a")


def test_missing_outer_raises(tmp_path):
    (tmp_path / "a").mkdir()
    with pytest.raises(OSError):
        is_within(tmp_path / "a", tmp_path / "nope")


def test_dotdot_inner_resolved(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert not is_within(tmp_path / "a" / ".." / "b", tmp_path / "a")


def test_case_variant(tmp_path):
    (tmp_path / "a" / "Child").mkdir(parents=True)
    upper = str(tmp_path / "a" / "CHILD")
    if not os.path.exists(upper):
        pytest.skip("case-sensitive volume")
    assert is_within(Path(upper), tmp_path / "a")


def test_existing_parent(tmp_path):
    (tmp_path / "a").mkdir()
    assert existing_parent(tmp_path / "a" / "new" / "deeper") == tmp_path / "a"
    assert existing_parent(tmp_path / "a") == tmp_path / "a"


def test_existing_parent_rejects(tmp_path):
    (tmp_path / "a").mkdir()
    with pytest.raises(ValueError):
        existing_parent(Path("rel"))
    with pytest.raises(ValueError):
        existing_parent(tmp_path / "a" / ".." / "b")
