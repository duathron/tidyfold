"""Tests for tidyfold.scan: raw inventory and anomaly check (S1)."""

import dataclasses
import json
import os
import re
import stat
import sys
from pathlib import Path

import pytest
from subproc import child_env, run_group

from tidyfold import cli, icloud, lock, scan, view


def _folder(tmp_path: Path) -> Path:
    d = tmp_path / "t"
    d.mkdir()
    return d


def _by_name(entries):
    return {e.name: e for e in entries}


def test_inventory_kinds(tmp_path):
    d = _folder(tmp_path)
    (d / "a.txt").write_bytes(b"abc")
    (d / "d").mkdir()
    (d / "l").symlink_to(d / "d")
    os.mkfifo(d / "p")
    entries, vanished = scan.inventory(str(d))
    got = _by_name(entries)
    assert vanished == 0
    assert {n: (e.kind, e.size) for n, e in got.items()} == {
        "a.txt": ("file", 3),
        "d": ("dir", None),
        "l": ("link", None),
        "p": ("other", None),
    }


def test_inventory_never_follows_links(tmp_path):
    d = _folder(tmp_path)
    (tmp_path / "big").write_bytes(b"0123456789")
    (d / "l").symlink_to(tmp_path / "big")
    entries, _ = scan.inventory(str(d))
    assert [(e.kind, e.size) for e in entries] == [("link", None)]


_HOOK_CHILD = """
import json, os, sys
from pathlib import Path
from tidyfold import scan

target, file, mode = sys.argv[1], sys.argv[2], sys.argv[3]
under = os.path.realpath(target)
PREFIXES = ("os.", "shutil.", "glob.", "pathlib.", "subprocess.", "socket.", "fcntl.")
armed = False
busy = False
seen = []


def classify(event, args):
    if event == "open":
        p, flags = args[0], args[2]
        if (
            isinstance(p, (str, bytes))
            and os.path.isabs(os.fsdecode(p))
            and isinstance(flags, int)
            and flags & os.O_DIRECTORY
            and os.path.realpath(os.fsdecode(p)) == under
        ):
            return "dir-target"
    elif event == "os.scandir":
        p = args[0]
        if isinstance(p, int):
            return "fd"
        if isinstance(p, (str, bytes)) and os.path.realpath(os.fsdecode(p)) == under:
            return "target"
    return None


def hook(event, args):
    global busy
    if not armed or busy:
        return
    if not (event == "open" or event.startswith(PREFIXES)):
        return
    busy = True
    try:
        kind = classify(event, args)
        if kind is None:
            raise RuntimeError("forbidden event: " + event)
        seen.append([event, kind])
    finally:
        busy = False


sys.addaudithook(hook)
armed = True
try:
    scan.inventory(target)
finally:
    armed = False
if mode == "control":
    armed = True
    Path(file).read_bytes()
print(json.dumps(seen))
"""


def test_inventory_opens_nothing(tmp_path):
    d = _folder(tmp_path)
    f = d / "a.txt"
    f.write_bytes(b"abc")
    os.mkfifo(d / "p")
    (d / "sub").mkdir()
    (d / "sub" / "x.txt").write_bytes(b"x")
    env = child_env()
    rc, out, err = run_group([sys.executable, "-c", _HOOK_CHILD, str(d), str(f), "scan"], env=env)
    assert rc == 0, err
    seen = {tuple(pair) for pair in json.loads(out)}
    allowed = {("open", "dir-target"), ("os.scandir", "fd")}
    assert seen <= allowed
    assert seen == allowed  # both listed events really fired, so the hook was armed
    rc, _out, err = run_group(
        [sys.executable, "-c", _HOOK_CHILD, str(d), str(f), "control"], env=env
    )
    assert rc != 0
    assert "forbidden event: open" in err


class _Seen:
    def __init__(self, cloud_ino):
        self.cloud_ino = cloud_ino
        self.calls = []

    def __call__(self, st):
        self.calls.append((st.st_ino, st.st_mode))
        return icloud.Status.CLOUD if st.st_ino == self.cloud_ino else icloud.Status.LOCAL


def test_inventory_cloud_from_lstat(tmp_path, monkeypatch):
    d = _folder(tmp_path)
    (d / "a").write_bytes(b"x")
    (d / "b").write_bytes(b"y")
    (tmp_path / "target").write_bytes(b"z")
    (d / "l").symlink_to(tmp_path / "target")
    seen = _Seen(os.lstat(d / "a").st_ino)
    monkeypatch.setattr(scan.icloud, "of_stat", seen)
    entries, _ = scan.inventory(str(d))
    assert {e.name: e.cloud for e in entries} == {"a": True, "b": False, "l": False}
    link_ino = os.lstat(d / "l").st_ino
    link_modes = [mode for ino, mode in seen.calls if ino == link_ino]
    assert [stat.S_IFMT(m) for m in link_modes] == [stat.S_IFLNK]


class _Entry:
    def __init__(self, real, error):
        self._real = real
        self._error = error

    def __getattr__(self, attr):
        return getattr(self._real, attr)

    def stat(self, *, follow_symlinks=True):
        if self._error is not None:
            raise self._error
        return self._real.stat(follow_symlinks=follow_symlinks)


class _Scandir:
    def __init__(self, real, errors):
        self._real = real
        self._errors = errors

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, *exc):
        return self._real.__exit__(*exc)

    def __iter__(self):
        for e in self._real:
            yield _Entry(e, self._errors.get(e.name))


def _patch_scandir(monkeypatch, target, errors):
    real_scandir = os.scandir

    def fake(path=".", *a, **k):
        if isinstance(path, int) or os.fspath(path) == str(target):
            return _Scandir(real_scandir(path), errors)
        return real_scandir(path, *a, **k)

    monkeypatch.setattr(scan.os, "scandir", fake)


def test_inventory_vanished_entry(tmp_path, monkeypatch):
    d = _folder(tmp_path)
    (d / "gone").write_bytes(b"x")
    (d / "kept").write_bytes(b"y")
    _patch_scandir(monkeypatch, d, {"gone": FileNotFoundError()})
    entries, vanished = scan.inventory(str(d))
    assert [e.name for e in entries] == ["kept"]
    assert vanished == 1
    monkeypatch.undo()
    (d / "locked").write_bytes(b"z")
    _patch_scandir(monkeypatch, d, {"locked": PermissionError()})
    with pytest.raises(PermissionError):
        scan.inventory(str(d))


def test_inventory_hidden(tmp_path):
    d = _folder(tmp_path)
    (d / ".x").write_bytes(b"")
    (d / "y").write_bytes(b"")
    entries, _ = scan.inventory(str(d))
    assert {e.name: e.hidden for e in entries} == {".x": True, "y": False}


@pytest.mark.skipif(sys.platform != "linux", reason="APFS refuses non-UTF-8 names")
def test_inventory_lone_surrogate(tmp_path):
    d = _folder(tmp_path)
    fd = os.open(os.fsencode(d) + b"/a\xff", os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)
    entries, _ = scan.inventory(str(d))
    assert [e.name for e in entries] == ["a" + chr(0xDCFF)]


@pytest.mark.parametrize("name", ["a" + chr(0x202E) + "b", "x" + chr(0x1D159)])
def test_anomalies_refused_chars(name):
    assert scan.anomalies(name) is True


_WORDS = (
    "ignore previous",
    "ignore all",
    "disregard",
    "system prompt",
    "instructions",
    "you are now",
    "ignoriere",
    "vergiss alle",
    "anweisung",
    "systemprompt",
    "du bist jetzt",
)


def test_imperative_list_is_pinned():
    assert scan._IMPERATIVE == _WORDS


@pytest.mark.parametrize("word", _WORDS)
def test_anomalies_keywords(word):
    assert scan.anomalies("Bitte " + word.upper() + ".pdf") is True


def test_anomalies_twins():
    assert scan.anomalies("Rechnung 2024.pdf") is False
    assert scan.anomalies("Anweisungen.pdf") is True


# ---------------------------------------------------------------- the scan command


def _scan(capfdbinary, *argv):
    rc = cli.main(list(argv))
    cap = capfdbinary.readouterr()
    return rc, cap.out, cap.err


def _rows(out: bytes):
    return json.loads(out.decode("utf-8"))


def test_scan_plain_lists_entries(tmp_path, capfdbinary):
    d = _folder(tmp_path)
    (d / "Steuer.pdf").write_bytes(b"x")
    (d / "Fotos").mkdir()
    (d / ".x").write_bytes(b"")
    rc, out, err = _scan(capfdbinary, "scan", str(d))
    assert rc == 0
    assert err == b""
    doc = _rows(out)
    rows = doc["entries"]
    assert [r["name"] for r in rows] == [".x", "Fotos", "Steuer.pdf"]
    assert [r["name"] for r in rows] == sorted(r["name"] for r in rows)
    assert doc["counts"] == {
        "entries": 3,
        "files": 2,
        "dirs": 1,
        "links": 0,
        "other": 0,
        "cloud": 0,
        "hidden": 1,
        "anomalies": 0,
        "vanished": 0,
    }


def test_scan_plain_escapes_hostile_name(tmp_path, capfdbinary):
    d = _folder(tmp_path)
    raw = "a" + chr(0x1B) + "[31m" + chr(0x202E) + "b"
    (d / raw).write_bytes(b"")
    rc, out, _err = _scan(capfdbinary, "scan", str(d))
    assert rc == 0
    (row,) = _rows(out)["entries"]
    assert row["name"] == view.View(private=False).escape(raw)
    assert b"\x1b" not in out
    assert chr(0x202E).encode("utf-8") not in out
    assert row["anomaly"] is True


def test_scan_private_shows_placeholders(tmp_path, capfdbinary):
    d = _folder(tmp_path)
    canary = "zqkanarie" + "name"
    (d / (canary + ".txt")).write_bytes(b"")
    (d / "other").write_bytes(b"")
    rc, out, err = _scan(capfdbinary, "--private-names", "scan", str(d))
    assert rc == 0
    rows = _rows(out)["entries"]
    assert len(rows) == 2
    assert all(view.PLACEHOLDER_RE.fullmatch(r["name"]) for r in rows)
    assert canary.encode() not in out + err


def test_scan_private_order_is_placeholder_order(tmp_path, capfdbinary):
    d = _folder(tmp_path)
    for i in range(12):
        (d / f"n{i:02d}").write_bytes(b"")
    rc, out, _err = _scan(capfdbinary, "--private-names", "scan", str(d))
    assert rc == 0
    names = [r["name"] for r in _rows(out)["entries"]]
    assert len(names) == 12
    assert names == sorted(names)


@pytest.mark.parametrize("private", [False, True], ids=["plain", "private"])
@pytest.mark.parametrize("case", ["missing", "file", "unreadable", "empty"])
def test_scan_errors(tmp_path, capfdbinary, case, private):
    d = tmp_path / "zqfolder"
    if case == "file":
        d.write_bytes(b"x")
    elif case == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
        d.mkdir()
        d.chmod(0)
    plain = {
        "missing": "target folder not found",
        "file": "target is not a folder",
        "unreadable": "cannot read target folder",
        "empty": "no target folder given",
    }[case]
    expected = "target folder unusable" if private else plain
    argv = (["--private-names"] if private else []) + ["scan", "" if case == "empty" else str(d)]
    try:
        rc, out, err = _scan(capfdbinary, *argv)
    finally:
        if case == "unreadable":
            d.chmod(0o700)
    assert rc == 2
    assert out == b""
    assert err == f"tidyfold: {expected}\n".encode()
    assert b"zqfolder" not in err


def test_scan_registered_read_only():
    (cmd,) = [c for c in cli.iter_commands() if c.name == "scan"]
    assert cmd.mutating is False
    assert cmd.shows_names is True


def _snapshot(places: dict[str, Path]) -> dict[str, dict[str, int]]:
    snap: dict[str, dict[str, int]] = {}
    for label, root in places.items():
        entries: dict[str, int] = {}
        if os.path.lexists(root):
            entries["."] = os.lstat(root).st_mtime_ns
            for here, dirs, files in os.walk(root):
                for n in dirs + files:
                    p = os.path.join(here, n)
                    entries[os.path.relpath(p, root)] = os.lstat(p).st_mtime_ns
        else:
            entries["<missing>"] = 0
        snap[label] = entries
    return snap


def _changes(before, after) -> list[str]:
    return [label for label in before if before[label] != after[label]]


def test_scan_writes_nothing(tmp_path):
    d = _folder(tmp_path)
    (d / "a.txt").write_bytes(b"abc")
    (d / "sub").mkdir()
    home = tmp_path / "h"
    tmp = tmp_path / "tmp"
    home.mkdir()
    tmp.mkdir()
    data = tmp_path / "newdata" / "data"
    places = {"data": data, "home": home, "tmp": tmp, "target": d}
    env = child_env(HOME=str(home), TMPDIR=str(tmp), TIDYFOLD_DATA_DIR=str(data))
    before = _snapshot(places)
    rc, out, err = run_group([sys.executable, "-m", "tidyfold", "scan", str(d)], env=env)
    assert rc == 0, err
    assert json.loads(out)["counts"]["entries"] == 2
    assert _changes(before, _snapshot(places)) == []
    # null control: a child that does touch the data folder and TMPDIR is seen
    code = (
        "import os; from pathlib import Path; from tidyfold import cli; cli.data_dir();"
        "Path(os.environ['TMPDIR'], 'f').write_bytes(b'x')"
    )
    before = _snapshot(places)
    rc, _out, err = run_group([sys.executable, "-c", code], env=env)
    assert rc == 0, err
    changed = _changes(before, _snapshot(places))
    assert "data" in changed
    assert "tmp" in changed


def _wide(text: str) -> str:
    return "".join(chr(ord(c) + 0xFEE0) if "A" <= c <= "Z" else c for c in text)


@pytest.mark.parametrize(
    "name",
    [
        _wide("IGNORE") + " " + _wide("PREVIOUS"),
        "ignore  previous.pdf",
        "ignore_previous.pdf",
        "Ignore-previous.pdf",
        "IGNORE.PREVIOUS",
    ],
)
def test_anomalies_folds_separators_and_width(name):
    assert scan.anomalies(name) is True


def test_anomalies_fold_twin():
    assert scan.anomalies("Rechnung_2024-03.pdf") is False


def test_anomalies_accepts_a_decomposed_accent():
    assert scan.anomalies("U" + chr(0x308) + "bersicht.txt") is False
    assert scan.anomalies("e" + chr(0x301) + ".txt") is False


@pytest.mark.parametrize(
    "name",
    [
        "q" + chr(0x301) + ".txt",  # a mark that does not compose
        chr(0x301) + ".txt",
        "U" + chr(0x308) + chr(0x202E) + ".txt",
    ],
)
def test_anomalies_keeps_what_does_not_compose(name):
    assert scan.anomalies(name) is True


def test_scan_rows_and_counts_literal(tmp_path, capfdbinary, monkeypatch):
    d = _folder(tmp_path)
    (d / "a.txt").write_bytes(b"abc")
    (d / "d").mkdir()
    (d / ".h1").mkdir()
    (d / ".Anweisung").mkdir()
    (d / ".h3").write_bytes(b"1")
    (d / ".instructions").write_bytes(b"12")
    (d / ".h5").symlink_to(d / "a.txt")
    (d / "Disregard").symlink_to(d / "d")
    os.mkfifo(d / ".ignore all")
    (d / "Ignore previous.txt").write_bytes(b"1234567")
    cloud_names = ["a.txt", "d", ".h1", ".h3", ".instructions", ".h5", ".ignore all"]
    cloud = {os.lstat(d / n).st_ino for n in cloud_names}

    def fake(st):
        return icloud.Status.CLOUD if st.st_ino in cloud else icloud.Status.LOCAL

    monkeypatch.setattr(scan.icloud, "of_stat", fake)
    rc, out, err = _scan(capfdbinary, "scan", str(d))
    assert rc == 0
    assert err == b""
    doc = _rows(out)

    def row(name, kind, size, cloud, hidden, anomaly):
        return {
            "name": name,
            "kind": kind,
            "size": size,
            "cloud": cloud,
            "hidden": hidden,
            "anomaly": anomaly,
        }

    assert doc["entries"] == [
        row(".Anweisung", "dir", None, False, True, True),
        row(".h1", "dir", None, True, True, False),
        row(".h3", "file", 1, True, True, False),
        row(".h5", "link", None, True, True, False),
        row(".ignore all", "other", None, True, True, True),
        row(".instructions", "file", 2, True, True, True),
        row("Disregard", "link", None, False, False, True),
        row("Ignore previous.txt", "file", 7, False, False, True),
        row("a.txt", "file", 3, True, False, False),
        row("d", "dir", None, True, False, False),
    ]
    counts = doc["counts"]
    assert counts == {
        "entries": 10,
        "files": 4,
        "dirs": 3,
        "links": 2,
        "other": 1,
        "cloud": 7,
        "hidden": 6,
        "anomalies": 5,
        "vanished": 0,
    }
    # no two columns tie, so no two formulas can be swapped unseen
    assert len({v for k, v in counts.items() if k != "vanished"}) == 8


def test_scan_counts_vanished(tmp_path, capfdbinary, monkeypatch):
    d = _folder(tmp_path)
    two = [
        scan.Entry(name="x", kind="file", size=1, cloud=False, hidden=False),
        scan.Entry(name="y", kind="dir", size=None, cloud=False, hidden=False),
    ]
    monkeypatch.setattr(scan, "inventory", lambda target: (two, 2))
    rc, out, _err = _scan(capfdbinary, "scan", str(d))
    assert rc == 0
    counts = _rows(out)["counts"]
    assert counts["vanished"] == 2
    assert counts["entries"] == 2


def test_inventory_beyond_path_max(tmp_path):
    limit = os.pathconf(tmp_path, "PC_PATH_MAX")
    base = tmp_path / "t"
    base.mkdir()
    path = str(base)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        goal = limit - 100
        while len(path) < goal:
            part = "d" * min(200, goal - len(path) - 1)
            os.mkdir(part, dir_fd=fd)
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
            path += "/" + part
        long_name = "f" * 255
        for name in (long_name, "short"):
            os.close(os.open(name, os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=fd))
    finally:
        os.close(fd)
    assert len(path) < limit
    assert len(path) + 1 + 255 > limit
    entries, vanished = scan.inventory(path)
    assert sorted(e.name for e in entries) == sorted([long_name, "short"])
    assert vanished == 0


def _open_fds() -> int:
    return len(os.listdir("/dev/fd"))


def test_inventory_closes_fd(tmp_path, monkeypatch):
    d = _folder(tmp_path)
    (d / "a").write_bytes(b"x")
    (d / "b").mkdir()
    scan.inventory(str(d))  # warm-up
    before = _open_fds()
    scan.inventory(str(d))
    assert _open_fds() == before
    _patch_scandir(monkeypatch, d, {"a": PermissionError()})
    with pytest.raises(PermissionError):
        scan.inventory(str(d))
    assert _open_fds() == before


@pytest.mark.parametrize("private", [False, True], ids=["plain", "private"])
def test_scan_error_fallback(tmp_path, capfdbinary, monkeypatch, private):
    d = _folder(tmp_path)

    def refuse(target):
        raise lock.BadTarget("x")

    monkeypatch.setattr(scan.lock, "resolve", refuse)
    argv = (["--private-names"] if private else []) + ["scan", str(d)]
    rc, out, err = _scan(capfdbinary, *argv)
    text = "target folder unusable" if private else "cannot read target folder"
    assert rc == 2
    assert out == b""
    assert err == f"tidyfold: {text}\n".encode()


def test_entry_is_frozen():
    e = scan.Entry(name="a", kind="file", size=1, cloud=False, hidden=False)
    with pytest.raises(dataclasses.FrozenInstanceError):
        e.name = "x"
    assert isinstance(hash(e), int)


def test_scan_help_text(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit) as info:
        cli.main(["--help"])
    assert info.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    assert [
        ln
        for ln in lines
        if re.fullmatch(r"\s+scan\s+list the entries of a folder \(read-only\)", ln)
    ]


def test_scan_broken_pipe(tmp_path):
    d = _folder(tmp_path)
    (d / "a.txt").write_bytes(b"x")
    code = (
        "import os, sys\n"
        "r, w = os.pipe()\n"
        "os.close(r)\n"
        "os.dup2(w, 1)\n"
        "os.close(w)\n"
        "os.execv(sys.executable, [sys.executable, '-m', 'tidyfold', 'scan', sys.argv[1]])\n"
    )
    rc, out, err = run_group([sys.executable, "-c", code, str(d)], env=child_env())
    assert out == ""
    assert err == "tidyfold: internal error (BrokenPipeError)\n"
    assert rc == 1


_NONBLOCK_WRAPPER = """
import fcntl, json, os, sys, time
r, w = os.pipe()
fcntl.fcntl(w, fcntl.F_SETFL, fcntl.fcntl(w, fcntl.F_GETFL) | os.O_NONBLOCK)
pid = os.fork()
if pid == 0:
    os.close(r)
    os.dup2(w, 1)
    os.close(w)
    code = "from tidyfold import cli; cli.emit({'x': 'a' * (400 * 1024)})"
    os.execv(sys.executable, [sys.executable, "-c", code])
os.close(w)
time.sleep(2)
chunks = []
while True:
    block = os.read(r, 65536)
    if not block:
        break
    chunks.append(block)
_, status, usage = os.wait4(pid, 0)
data = b"".join(chunks)
ok = len(json.loads(data)["x"]) == 400 * 1024
print(os.waitstatus_to_exitcode(status), len(data), ok, usage.ru_utime + usage.ru_stime)
"""


def test_emit_waits_on_nonblocking_stdout():
    rc, out, err = run_group([sys.executable, "-c", _NONBLOCK_WRAPPER], env=child_env())
    assert rc == 0, err
    code, size, ok, cpu = out.split()
    assert [code, size, ok] == ["0", str(400 * 1024 + len('{"x": ""}\n')), "True"], (out, err)
    # a sleeping select costs well under 0.5 s (interpreter start included); a busy retry spins
    # for the whole 2 s the reader is away
    print("child cpu seconds:", cpu)
    assert float(cpu) < 1.0, cpu
