import json

import pytest

from tidyfold import strictjson


def depth_of(value) -> int:
    """Own iterative depth counter: scalar 0, each list/dict level +1."""
    best = 0
    stack = [(value, 0)]
    while stack:
        v, d = stack.pop()
        if isinstance(v, list | dict):
            d += 1
            best = max(best, d)
            stack.extend((c, d) for c in (v.values() if isinstance(v, dict) else v))
    return best


def nest_list(n: int) -> bytes:
    return b"[" * n + b"1" + b"]" * n


def nest_dict(n: int) -> bytes:
    return b'{"a":' * n + b"1" + b"}" * n


def test_depth_counter_itself():
    assert depth_of(1) == 0
    assert depth_of([]) == 1
    assert depth_of(json.loads(nest_list(32))) == 32
    assert depth_of(json.loads(nest_dict(32))) == 32
    assert depth_of({"a": [{"b": [1]}]}) == 4


@pytest.mark.parametrize("make", [nest_list, nest_dict])
def test_depth_32_returned(make):
    raw = make(32)
    assert depth_of(json.loads(raw)) == 32
    assert strictjson.loads(raw) == json.loads(raw)


def test_depth_32_mixed_returned():
    raw = b'{"a":[' * 16 + b"1" + b"]}" * 16
    assert depth_of(json.loads(raw)) == 32
    assert strictjson.loads(raw) == json.loads(raw)


@pytest.mark.parametrize("make", [nest_list, nest_dict])
def test_depth_33_rejected(make):
    raw = make(33)
    assert depth_of(json.loads(raw)) == 33
    with pytest.raises(ValueError, match="depth"):
        strictjson.loads(raw)


def test_depth_33_mixed_rejected():
    raw = b'{"a":[' * 16 + b"[1]" + b"]}" * 16
    assert depth_of(json.loads(raw)) == 33
    with pytest.raises(ValueError, match="depth"):
        strictjson.loads(raw)


@pytest.mark.parametrize("n", [100000, 250000])
def test_balanced_very_deep_rejected(n):
    with pytest.raises(ValueError):
        strictjson.loads(nest_list(n))


def test_unbalanced_deep_rejected():
    with pytest.raises(ValueError):
        strictjson.loads(b"[" * 100000)


@pytest.mark.parametrize(
    "raw",
    [
        b"NaN",
        b"Infinity",
        b"-Infinity",
        b"[NaN]",
        b"1e999",
        b"-1e999",
        b"\xff",
        "[1]".encode("utf-16"),
        "[1]".encode("utf-32"),
        b"\xef\xbb\xbf[1]",
        b"not json",
        b"",
    ],
)
def test_rejected_inputs(raw):
    with pytest.raises(ValueError):
        strictjson.loads(raw)


@pytest.mark.parametrize(
    ("raw", "want"),
    [(b"1.5", 1.5), (b"0", 0), (b'"x"', "x"), (b"{}", {}), (b'{"a":[1,2.5]}', {"a": [1, 2.5]})],
)
def test_plain_values_returned(raw, want):
    assert strictjson.loads(raw) == want


def test_max_depth_parameter():
    with pytest.raises(ValueError, match="depth"):
        strictjson.loads(b"[]", max_depth=0)
    assert strictjson.loads(b"1", max_depth=0) == 1
    assert strictjson.loads(b"[]", max_depth=1) == []


def test_max_depth_constant():
    assert strictjson.MAX_DEPTH == 32


def test_recursion_error_converted(monkeypatch):
    def boom(*a, **k):
        raise RecursionError("x")

    monkeypatch.setattr(strictjson.json, "loads", boom)
    with pytest.raises(ValueError) as ei:
        strictjson.loads(b"[1]")
    assert isinstance(ei.value.__cause__, RecursionError)
