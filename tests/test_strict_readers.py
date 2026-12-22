"""Every JSON reader rejects a payload deeper than 32 (S2..S7), shape-valid except for the depth.

`nest(n)` is `[` x (n-1) + `1` + `]` x (n-1); placed as a value at depth 1 of the outer
object the whole payload has depth exactly n (`{"a":<33>}` holds 32 bracket pairs).
"""

import json
import os
from pathlib import Path, PurePosixPath

import pytest
from test_backend import Srv, fixed, spec_for
from test_lock import dirfds, held, mk, record_of, root  # noqa: F401

from tidyfold import backend, config, datafs, ledger, lock, view
from tidyfold.paths import ensure_data_root
from tidyfold.view import View


def nest(n: int) -> str:
    return "[" * (n - 1) + "1" + "]" * (n - 1)


def depth_of(value) -> int:
    best = 0
    stack = [(value, 0)]
    while stack:
        v, d = stack.pop()
        if isinstance(v, list | dict):
            d += 1
            best = max(best, d)
            stack.extend((c, d) for c in (v.values() if isinstance(v, dict) else v))
    return best


def payload(n: int) -> str:
    """An object with one extra key `x` holding nest(n); total depth n."""
    return '{"x":' + nest(n) + "}"


def deep_obj(n: int) -> dict:
    """Python object with total depth n: {"a": [[..1..]]}."""
    v: object = 1
    for _ in range(n - 1):
        v = [v]
    return {"a": v}


def test_fixture_depths_are_exact():
    assert depth_of(json.loads(payload(33))) == 33
    assert depth_of(json.loads(payload(32))) == 32
    assert depth_of(deep_obj(33)) == 33
    assert depth_of(deep_obj(32)) == 32


# ---- ledger ----------------------------------------------------------------

REL = PurePosixPath("runs/x/journal.jsonl")


@pytest.fixture
def lroot(tmp_path):
    r = tmp_path / "lroot"
    ensure_data_root(r)
    os.makedirs(r / "runs" / "x")
    return r


def put(r, data):
    datafs.atomic_write(r, REL, data)


def hdr_x(n: int) -> bytes:
    h = '{"binding":"B","format":1,"x":' + nest(n) + "}\n"
    assert depth_of(json.loads(h)) == n
    return h.encode()


PLAIN_HDR = b'{"binding":"B","format":1}\n'


def test_ledger_header_depth_33_read(lroot):
    put(lroot, hdr_x(33))
    with pytest.raises(ledger.LedgerError, match="bad header"):
        ledger.read(lroot, REL)


def test_ledger_header_depth_33_open_quarantines(lroot):
    data = hdr_x(33)
    put(lroot, data)
    lg = ledger.open(lroot, REL, "B")
    assert lg.quarantined is not None and lg.quarantined.read_bytes() == data
    assert lg.entries == []
    assert (lroot / REL).read_bytes() == PLAIN_HDR


def test_ledger_header_depth_32_keeps_entries(lroot):
    put(lroot, hdr_x(32) + b'{"a":1}\n')
    lg = ledger.open(lroot, REL, "B")
    assert lg.quarantined is None
    assert lg.entries == [{"a": 1}]


def test_ledger_body_depth_33(lroot):
    line = ('{"a":' + nest(33) + "}\n").encode()
    assert depth_of(json.loads(line)) == 33
    data = PLAIN_HDR + line
    put(lroot, data)
    with pytest.raises(ledger.LedgerError):
        ledger.open(lroot, REL, "B")
    with pytest.raises(ledger.LedgerError):
        ledger.read(lroot, REL)
    assert (lroot / REL).read_bytes() == data


def test_ledger_body_depth_32_read(lroot):
    line = ('{"a":' + nest(32) + "}\n").encode()
    put(lroot, PLAIN_HDR + line)
    assert len(ledger.read(lroot, REL).entries) == 1


def test_ledger_append_100000_deep_is_value_error(lroot):
    lg = ledger.open(lroot, REL, "B")
    before = (lroot / REL).read_bytes()
    v: object = 1
    for _ in range(100000):
        v = [v]
    with pytest.raises(ValueError):
        lg.append({"a": v})
    assert (lroot / REL).read_bytes() == before


def test_ledger_append_depth_33(lroot):
    lg = ledger.open(lroot, REL, "B")
    before = (lroot / REL).read_bytes()
    with pytest.raises(ValueError, match="depth"):
        lg.append(deep_obj(33))
    assert (lroot / REL).read_bytes() == before
    assert lg.entries == []
    lg.append({"ok": 1})
    assert ledger.read(lroot, REL).entries == [{"ok": 1}]


def test_ledger_append_depth_32_round_trips(lroot):
    lg = ledger.open(lroot, REL, "B")
    lg.append(deep_obj(32))
    assert lg.entries == [deep_obj(32)]
    assert ledger.read(lroot, REL).entries == [deep_obj(32)]


# ---- config ----------------------------------------------------------------


def test_config_depth_33(tmp_path):
    p = tmp_path / "cfg.json"
    p.write_text('{"model":"f","zz":' + nest(33) + "}")
    assert depth_of(json.loads(p.read_text())) == 33
    with pytest.raises(config.ConfigError) as e:
        config.effective(p, {})
    assert "cannot read settings: ValueError" in str(e.value)


# ---- view ------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    r = tmp_path / "vroot"
    ensure_data_root(r)
    run = PurePosixPath("runs/r1")
    os.makedirs(r / "runs" / "r1" / "private", mode=0o700)
    view.init_store(r, run)
    return r, run


def names_file(store) -> Path:
    r, run = store
    return r / run / "private" / "names.json"


def with_deep_extra(store) -> str:
    v = View(private=True, store=store)
    v.for_claude("a.txt")
    v.save()
    good = names_file(store).read_text()
    text = good[:-1] + ',"zz":' + nest(33) + "}"
    assert depth_of(json.loads(text)) == 33
    return text


def test_view_load_depth_33(store):
    names_file(store).write_text(with_deep_extra(store))
    with pytest.raises(ValueError, match="placeholder map unreadable"):
        View(private=True, store=store)


def test_view_save_depth_33(store):
    v = View(private=True, store=store)
    v.for_claude("a.txt")
    v.save()
    v.for_claude("b.txt")
    names_file(store).write_text(with_deep_extra(store))
    with pytest.raises(ValueError, match="placeholder map unreadable"):
        v.save()


# ---- lock ------------------------------------------------------------------


def test_lock_record_depth_33_is_unknown(root, tmp_path, held, dirfds):  # noqa: F811
    p, child = mk(tmp_path, "p", "p/child")
    extra = json.loads(nest(33))
    content = record_of(dirfds(child), x=extra)
    assert depth_of(json.loads(content)) == 33
    held(child, content)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, p)
    assert e.value.other.startswith("unknown")


def test_lock_record_depth_32_shows_the_path(root, tmp_path, held, dirfds):  # noqa: F811
    p, child = mk(tmp_path, "p", "p/child")
    extra = json.loads(nest(32))
    content = record_of(dirfds(child), x=extra)
    assert depth_of(json.loads(content)) == 32
    held(child, content)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, p)
    assert e.value.other == str(child.resolve())


# ---- backend ---------------------------------------------------------------


@pytest.mark.timeout(10)
def test_backend_depth_33_is_not_ollama():
    body = ('{"version":"1.2.3","x":' + nest(33) + "}").encode()
    assert depth_of(json.loads(body)) == 33
    with Srv(fixed(body)) as s:
        assert backend.version(spec_for(s.port)) == backend.Probe("not_ollama", None)


@pytest.mark.timeout(10)
def test_backend_depth_32_is_ok():
    body = ('{"version":"1.2.3","x":' + nest(32) + "}").encode()
    assert depth_of(json.loads(body)) == 32
    with Srv(fixed(body)) as s:
        assert backend.version(spec_for(s.port)) == backend.Probe("ok", "1.2.3")


def test_ledger_encode_recursion_error_is_value_error(lroot, monkeypatch):
    lg = ledger.open(lroot, REL, "B")
    before = (lroot / REL).read_bytes()

    def boom(*a, **k):
        raise RecursionError("x")

    monkeypatch.setattr(ledger.json, "dumps", boom)
    with pytest.raises(ValueError) as e:
        lg.append({"a": 1})
    assert str(e.value) == "ledger record nested too deeply"
    monkeypatch.undo()
    assert (lroot / REL).read_bytes() == before
    assert not lg._broken
    lg.append({"ok": 1})
    assert ledger.read(lroot, REL).entries == [{"ok": 1}]
