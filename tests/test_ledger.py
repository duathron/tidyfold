import errno
import json
import os
from pathlib import Path, PurePosixPath

import pytest

from tidyfold import cli, config, datafs, ledger
from tidyfold.paths import ensure_data_root


def _tree(tmp_path):
    d = tmp_path / "pkg"
    (d / "sub").mkdir(parents=True)
    (d / "a.py").write_text("a = 1\n")
    (d / "sub" / "b.py").write_text("b = 2\n")
    return d


def test_code_hash_stable_and_content(tmp_path):
    d = _tree(tmp_path)
    h = ledger.code_hash(d)
    assert h == ledger.code_hash(d)
    (d / "a.py").write_text("a = 2\n")
    assert ledger.code_hash(d) != h


def test_code_hash_rename(tmp_path):
    d = _tree(tmp_path)
    h = ledger.code_hash(d)
    (d / "a.py").rename(d / "c.py")
    assert ledger.code_hash(d) != h


def test_code_hash_ignores_pycache_and_non_py(tmp_path):
    d = _tree(tmp_path)
    h = ledger.code_hash(d)
    (d / "__pycache__").mkdir()
    (d / "__pycache__" / "x.py").write_text("zzz")
    (d / "notes.txt").write_text("zzz")
    assert ledger.code_hash(d) == h


def test_code_hash_ignores_directories_named_py(tmp_path):
    d = _tree(tmp_path)
    h = ledger.code_hash(d)
    (d / "pkg.py").mkdir()
    (d / "pkg.py" / "inner.txt").write_text("zzz")
    assert ledger.code_hash(d) == h


def test_code_hash_default_is_hex64():
    h = ledger.code_hash()
    assert len(h) == 64 and int(h, 16) >= 0


def test_binding():
    e = config.effective(None, {})
    assert ledger.binding(e, "s", "c") == ledger.binding(e, "s", "c")
    assert ledger.binding(e, "s", "c") != ledger.binding(e, "t", "c")
    assert ledger.binding(e, "s", "a") != ledger.binding(e, "s", "b")
    e3 = config.effective(None, {"max_depth": 3})
    assert ledger.binding(e3, "s", "c") != ledger.binding(e, "s", "c")


# ---- open / append / read ----

REL = PurePosixPath("runs/x/journal.jsonl")


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "root"
    ensure_data_root(r)
    os.makedirs(r / "runs" / "x")
    return r


def hdr(binding="B", fmt=1):
    return (
        json.dumps(
            {"binding": binding, "format": fmt}, sort_keys=True, separators=(",", ":")
        ).encode()
        + b"\n"
    )


def put(root, data):
    p = root / REL
    p.write_bytes(data)
    return p


def snapshot(root):
    out = {}
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            p = os.path.join(dp, n)
            out[p] = (
                None
                if os.path.isdir(p) and not os.path.islink(p)
                else (
                    os.readlink(p)
                    if os.path.islink(p)
                    else (b"" if not os.path.isfile(p) else Path(p).read_bytes())
                )
            )
    return out


def stale(root):
    return sorted(p for p in os.listdir(root / "runs" / "x") if ".stale." in p)


def test_open_missing(root, monkeypatch):
    calls = []
    real = datafs.atomic_write
    monkeypatch.setattr(datafs, "atomic_write", lambda *a: calls.append(1) or real(*a))
    lg = ledger.open(root, REL, "B")
    assert (root / REL).read_bytes() == hdr()
    assert lg.entries == [] and lg.quarantined is None
    assert calls == [1]


def test_append_reopen(root):
    lg = ledger.open(root, REL, "B")
    for i in range(3):
        lg.append({"i": i})
    again = ledger.open(root, REL, "B")
    assert again.entries == [{"i": 0}, {"i": 1}, {"i": 2}] == lg.entries


def test_other_binding_quarantines(root):
    lg = ledger.open(root, REL, "B")
    lg.append({"i": 1})
    old = (root / REL).read_bytes()
    new = ledger.open(root, REL, "C")
    assert new.quarantined is not None and new.quarantined.read_bytes() == old
    assert (root / REL).read_bytes() == hdr("C")
    assert new.entries == []


def test_alternating_bindings_distinct_quarantine(root):
    for b in ("A", "B", "A", "B"):
        ledger.open(root, REL, b)
    assert len(stale(root)) == 3


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"garbage\n",
        b"[1]\n",
        hdr(fmt=2),
        b'{"binding":"B","format":true}\n',
        b'{"format":1}\n',
        b"\xff\n",
        b'{"binding":"B","format":1}',
    ],
)
def test_bad_header_quarantined(root, data):
    put(root, data)
    lg = ledger.open(root, REL, "B")
    assert lg.quarantined is not None and lg.quarantined.read_bytes() == data
    assert (root / REL).read_bytes() == hdr()


def test_torn_tail(root):
    put(root, hdr() + b'{"a":1}\n{"a":')
    lg = ledger.open(root, REL, "B")
    assert lg.entries == [{"a": 1}]
    assert (root / REL).read_bytes().endswith(b"\n")
    lg.append({"a": 2})
    assert ledger.open(root, REL, "B").entries == [{"a": 1}, {"a": 2}]


def test_torn_tail_and_bad_middle(root):
    data = hdr() + b"oops\n" + b'{"a":'
    put(root, data)
    with pytest.raises(ledger.LedgerError, match="line 2"):
        ledger.open(root, REL, "B")
    assert (root / REL).read_bytes() == data
    assert not stale(root)


def test_bad_last_line(root):
    put(root, hdr() + b"[1]\n")
    with pytest.raises(ledger.LedgerError):
        ledger.open(root, REL, "B")


@pytest.mark.parametrize(
    "line",
    [
        b'{"a":"\xff"}\n',
        b'{"a":NaN}\n',
        b'{"a":1e999}\n',
        b'{"a":' + b"[" * 100000 + b"]" * 100000 + b"}\n",
    ],
)
def test_bad_body_lines(root, line):
    data = hdr() + line
    put(root, data)
    with pytest.raises(ledger.LedgerError):
        ledger.open(root, REL, "B")
    assert (root / REL).read_bytes() == data
    with pytest.raises(ledger.LedgerError):
        ledger.read(root, REL)


def test_round_trip(root):
    lg = ledger.open(root, REL, "B")
    lg.append({"s": chr(0xDC80) + "a\nb" + chr(0x202E), "t": (1, 2)})
    before = list(lg.entries)
    assert ledger.open(root, REL, "B").entries == before
    assert (root / REL).read_bytes().count(b"\n") == 2


def test_append_bad_records(root):
    lg = ledger.open(root, REL, "B")
    before = (root / REL).read_bytes()
    with pytest.raises(TypeError):
        lg.append([1])
    with pytest.raises(ValueError):
        lg.append({"x": float("nan")})
    assert (root / REL).read_bytes() == before


def test_swap_after_open(root, tmp_path):
    lg = ledger.open(root, REL, "B")
    other = tmp_path / "other"
    other.write_bytes(b"foreign")
    os.replace(other, root / REL)
    with pytest.raises(ledger.LedgerError):
        lg.append({"a": 1})
    assert (root / REL).read_bytes() == b"foreign"
    assert lg.entries == []


@pytest.mark.timeout(5)
@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_hostile_path(root, tmp_path, kind):
    p = root / REL
    if kind == "symlink":
        (tmp_path / "t").write_bytes(hdr())
        p.symlink_to(tmp_path / "t")
    else:
        os.mkfifo(p)
    snap = snapshot(root)
    with pytest.raises(ValueError):
        ledger.open(root, REL, "B")
    with pytest.raises(ValueError):
        ledger.read(root, REL)
    assert snapshot(root) == snap


@pytest.mark.parametrize(
    "data,expect",
    [
        (hdr("OTHER") + b'{"a":1}\n', [{"a": 1}]),
        (hdr() + b'{"a":1}\n{"a":', [{"a": 1}]),
        (b"garbage\n", ledger.LedgerError),
        (hdr() + b"oops\n", ledger.LedgerError),
    ],
)
def test_reader_no_side_effects(root, data, expect):
    put(root, data)
    snap = snapshot(root)
    if expect is ledger.LedgerError:
        with pytest.raises(ledger.LedgerError):
            ledger.read(root, REL)
    else:
        view = ledger.read(root, REL)
        assert view.entries == expect
    assert snapshot(root) == snap


def test_reader_missing(root):
    snap = snapshot(root)
    assert ledger.read(root, REL) is None
    assert ledger.read(root, PurePosixPath("runs/never/j.jsonl")) is None
    assert snapshot(root) == snap


def test_bookkeeping_not_mutating(root):
    assert cli.MUTATING.get() is False
    ledger.open(root, REL, "B").append({"a": 1})


def _partial_write(monkeypatch):
    real = os.write
    state = {"n": 0}

    def w(fd, b):
        state["n"] += 1
        if state["n"] == 1:
            return real(fd, bytes(b[:5]))
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(datafs.os, "write", w)


def test_partial_write_does_not_poison(root, monkeypatch):
    lg = ledger.open(root, REL, "B")
    lg.append({"i": 0})
    before = (root / REL).read_bytes()
    with monkeypatch.context() as m:
        _partial_write(m)
        with pytest.raises(OSError):
            lg.append({"i": 1})
    assert (root / REL).read_bytes() == before
    assert lg.entries == [{"i": 0}]
    with pytest.raises(ledger.LedgerError, match="needs reopen"):
        lg.append({"i": 2})
    assert (root / REL).read_bytes() == before
    again = ledger.open(root, REL, "B")
    assert again.entries == [{"i": 0}]
    again.append({"i": 3})
    assert ledger.open(root, REL, "B").entries == [{"i": 0}, {"i": 3}]


def test_partial_write_truncate_failure_still_broken(root, monkeypatch):
    lg = ledger.open(root, REL, "B")

    def bad(fd, n):
        raise OSError(errno.EIO, "trunc")

    _partial_write(monkeypatch)
    monkeypatch.setattr(datafs.os, "ftruncate", bad)
    with pytest.raises(OSError) as ei:
        lg.append({"i": 1})
    assert ei.value.errno == errno.ENOSPC
    with pytest.raises(ledger.LedgerError, match="needs reopen"):
        lg.append({"i": 2})


def test_refusals_do_not_break_and_bad_records_do_not_break(root):
    lg = ledger.open(root, REL, "B")
    with pytest.raises(TypeError):
        lg.append([1])
    with pytest.raises(ValueError):
        lg.append({"x": float("nan")})
    lg.append({"ok": 1})
    assert ledger.open(root, REL, "B").entries == [{"ok": 1}]


def test_hard_linked_ledger_refused(root, tmp_path):
    foreign = tmp_path / "foreign"
    foreign.write_bytes(hdr())
    os.link(foreign, root / REL)
    lg = ledger.open(root, REL, "B")
    with pytest.raises(ledger.LedgerError):
        lg.append({"a": 1})
    assert foreign.read_bytes() == hdr()
    assert lg.entries == []


def test_other_value_error_not_mapped(root, monkeypatch):
    lg = ledger.open(root, REL, "B")

    def boom(*a, **k):
        raise ValueError("identity changed")

    monkeypatch.setattr(datafs, "append", boom)
    with pytest.raises(ValueError) as ei:
        lg.append({"a": 1})
    assert not isinstance(ei.value, ledger.LedgerError)
    with pytest.raises(ledger.LedgerError, match="needs reopen"):
        lg.append({"a": 2})


def _spy_read(monkeypatch):
    real = datafs.read
    calls = []

    def spy(r, rel):
        calls.append(1)
        got = real(r, rel)
        if len(calls) > 1 and got is not None:
            return got[0], (0, 0)
        return got

    monkeypatch.setattr(datafs, "read", spy)
    return calls


@pytest.mark.parametrize("case", ["missing", "tail", "stale", "clean"])
def test_identity_from_single_read(root, monkeypatch, case):
    if case == "tail":
        put(root, hdr() + b'{"a":1}\n{"a":')
    elif case == "stale":
        put(root, hdr("OTHER"))
    elif case == "clean":
        put(root, hdr())
    calls = _spy_read(monkeypatch)
    lg = ledger.open(root, REL, "B")
    st = os.stat(root / REL)
    assert lg.identity == (st.st_dev, st.st_ino)
    assert calls == [1]


def test_symlinked_parent_rejected(root, tmp_path):
    os.rename(root / "runs" / "x", root / "runs" / "real")
    os.symlink(root / "runs" / "real", root / "runs" / "x")
    snap = snapshot(root)
    with pytest.raises(ValueError):
        ledger.open(root, REL, "B")
    with pytest.raises(ValueError):
        ledger.read(root, REL)
    assert snapshot(root) == snap


def test_reader_header_without_newline(root):
    put(root, b'{"binding":"B","format":1}')
    with pytest.raises(ledger.LedgerError):
        ledger.read(root, REL)
