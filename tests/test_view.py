"""Tests for the view: what Claude sees of an entry name, and who gets the real name back."""

import copy
import hashlib
import hmac
import json
import os
import pickle
import stat
from pathlib import PurePosixPath

import pytest

from tidyfold import names, view
from tidyfold.paths import ensure_data_root
from tidyfold.view import PLACEHOLDER_RE, PlaceholderCollision, View

RUN = PurePosixPath("runs/r1")
NAME = "zq" + "kanarie" + "vogel.pdf"


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "root"
    ensure_data_root(root)
    os.makedirs(root / "runs" / "r1" / "private", mode=0o700)
    view.init_store(root, RUN)
    return root, RUN


def private_file(store, name):
    root, run = store
    return root / run / "private" / name


def mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


def test_safe_name_unchanged():
    v = View(private=False)
    assert v.for_claude("Rechnung 2024.pdf") == "Rechnung 2024.pdf"
    assert v.for_claude("Übersicht.txt") == "Übersicht.txt"


@pytest.mark.parametrize("c", [chr(10), chr(7), chr(0x202E), chr(0x200D), chr(0x3164)])
def test_hostile_escaped(c):
    out = View(private=False).for_claude("a" + c + "b")
    assert out == f"a\\u{{{ord(c):04x}}}b"
    assert names.safe_text(out)


def test_unambiguous():
    v = View(private=False)
    cases = ["a\\b", "a" + chr(7) + "b", "a\\u{0007}b", "a\\\\b", "ab"]
    out = [v.for_claude(c) for c in cases]
    assert len(set(out)) == len(cases)


def test_private_placeholder_shape_and_stability(store):
    n = "zq" + "kanarie" + "vogel.pdf"
    p = View(private=True, store=store).for_claude(n)
    assert PLACEHOLDER_RE.fullmatch(p)
    assert View(private=True, store=store).for_claude(n) == p
    assert View(private=True, store=store).for_claude("X.pdf") != View(
        private=True, store=store
    ).for_claude("x.pdf")
    assert "kanarie" not in p
    assert ".pdf" not in p


def test_reveal_round_trip_and_reload(store):
    v = View(private=True, store=store)
    p = v.for_claude(NAME)
    assert v.reveal(p) == NAME
    v.save()
    assert View(private=True, store=store).reveal(p) == NAME
    assert mode(private_file(store, "names.json")) == 0o600
    assert mode(private_file(store, "view-key")) == 0o600


def test_surrogate_name(store):
    n = "a" + chr(0xDCFF) + ".txt"
    v = View(private=True, store=store)
    p = v.for_claude(n)
    v.save()
    assert View(private=True, store=store).reveal(p) == n


def test_reveal_errors(store):
    v = View(private=True, store=store)
    with pytest.raises(LookupError):
        v.reveal("entry-" + "0" * 12)
    with pytest.raises(LookupError):
        v.reveal("not a placeholder")
    nostore = View(private=True)
    p = nostore.for_claude(NAME)
    with pytest.raises(LookupError):
        nostore.reveal(p)
    saver = View(private=True, store=store)
    p2 = saver.for_claude(NAME)
    saver.save()
    assert View(private=True, store=store).reveal(p2) == NAME
    plain = View(private=False, store=store)
    with pytest.raises(LookupError):
        plain.reveal(p2)


def test_store_validation(store):
    names_json = private_file(store, "names.json")
    bad = [
        "[1]",
        '{"x": "y"}',
        '{"entry-000000000000": 5}',
        "not json",
        '{"entry-000000000000": "x"}',
    ]
    for text in bad:
        names_json.write_text(text)
        with pytest.raises(ValueError):
            View(private=True, store=store)
    names_json.write_text("{}")
    View(private=True, store=store)
    key = private_file(store, "view-key")
    key.write_text("zz")
    with pytest.raises(ValueError):
        View(private=True, store=store)
    os.unlink(key)
    with pytest.raises(ValueError):
        View(private=True, store=store)


def test_init_store_missing_private_dir(tmp_path):
    root = tmp_path / "root"
    ensure_data_root(root)
    os.makedirs(root / "runs" / "r2")
    with pytest.raises(ValueError):
        view.init_store(root, PurePosixPath("runs/r2"))


def test_init_store_idempotent(store):
    before = private_file(store, "view-key").read_bytes()
    assert len(before) == 64
    view.init_store(*store)
    assert private_file(store, "view-key").read_bytes() == before


def test_single_write_per_save(store, monkeypatch):
    calls = []
    real = view.datafs.atomic_write

    def spy(*a, **k):
        calls.append(a)
        return real(*a, **k)

    monkeypatch.setattr(view.datafs, "atomic_write", spy)
    v = View(private=True, store=store)
    for i in range(100):
        v.for_claude(f"file{i}.txt")
    v.save()
    assert len(calls) == 1
    v.save()
    assert len(calls) == 1


def test_merge_on_save(store):
    a = View(private=True, store=store)
    b = View(private=True, store=store)
    pa = a.for_claude("x")
    pb = b.for_claude("y")
    b.save()
    a.save()
    fresh = View(private=True, store=store)
    assert fresh.reveal(pa) == "x"
    assert fresh.reveal(pb) == "y"


def test_collision_stops(store, monkeypatch):
    monkeypatch.setattr(view, "_digest", lambda key, name: "0" * 12)
    v = View(private=True, store=store)
    v.for_claude("one")
    with pytest.raises(PlaceholderCollision):
        v.for_claude("two")


def test_merge_conflict_stops(store, monkeypatch):
    monkeypatch.setattr(view, "_digest", lambda key, name: "0" * 12)
    a = View(private=True, store=store)
    b = View(private=True, store=store)
    a.for_claude("one")
    b.for_claude("two")
    a.save()
    with pytest.raises(PlaceholderCollision):
        b.save()


def test_entry_domain():
    for private in (False, True):
        v = View(private=private)
        assert v.for_claude("a/x.pdf") != v.for_claude("b/x.pdf")
    v = View(private=False)
    for bad in ("/abs/x", "", "a/../b", "./a"):
        with pytest.raises(ValueError):
            v.for_claude(bad)


def test_escape_free_text():
    assert View(private=False).escape("line1" + chr(10) + "line2") == "line1\\u{000a}line2"


def expected_placeholder(key_text: str, entry: str) -> str:
    raw = entry.encode("utf-8", "surrogateescape")
    # the store keeps the key as 64 hex characters and uses that text as the HMAC key
    mac = hmac.new(key_text.encode("ascii"), raw, hashlib.sha256)
    return "entry-" + mac.hexdigest()[:12]


@pytest.mark.parametrize("entry", [NAME, "a/" + NAME, "a" + chr(0xDCFF) + ".txt"])
def test_placeholder_is_keyed_known_answer(store, entry):
    key_text = private_file(store, "view-key").read_text()
    assert View(private=True, store=store).for_claude(entry) == expected_placeholder(
        key_text, entry
    )


def second_store(tmp_path):
    root = tmp_path / "root"
    os.makedirs(root / "runs" / "r2" / "private", mode=0o700)
    run = PurePosixPath("runs/r2")
    view.init_store(root, run)
    return root, run


def test_other_key_other_placeholder(store, tmp_path):
    other = second_store(tmp_path)
    assert (
        private_file(store, "view-key").read_text() != private_file(other, "view-key").read_text()
    )
    a = View(private=True, store=store).for_claude(NAME)
    b = View(private=True, store=other).for_claude(NAME)
    assert a != b


def test_storeless_views_have_own_keys():
    a = View(private=True).for_claude(NAME)
    b = View(private=True).for_claude(NAME)
    assert a != b
    one = View(private=True)
    assert one.for_claude(NAME) == one.for_claude(NAME)


def test_storeless_key_is_random_per_view():
    keys = {View(private=True)._key for _ in range(4)}
    assert len(keys) == 4
    assert all(len(k) == 32 for k in keys)


@pytest.mark.parametrize("extra", ["0", "\n", "ab"])
def test_view_key_with_trailing_chars_rejected(store, extra):
    key = private_file(store, "view-key")
    key.write_text(key.read_text() + extra)
    with pytest.raises(ValueError):
        View(private=True, store=store)


def test_init_store_private_is_a_file(tmp_path):
    root = tmp_path / "root"
    ensure_data_root(root)
    os.makedirs(root / "runs" / "r3")
    (root / "runs" / "r3" / "private").write_text("x")
    with pytest.raises(ValueError, match="not a directory"):
        view.init_store(root, PurePosixPath("runs/r3"))


@pytest.mark.parametrize(
    "action",
    [
        lambda v: pickle.dumps(v),
        lambda v: pickle.dumps(v, protocol=0),
        lambda v: copy.copy(v),
        lambda v: copy.deepcopy(v),
        lambda v: v.__getstate__(),
        lambda v: v.__reduce__(),
        lambda v: v.__reduce_ex__(4),
    ],
    ids=["pickle", "pickle-0", "copy", "deepcopy", "getstate", "reduce", "reduce-ex"],
)
def test_view_refuses_pickle_and_copy(action):
    v = View(private=True)
    v.for_claude(NAME)
    with pytest.raises(TypeError) as info:
        action(v)
    assert str(info.value) == "View cannot be pickled or copied"
    assert NAME not in str(info.value)


# ------------------------------------------------------------------ pins from the fix2 sweep


def test_store_property(store):
    assert View(private=True, store=store).store == store
    assert View(private=False, store=store).store == store
    assert View(private=True).store is None


@pytest.mark.parametrize(
    "placeholder", ["entry-" + "0" * 12, "not a placeholder"], ids=["well-shaped", "ill-shaped"]
)
def test_reveal_unknown_placeholder_text(store, placeholder):
    with pytest.raises(LookupError) as info:
        View(private=True, store=store).reveal(placeholder)
    assert type(info.value) is LookupError
    assert str(info.value) == "unknown placeholder"


def test_reveal_refuses_an_ill_shaped_key_even_if_mapped(store):
    v = View(private=True, store=store)
    v._map["not a placeholder"] = "x"
    with pytest.raises(LookupError) as info:
        v.reveal("not a placeholder")
    assert str(info.value) == "unknown placeholder"


def test_reveal_without_store_text(store):
    nostore = View(private=True)
    p = nostore.for_claude(NAME)
    for v in (nostore, View(private=False, store=store)):
        with pytest.raises(LookupError) as info:
            v.reveal(p)
        assert type(info.value) is LookupError
        assert str(info.value) == "no placeholder store"


def test_save_merges_other_runs_into_the_map(store):
    a = View(private=True, store=store)
    b = View(private=True, store=store)
    pa = a.for_claude("x")
    pb = b.for_claude("y")
    b.save()
    a.save()
    assert a.reveal(pa) == "x"
    assert a.reveal(pb) == "y"


def test_saved_names_are_sorted_by_key(store):
    v = View(private=True, store=store)
    for i in range(20):
        v.for_claude(f"file{i}.txt")
    v.save()
    keys = list(json.loads(private_file(store, "names.json").read_text()))
    assert len(keys) == 20
    assert keys == sorted(keys)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("a\\b", "a\\\\b"), ("\\", "\\\\"), ("a\\\\b", "a\\\\\\\\b"), ("a b", "a b")],
    ids=["one", "only", "two", "space"],
)
def test_escape_doubles_backslashes(text, expected):
    assert View(private=False).escape(text) == expected


def test_key_with_a_non_ascii_byte_is_malformed(store):
    private_file(store, "view-key").write_bytes(b"\xff" * 64)
    with pytest.raises(ValueError) as info:
        View(private=True, store=store)
    assert str(info.value) == "view key malformed"


def test_store_error_texts(store):
    key = private_file(store, "view-key")
    names_json = private_file(store, "names.json")
    key_text = key.read_text()
    cases = [
        ("view key malformed", key, "zz"),
        ("placeholder map unreadable", names_json, "not json"),
        ("placeholder map is not an object", names_json, "[1]"),
        ("placeholder map entry malformed", names_json, '{"x": "y"}'),
        ("placeholder map entry malformed", names_json, '{"entry-000000000000": 5}'),
        (
            "placeholder map entry does not match its name",
            names_json,
            '{"entry-000000000000": "x"}',
        ),
    ]
    for text, target, content in cases:
        key.write_text(key_text)
        names_json.write_text("{}")
        target.write_text(content)
        with pytest.raises(ValueError) as info:
            View(private=True, store=store)
        assert str(info.value) == text
    key.write_text(key_text)
    names_json.write_text("{}")
    os.unlink(key)
    with pytest.raises(ValueError) as info:
        View(private=True, store=store)
    assert str(info.value) == "view key missing"


def test_init_store_error_texts(tmp_path):
    root = tmp_path / "root"
    ensure_data_root(root)
    os.makedirs(root / "runs" / "r2")
    with pytest.raises(ValueError) as info:
        view.init_store(root, PurePosixPath("runs/r2"))
    assert str(info.value) == f"private folder missing: {root / 'runs' / 'r2' / 'private'}"
    os.makedirs(root / "runs" / "r3")
    (root / "runs" / "r3" / "private").write_text("x")
    with pytest.raises(ValueError) as info:
        view.init_store(root, PurePosixPath("runs/r3"))
    assert (
        str(info.value) == f"private folder is not a directory: {root / 'runs' / 'r3' / 'private'}"
    )


@pytest.mark.parametrize("bad", ["/abs/x", "", "a/../b", "./a", "a//b"])
def test_entry_domain_text(bad):
    with pytest.raises(ValueError) as info:
        View(private=False).for_claude(bad)
    assert str(info.value) == "entry must be a relative path without empty, . or .. parts"


# ------------------------------------------------------------------ rev 7: plain-only escape, final class


def test_escape_refuses_private_mode():
    with pytest.raises(ValueError) as info:
        View(private=True).escape("x")
    assert str(info.value) == "escape is for plain mode"
    assert View(private=True).for_claude("x").startswith("entry-")
    assert View(private=False).escape("x") == "x"


def test_view_cannot_be_subclassed():
    with pytest.raises(TypeError) as info:
        type("V", (View,), {})
    assert str(info.value) == "View cannot be subclassed"


def test_user_error_private_text_default():
    assert view.UserError.private_text == "the command was refused"
