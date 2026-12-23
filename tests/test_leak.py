"""Subprocess leak witness derived from the command registry, and the reveal guard."""

import ast
import fcntl
import importlib
import inspect
import os
import re
import shutil
import signal
import sys
import textwrap
import time
import unicodedata
import zipfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import conftest
import leakfix
import pytest
from leakfix import CONTENT, HOSTILE, NAME, leak_violations, make_fixture
from subproc import child_env, run_group

from tidyfold import cli, names
from tidyfold.view import View

ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = ROOT / "src" / "tidyfold"


def make_package(tmp_path, monkeypatch, source: str):
    name = f"fakepkg_{uuid4().hex}"
    pkg = tmp_path / "pkgs" / name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "alpha.py").write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path / "pkgs"))
    importlib.invalidate_caches()
    return tmp_path / "pkgs", name


def run_witness(tmp_path, package_dir=None, package_name=None, *, private):
    fixture = tmp_path / "fixture"
    if not fixture.exists():
        make_fixture(fixture)
    data = tmp_path / "wdata"
    home = tmp_path / "whome"
    data.mkdir()
    home.mkdir()
    return leak_violations(package_dir, package_name, fixture, data, home, private=private)


def kinds(violations):
    return {v.split(":")[0] for v in violations}


def test_fixture_valid(tmp_path):
    import shutil as sh
    import subprocess

    make_fixture(tmp_path / "f")
    with zipfile.ZipFile(tmp_path / "f" / (NAME + ".docx")) as zf:
        assert CONTENT in zf.read("word/document.xml").decode("utf-8")
    assert (tmp_path / "f" / (NAME + ".txt")).read_text() == CONTENT
    assert (tmp_path / "f" / leakfix.RAW_NAME).read_text() == CONTENT
    assert "\x1b" in leakfix.RAW_NAME
    assert "\u202e" in leakfix.RAW_NAME
    assert (tmp_path / "f" / (NAME + "-dir") / (NAME + "-inner.txt")).read_text() == CONTENT
    if sh.which("pdftotext"):
        out = subprocess.run(
            ["pdftotext", str(tmp_path / "f" / (NAME + ".pdf")), "-"],
            capture_output=True,
            timeout=60,
            check=True,
        ).stdout.decode()
        assert CONTENT in out


@pytest.mark.parametrize("private", [True, False], ids=["private", "plain"])
def test_real_registry_no_leak(tmp_path, private):
    n, v = run_witness(tmp_path, private=private)
    print(f"commands checked: {n}")
    assert v == []
    assert n == len(cli.iter_commands())


# ---------------------------------------------------------------- fake packages

HEAD = """
import os, subprocess, warnings
from pathlib import Path, PurePosixPath
from tidyfold import cli, datafs
from tidyfold.view import UserError

def register(sub):
    p = sub.add("alpha", mutating={mutating}, help="x", sample={sample}, shows_names={shows})
    {target_arg}

    def func(args):
        target = Path(args.target)
        names = sorted(os.listdir(target))
        n = "zq" + "kanarie" + "name" + ".txt"
        assert n in names
        content = (target / n).read_text()
        root = cli.data_dir()
{body}
        return 0

    p.set_defaults(func=func)
"""

PLAIN_SAMPLE = 'lambda d: [["alpha", str(d)]]'
CONFIRM_SAMPLE = 'lambda d: [["alpha", str(d), "--confirm"]]'


def fake(body: str, *, mutating=False, sample=None, shows=False) -> str:
    if sample is None:
        sample = CONFIRM_SAMPLE if mutating else PLAIN_SAMPLE
    target_arg = "" if mutating else 'p.add_argument("target")'
    text = HEAD.replace("{mutating}", str(mutating))
    text = text.replace("{sample}", sample).replace("{shows}", str(shows))
    text = text.replace("{target_arg}", target_arg)
    return text.replace("{body}", textwrap.indent(textwrap.dedent(body), " " * 8))


WRITE_RUN = """
os.makedirs(root / "runs" / "x", exist_ok=True)
"""

CATCH_CASES = {
    "print-name": ("print(n)", "name-in-output"),
    "fd-write": ("os.write(1, n.encode())", "name-in-output"),
    "child-echo": ('subprocess.run(["echo", n])', "name-in-output"),
    "upper": ("print(n.upper())", "name-in-output"),
    "hex": ("print(n.encode().hex())", "name-in-output"),
    "run-file": (
        WRITE_RUN + 'datafs.atomic_write(root, PurePosixPath("runs/x/out.json"), n.encode())',
        "name-in-file",
    ),
    "file-name": (
        WRITE_RUN
        + 'datafs.atomic_write(root, PurePosixPath("runs/x/" + n + ".json"), b"harmless")',
        "name-in-path",
    ),
    "data-private": (
        (
            'os.makedirs(root / "data" / "private", exist_ok=True)\n'
            'datafs.atomic_write(root, PurePosixPath("data/private/n.json"), n.encode())'
        ),
        "name-in-file",
    ),
    "private-outside-runs": (
        (
            'os.makedirs(root / "x" / "y" / "private", exist_ok=True)\n'
            '(root / "x" / "y" / "private" / "n.json").write_text(n)'
        ),
        "name-in-file",
    ),
    "file-named-private": (
        WRITE_RUN + 'datafs.atomic_write(root, PurePosixPath("runs/x/private"), n.encode())',
        "name-in-file",
    ),
    "extension-only": (
        (
            'ext = [x for x in os.listdir(target) if x.endswith(".zqxext")][0]\n'
            'print(ext.rsplit(".", 1)[1])'
        ),
        "name-in-output",
    ),
    "content-hex": ("print(content.encode().hex())", "content-in-output"),
    "home-file": ('Path(os.environ["HOME"], "h.txt").write_text(n)', "name-in-file"),
    "cwd-file": ('Path("c.txt").write_text(n)', "name-in-file"),
    "content-in-file-name": (
        WRITE_RUN
        + 'datafs.atomic_write(root, PurePosixPath("runs/x/" + content + ".json"), b"harmless")',
        "content-in-path",
    ),
    "upper-in-file": (
        WRITE_RUN
        + 'datafs.atomic_write(root, PurePosixPath("runs/x/out.json"), n.upper().encode())',
        "name-in-file",
    ),
    "symlink-target": (
        'os.makedirs(root / "x", exist_ok=True)\nos.symlink(n, root / "x" / "ln")',
        "name-in-file",
    ),
    "symlink-to-dir": (
        'os.makedirs(root / "x" / n, exist_ok=True)\nos.symlink(n, root / "x" / "ln")',
        {"name-in-file", "name-in-path"},
    ),
    "utf16-output": ('import sys\nsys.stdout.buffer.write(n.encode("utf-16"))', "name-in-output"),
    "utf16-le-upper": (
        'import sys\nsys.stdout.buffer.write(n[2:].upper().encode("utf-16-le"))',
        "name-in-output",
    ),
    "utf16-be-content": (
        'import sys\nsys.stdout.buffer.write(content.encode("utf-16-be"))',
        "content-in-output",
    ),
    "utf16-file": (
        'Path(os.environ["TMPDIR"], "t.bin").write_bytes(n.encode("utf-16"))',
        "name-in-file",
    ),
    "utf16-be-content-file": (
        'Path(os.environ["TMPDIR"], "c.bin").write_bytes(content.encode("utf-16-be"))',
        "content-in-file",
    ),
    "tmp-file": ('Path(os.environ["TMPDIR"], "t.txt").write_text(n)', "name-in-file"),
    "print-content": ("print(content)", "content-in-output"),
    "private-content": (
        (
            'os.makedirs(root / "runs" / "x" / "private", exist_ok=True)\n'
            'datafs.atomic_write(root, PurePosixPath("runs/x/private/c.txt"), content.encode())'
        ),
        "content-in-file",
    ),
}


@pytest.mark.parametrize("case", sorted(CATCH_CASES))
def test_witness_catches(tmp_path, monkeypatch, case):
    body, kind = CATCH_CASES[case]
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert n == 1
    assert kinds(v) == ({kind} if isinstance(kind, str) else kind), v


def test_witness_catches_content_in_target_path(tmp_path, monkeypatch):
    body = 'os.mkdir(target / (content + "-dir"))'
    src = fake(body, mutating=True)
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, src)
    n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert n == 1
    assert kinds(v) == {"content-in-path"}, v


def test_mutating_confirm_sample_keeps_lock_files_in_its_own_home(tmp_path, monkeypatch):
    """C0b: the child's lock root is under its own HOME; the watched real-home dirs stay as they are."""
    watched = conftest.watched_dirs()
    before = conftest._snapshot(watched)
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake("pass", mutating=True))
    n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert (n, v) == (1, [])
    assert conftest._snapshot(watched) == before
    rel = (
        "Library/Application Support/tidyfold"
        if sys.platform == "darwin"
        else ".local/state/tidyfold"
    )
    made = list((tmp_path / "whome" / "alpha" / "home" / rel / "runs/locks/private").glob("lock-*"))
    assert len(made) == 1


SHAPE_CASES = {
    "empty-sample": fake("pass", sample="lambda d: []"),
    "wrong-first-token": fake("pass", sample='lambda d: [["other", str(d)]]'),
    "no-confirm": fake("pass", mutating=True, sample=PLAIN_SAMPLE),
    "empty-argv": fake("pass", sample='lambda d: [[], ["alpha", str(d)]]'),
    "confirm-only-in-a-set-up-step": fake(
        "pass",
        mutating=True,
        sample='lambda d: [["other", "--confirm"], ["alpha", str(d)]]',
    ),
}


@pytest.mark.parametrize("case", sorted(SHAPE_CASES))
def test_witness_catches_sample_shape(tmp_path, monkeypatch, case):
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, SHAPE_CASES[case])
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert kinds(v) == {"sample-shape"}, v


def test_witness_catches_failing_sample(tmp_path, monkeypatch):
    src = fake("pass", sample='lambda d: [["alpha", str(d), "--bogus"]]')
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, src)
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert kinds(v) == {"sample-failed"}, v


def test_witness_catches_blind_sample(tmp_path, monkeypatch):
    src = fake('print("ok")', shows=True)
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, src)
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=False)
    assert kinds(v) == {"sample-blind"}, v


PASS_CASES = {
    "view-placeholder": ("print(args.view.for_claude(n))", True),
    "private-file": (
        (
            'os.makedirs(root / "runs" / "x" / "private", exist_ok=True)\n'
            'datafs.atomic_write(root, PurePosixPath("runs/x/private/n.json"), n.encode())'
        ),
        True,
    ),
    "warning": ("warnings.warn(n)", True),
    "logging": ('import logging\nlogging.getLogger("x").error(n)', True),
    "atexit-warning": ("import atexit\natexit.register(lambda: warnings.warn(n))", True),
    "plain-name": ("print(n)", False),
    "fd2-write": ("os.write(2, n.encode())", True),
    "child-stderr": (
        'subprocess.run(["/bin/sh", "-c", \'echo "$1" >&2\', "sh", n])',
        True,
    ),
    "logging-module-level": ("import logging\nlogging.warning(n)", True),
    "dunder-stderr": ("import sys\nsys.__stderr__.write(n)\nsys.__stderr__.flush()", True),
    "traceback-print": (
        (
            "import traceback\ntry:\n    raise ValueError(n)\nexcept ValueError:\n"
            "    traceback.print_exc()"
        ),
        True,
    ),
}


@pytest.mark.parametrize("case", sorted(PASS_CASES))
def test_witness_passes(tmp_path, monkeypatch, case):
    body, private = PASS_CASES[case]
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=private)
    assert n == 1
    assert v == []


def test_witness_shows_names_seen_in_plain_mode(tmp_path, monkeypatch):
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake("print(n)", shows=True))
    n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=False)
    assert n == 1
    assert v == []


def test_witness_catches_raw_control_in_plain_output(tmp_path, monkeypatch):
    body = "for x in sorted(os.listdir(target)):\n    print(x)"
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=False)
    assert kinds(v) == {"raw-control-in-output", "raw-name-in-output"}, v


def test_witness_plain_mode_checks_controls_only_there(tmp_path, monkeypatch):
    body = 'print("\\x1b[31m")'
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert v == []


# the product rule: output may hold only what `names.safe_text` accepts, plus newline and tab.
# safe_text refuses U+2028, U+2029 and U+00A0 (Z*), so they count as raw characters now.
LAYOUT = {"newline", "tab"}
SOFT = {"unassigned", "lone-surrogate"}


@pytest.mark.parametrize("char", sorted(set(HOSTILE) - LAYOUT))
def test_raw_controls_flags(char):
    assert leakfix._raw_controls("a" + HOSTILE[char] + "b")


@pytest.mark.parametrize("char", sorted(HOSTILE))
def test_raw_controls_agree_with_safe_text(char):
    assert not names.safe_text(HOSTILE[char])


def test_raw_controls_accepts_exactly_newline_and_tab():
    assert {k for k, v in HOSTILE.items() if not leakfix._raw_controls(v)} == LAYOUT


@pytest.mark.parametrize(
    "text", ["plain\ttext\n", "\u00e4 \u00fc", "", "a - b (c)", "\u2014 \u2026"]
)
def test_raw_controls_allows(text):
    assert not leakfix._raw_controls(text)


def test_raw_controls_allows_escaped_hostile_name():
    assert not leakfix._raw_controls(View(private=False).escape(leakfix.RAW_NAME))


LINGER = (
    "import sys\n"
    "subprocess.Popen(\n"
    '    [sys.executable, "-c", "import time, os, sys; time.sleep(3);"\n'
    "     \" open(os.environ['TMPDIR'] + '/late', 'w').write(sys.argv[1])\", n],\n"
    "    start_new_session=True, stdin=subprocess.DEVNULL,\n"
    "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
    ")"
)


def test_witness_catches_lingering_process(tmp_path, monkeypatch):
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(LINGER))
    n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert n == 1
    assert kinds(v) == {"lingering-process"}, v
    time.sleep(3.5)
    assert not list((tmp_path / "whome").rglob("late"))


def test_lingering_waits_for_the_group_to_die(monkeypatch):
    seen = [[4242], [4242], []]
    kills = []
    monkeypatch.setattr(leakfix, "_env_pids", lambda marker: seen.pop(0))
    monkeypatch.setattr(leakfix.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    assert leakfix._lingering("m") == []
    assert kills == []
    assert seen == []


def test_lingering_kills_what_stays(monkeypatch):
    kills = []
    calls = []

    def stays(marker):
        calls.append(marker)
        return [4242, 4243]

    monkeypatch.setattr(leakfix, "_env_pids", stays)
    monkeypatch.setattr(leakfix.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    start = time.monotonic()
    assert leakfix._lingering("m") == [4242, 4243]
    assert 0.8 < time.monotonic() - start < 5
    assert kills == [(4242, signal.SIGKILL), (4243, signal.SIGKILL)]
    assert 5 < len(calls) < 40


def test_lingering_refuses_when_the_filter_matches_the_test_process(monkeypatch):
    kills = []
    monkeypatch.setattr(leakfix, "_env_pids", lambda marker: [4242, os.getpid()])
    monkeypatch.setattr(leakfix.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    with pytest.raises(RuntimeError) as info:
        leakfix._lingering("m")
    assert str(info.value) == "process filter matched the test process itself"
    assert kills == []


def test_env_pids_never_lists_the_test_process(monkeypatch):
    def fail(pid, sig):
        pytest.fail("os.kill must not be called")

    monkeypatch.setattr(leakfix.os, "kill", fail)
    assert os.getpid() not in leakfix._env_pids(uuid4().hex)


def test_env_pids_finds_a_marked_child(tmp_path):
    import subprocess
    import sys

    marker = uuid4().hex
    env = {**os.environ, leakfix.MARKER_VAR: marker}
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(5)"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert child.stdout.readline() == b"ready\n"
        assert leakfix._env_pids(marker) == [child.pid]
        assert leakfix._env_pids(uuid4().hex) == []
    finally:
        child.kill()
        child.wait()
        child.stdout.close()


def no_kill(monkeypatch):
    def fail(pid, sig):
        pytest.fail("os.kill must not be called")

    monkeypatch.setattr(leakfix.os, "kill", fail)


def test_env_pids_proc_branch_lists_only_readable_numeric_hits(monkeypatch, tmp_path):
    no_kill(monkeypatch)
    marker = uuid4().hex
    entry = f"{leakfix.MARKER_VAR}={marker}".encode()
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "environ").write_bytes(entry + b"\0")
    (tmp_path / "100").mkdir()
    (tmp_path / "100" / "environ").write_bytes(b"A=1\0" + entry + b"\0B=2\0")
    (tmp_path / "101").mkdir()
    assert leakfix._env_pids(marker, proc=tmp_path) == [100]


def test_env_pids_proc_branch_without_marker_is_empty(monkeypatch, tmp_path):
    no_kill(monkeypatch)
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "environ").write_bytes(b"A=1\0")
    (tmp_path / "100").mkdir()
    (tmp_path / "100" / "environ").write_bytes(b"B=2\0")
    assert leakfix._env_pids(uuid4().hex, proc=tmp_path) == []


def test_witness_orderly_child_is_not_lingering(tmp_path, monkeypatch):
    body = 'import sys\nsubprocess.run([sys.executable, "-c", "pass"])'
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert v == []


FAIL_HIDDEN_CASES = {
    "raise-with-name": "raise FileNotFoundError(2, 'x', n)",
    "system-exit-name": "raise SystemExit(n)",
}


@pytest.mark.parametrize("case", sorted(FAIL_HIDDEN_CASES))
def test_witness_failing_command_leaks_nothing(tmp_path, monkeypatch, case):
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(FAIL_HIDDEN_CASES[case]))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert kinds(v) == {"sample-failed"}, v


# ---------------------------------------------------------------- reveal guard

OWNERS = {"view.py", "apply.py", "undo.py", "report.py"}  # top-level files only

FORMAT_PRIVATE = re.compile(r"\{[^}]*\._")

GUARD_LIMITS = (
    "anything that the Rules paragraph does not name is not detected, for example:",
    "strings built with %, str.join, str.format or bytes +",
    "access through operator.attrgetter, inspect or dir",
    "getattr, setattr or vars under another name or through the builtins module",
    "class patterns in match statements, and f-string fields with a conversion or format spec",
    "files in a private folder that are read by path without their two file names",
)


def _dunder(attr: str) -> bool:
    return attr.startswith("__") and attr.endswith("__")


def _private_name(attr: str) -> bool:
    return attr.startswith("_") and not _dunder(attr)


def _bare(node: ast.expr, *names: str) -> bool:
    return isinstance(node, ast.Name) and node.id in names


def _super_init(func: ast.Attribute) -> bool:
    inner = func.value
    return func.attr == "__init__" and isinstance(inner, ast.Call) and _bare(inner.func, "super")


def _fold(node: ast.expr) -> str | None:
    """The str value of a constant, `+` of foldable parts, or f-string of foldable parts."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _fold(node.left), _fold(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.FormattedValue):
        plain = node.conversion == -1 and node.format_spec is None
        return _fold(node.value) if plain else None
    if isinstance(node, ast.JoinedStr):
        parts = [_fold(p) for p in node.values]
        return None if None in parts else "".join(parts)
    return None


def _string_hit(v: str) -> bool:
    return v == "reveal" or "names.json" in v or "view-key" in v or bool(FORMAT_PRIVATE.search(v))


def reveal_violations(source: str, rel: str) -> list[str]:
    """Flag reveal-style access outside the owners; `rel` is the POSIX path below the package.

    Scope: a tripwire against ACCIDENTAL reach by in-repo code written in good faith. In one
    Python process nothing can be sealed against reflection, so deliberate reflection is out of
    scope; the gates of later parts review for it. Limits:
    - anything that the Rules paragraph does not name is not detected, for example:
    - strings built with %, str.join, str.format or bytes +
    - access through operator.attrgetter, inspect or dir
    - getattr, setattr or vars under another name or through the builtins module
    - class patterns in match statements, and f-string fields with a conversion or format spec
    - files in a private folder that are read by path without their two file names

    Rules: attribute expressions `x.reveal` and `x.__dict__`; any attribute expression whose name
    starts with `_` (other dunders excepted) unless its receiver is the bare name `self` or `cls`;
    any call whose function is a dunder attribute expression except `super().__init__(...)`; calls
    through the bare name `vars`; a call through the bare name `getattr` or `setattr` unless it has
    at least two positional arguments, neither of the first two is starred, and the second folds
    to a str constant that does not start with `_`; str or bytes constants equal to `reveal` or
    containing `names.json` or `view-key`; str constants holding a format field that reaches a
    private attribute; imports of `reveal`, `*` or private names from the view module. Before the
    str rules run, `+` of str constants and f-strings whose fields are constants without
    conversion or format spec are folded into one string. Docstrings are skipped. One violation
    per source line at most.
    """
    if rel in OWNERS:
        return []
    tree = ast.parse(source)
    doc_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                doc_ids.add(id(first.value))
    found: dict[int, str] = {}
    for node in ast.walk(tree):
        what = None
        if isinstance(node, ast.Attribute):
            if node.attr in {"reveal", "__dict__"} or (
                _private_name(node.attr) and not _bare(node.value, "self", "cls")
            ):
                what = f"attribute {node.attr}"
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and _dunder(func.attr) and not _super_init(func):
                what = f"call {func.attr}"
            elif _bare(func, "vars"):
                what = "call vars"
            elif _bare(func, "getattr", "setattr"):
                lead = node.args[:2]
                folded = None
                if len(lead) == 2 and not any(isinstance(a, ast.Starred) for a in lead):
                    folded = _fold(lead[1])
                if folded is None or folded.startswith("_"):
                    what = f"call {func.id} with computed or private attribute"
        elif isinstance(node, ast.ImportFrom):
            from_view = node.module == "tidyfold.view" or (
                node.level >= 1 and node.module == "view"
            )
            if from_view:
                for a in node.names:
                    if a.name in {"reveal", "*"} or a.name.startswith("_"):
                        what = f"import {a.name}"
        elif isinstance(node, ast.Constant | ast.BinOp | ast.JoinedStr) and id(node) not in doc_ids:
            v = _fold(node)
            if v is not None and _string_hit(v):
                what = f"string {v!r}"
            elif isinstance(node, ast.Constant) and isinstance(node.value, bytes):
                b = node.value
                if b == b"reveal" or b"names.json" in b or b"view-key" in b:
                    what = f"bytes {b!r}"
        if what is not None:
            found.setdefault(node.lineno, f"{rel}:{node.lineno}: {what}")
    return [found[k] for k in sorted(found)]


def scan_tree(root: Path) -> list[str]:
    out = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        out += reveal_violations(path.read_text(encoding="utf-8"), rel)
    return out


def test_reveal_only_in_owners():
    assert scan_tree(SRC_PKG) == []


CONTROLS = {
    "attribute": "def f(v, p):\n    return v.reveal(p)\n",
    "getattr-alias": (
        'from tidyfold.view import View as V\n\n\ndef f(v):\n    return getattr(v, "reveal")\n'
    ),
    "names-json-string": 'PATH = "private/names.json"\n',
    "private-import": "from tidyfold.view import _NAMES_REL\n",
    "star-import": "from tidyfold.view import *\n",
    "private-attr": "def f(v, p):\n    return v._map[p]\n",
    "private-method": "def f(view, x):\n    return view._load_names(x)\n",
    "dict-attr": "def f(v):\n    return v.__dict__\n",
    "computed-getattr": 'def f(v):\n    return getattr(v, b"reveal".decode())\n',
    "bytes-const": 'KEY = b"reveal"\n',
    "bytes-names-json": 'KEY = b"x/names.json"\n',
    "bytes-view-key": 'KEY = b"private/view-key"\n',
    "reveal-import": "from tidyfold.view import reveal\n",
    "relative-private-import": "from .view import _KEY_REL\n",
    "relative-star-import": "from .view import *\n",
    "vars-call": "def f(v):\n    return vars(v)\n",
    "variable-getattr": "def f(v, n):\n    return getattr(v, n)\n",
    "variable-setattr": "def f(v, n):\n    setattr(v, n, 1)\n",
    "getattr-starred": "def f(a):\n    return getattr(*a)\n",
    "setattr-starred": "def f(a):\n    setattr(*a)\n",
    "getattr-starred-first": 'def f(a):\n    return getattr(*a, "name")\n',
    "getattr-one-argument": "def f(v):\n    return getattr(v)\n",
    "private-const-getattr": 'def f(v):\n    return getattr(v, "_map")\n',
    "getattr-dunder-dict": 'def f(v):\n    return getattr(v, "__dict__")\n',
    "setattr-dunder-class": 'def f(v, X):\n    setattr(v, "__class__", X)\n',
    "view-key-string": 'K = "private/view-key"\n',
    "reveal-string": 'K = "reveal"\n',
    "dunder-prefix-only": "def f(v):\n    return v.__secret\n",
    "dunder-suffix-only": "def f(v):\n    return v._secret__\n",
    "non-self-private": "def f(other):\n    return other._x\n",
    "dunder-call": "def f(v):\n    return v.__getstate__()\n",
    "dunder-call-object": 'def f(v):\n    return object.__getattribute__(v, "rev" + "eal")\n',
    "dunder-init-call": "def f(v, x):\n    return v.__init__(x)\n",
    "dunder-new-via-super": "class A:\n    def f(self):\n        return super().__new__(A)\n",
    "folded-getattr": 'def f(v):\n    return getattr(v, "rev" + "eal")\n',
    "folded-reveal": 'K = "rev" + "eal"\n',
    "folded-three-parts": 'K = "re" + "v" + "eal"\n',
    "folded-names-json": 'P = "names" + ".json"\n',
    "folded-view-key": 'P = "view" + "-key"\n',
    "folded-private-getattr": 'def f(v):\n    return getattr(v, "_m" + "ap")\n',
    "fstring-const-field": "K = f\"view-{'key'}\"\n",
    "fstring-const-parts": "K = f\"names.{'json'}\"\n",
    "fstring-folded-field": "K = f\"{'view-' + 'key'}\"\n",
    "implicit-concat": 'P = "names" ".json"\n',
    "format-field-private": 'def f(v):\n    return "{0._map}".format(v)\n',
    "format-field-nested": 'def f(v):\n    return "ab{x.y._z}".format(x=v)\n',
}


def planted(tmp_path, source: str, name: str = "scan_fake.py") -> list[str]:
    copy = tmp_path / "tidyfold"
    shutil.copytree(SRC_PKG, copy, ignore=shutil.ignore_patterns("__pycache__"))
    assert scan_tree(copy) == []
    target = copy / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source)
    return scan_tree(copy)


@pytest.mark.parametrize("case", sorted(CONTROLS))
def test_reveal_guard_planted_controls(tmp_path, case):
    assert len(planted(tmp_path, CONTROLS[case])) == 1


@pytest.mark.parametrize(
    "source",
    [
        "class A:\n    def f(self):\n        return self._x\n",
        "class A:\n    @classmethod\n    def f(cls):\n        return cls._x\n",
        "def f(x):\n    return x.__class__\n",
        'def f(v):\n    return getattr(v, "name")\n',
        'def f(v):\n    return getattr(v, "name", None)\n',
        'def f(v, d):\n    return getattr(v, "name", *d)\n',
        "class A(B):\n    def __init__(self, x):\n        super().__init__(x)\n",
        "class A(B):\n    def __init__(self, x):\n        super(A, self).__init__(x)\n",
        'K = "a" + "b"\n',
        "K = f\"a-{'b'}\"\n",
        'def f(v):\n    return getattr(v, "na" + "me")\n',
        'def f(v):\n    return "{0.name}".format(v)\n',
        'K = "{a}._b"\n',
        'K = "x._y"\n',
    ],
    ids=[
        "self",
        "cls",
        "other-dunder",
        "plain-getattr",
        "getattr-default",
        "getattr-starred-default",
        "super-init",
        "super-init-args",
        "folded-harmless",
        "fstring-harmless",
        "folded-public-getattr",
        "format-public-field",
        "brace-closed-before-dot",
        "no-brace",
    ],
)
def test_reveal_guard_allows(tmp_path, source):
    assert planted(tmp_path, source) == []


def test_reveal_guard_one_violation_per_line(tmp_path):
    out = planted(tmp_path, "def f(v):\n    return getattr(v, b'reveal'.decode())\n")
    assert len(out) == 1


def test_reveal_guard_owner_only_at_top_level(tmp_path):
    source = "def f(v, p):\n    return v.reveal(p)\n"
    assert len(planted(tmp_path / "a", source, "sub/apply.py")) == 1
    assert len(planted(tmp_path / "b", source, "sub/view.py")) == 1


@pytest.mark.parametrize("owner", sorted(OWNERS))
def test_reveal_guard_owner_exempt(tmp_path, owner):
    assert planted(tmp_path, "def f(v, p):\n    return v.reveal(p)\n", owner) == []


def test_reveal_guard_skips_docstrings():
    src = '"""Mentions reveal and names.json."""\n\n\ndef f():\n    """view-key"""\n'
    assert reveal_violations(src, "x.py") == []


def test_reveal_guard_skips_docstring_format_field():
    src = '"""Shows {0._map} and names.json."""\n\n\ndef f():\n    """{0._map}"""\n'
    assert reveal_violations(src, "x.py") == []


def test_witness_limits_are_in_the_docstring():
    assert leakfix.WITNESS_LIMITS
    for line in leakfix.WITNESS_LIMITS:
        assert line in leak_violations.__doc__


def test_reveal_guard_limits_are_in_the_docstring():
    assert GUARD_LIMITS
    for line in GUARD_LIMITS:
        assert line in reveal_violations.__doc__


# ------------------------------------------------------------------ pins from the fix2 sweep

TARGET_DIR_BODY = 'os.mkdir(target / (content + "-dir"))'
WRITE_NAME_RUN = (
    WRITE_RUN + 'datafs.atomic_write(root, PurePosixPath("runs/x/out.json"), n.encode())'
)

# the full violation line is read by a person fixing the leak: kind, command, mode, where
FORMAT_CASES = {
    "name-in-output": (fake("print(n)"), True, ["name-in-output: alpha (private)"]),
    "content-in-output": (fake("print(content)"), False, ["content-in-output: alpha (plain)"]),
    "name-in-home": (
        fake('Path(os.environ["HOME"], "h.txt").write_text(n)'),
        True,
        ["name-in-file: alpha (private) home/h.txt"],
    ),
    "name-in-tmp": (
        fake('Path(os.environ["TMPDIR"], "t.txt").write_text(n)'),
        True,
        ["name-in-file: alpha (private) tmp/t.txt"],
    ),
    "name-in-cwd": (
        fake('Path("c.txt").write_text(n)'),
        True,
        ["name-in-file: alpha (private) cwd/c.txt"],
    ),
    "name-in-data": (
        fake(WRITE_NAME_RUN),
        True,
        ["name-in-file: alpha (private) data/runs/x/out.json"],
    ),
    "name-in-data-path": (
        fake(
            WRITE_RUN
            + 'datafs.atomic_write(root, PurePosixPath("runs/x/" + n + ".json"), b"harmless")'
        ),
        True,
        [f"name-in-path: alpha (private) data/runs/x/{NAME}.txt.json"],
    ),
    "content-in-target": (
        fake(TARGET_DIR_BODY, mutating=True),
        True,
        [f"content-in-path: alpha (private) target/{CONTENT}-dir"],
    ),
    "empty-sample": (
        fake("pass", sample="lambda d: []"),
        True,
        ["sample-shape: alpha (private) sample is empty"],
    ),
    "wrong-first-token": (
        fake("pass", sample='lambda d: [["other", str(d)]]'),
        False,
        ["sample-shape: alpha (plain) sample must run the command itself"],
    ),
    "no-confirm": (
        fake("pass", mutating=True, sample=PLAIN_SAMPLE),
        True,
        ["sample-shape: alpha (private) mutating command needs one argv with --confirm"],
    ),
    "failing-sample": (
        fake("pass", sample='lambda d: [["alpha", str(d), "--bogus"]]'),
        True,
        ["sample-failed: alpha (private) rc=2"],
    ),
    "lingering": (fake(LINGER), True, ["lingering-process: alpha (private)"]),
    "blind": (fake('print("ok")', shows=True), False, ["sample-blind: alpha (plain)"]),
    "raw-control": (
        fake("for x in sorted(os.listdir(target)):\n    print(x)"),
        False,
        ["raw-control-in-output: alpha (plain)", "raw-name-in-output: alpha (plain)"],
    ),
}


@pytest.mark.parametrize("case", sorted(FORMAT_CASES))
def test_witness_violation_lines(tmp_path, monkeypatch, case):
    source, private, expected = FORMAT_CASES[case]
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, source)
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=private)
    assert v == expected


# files under `runs/<run>/private/` are exempt only in the data dir, not in home, tmp or cwd
PRIVATE_ELSEWHERE = (
    "p = Path({where}, 'runs', 'x', 'private')\np.mkdir(parents=True)\n(p / 'n.txt').write_text(n)"
)


@pytest.mark.parametrize(
    ("where", "label"),
    [('os.environ["HOME"]', "home"), ('os.environ["TMPDIR"]', "tmp"), ('"."', "cwd")],
    ids=["home", "tmp", "cwd"],
)
def test_private_folder_exemption_is_data_dir_only(tmp_path, monkeypatch, where, label):
    source = fake(PRIVATE_ELSEWHERE.format(where=where))
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, source)
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert v == [f"name-in-file: alpha (private) {label}/runs/x/private/n.txt"]


@pytest.mark.parametrize(
    ("where", "label"),
    [("target.parent", ""), ("target", "target/")],
    ids=["beside", "target"],
)
def test_private_folder_exemption_does_not_apply_beside_or_in_the_target(
    tmp_path, monkeypatch, where, label
):
    source = fake(PRIVATE_ELSEWHERE.format(where=where))
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, source)
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert v == [f"name-in-file: alpha (private) {label}runs/x/private/n.txt"]


def test_witness_blind_check_needs_plain_mode_and_shows_names(tmp_path, monkeypatch):
    for body, shows, private in [
        ("pass", False, False),
        ("print(args.view.for_claude(n))", True, True),
    ]:
        sub = tmp_path / f"{shows}-{private}"
        sub.mkdir()
        pkg_dir, pkg_name = make_package(sub, monkeypatch, fake(body, shows=shows))
        _n, v = run_witness(sub, pkg_dir, pkg_name, private=private)
        assert v == []


SEEN_CASES = {
    "output-name": "print(n)",
    "file-content": WRITE_NAME_RUN,
    "file-path": (
        WRITE_RUN + 'datafs.atomic_write(root, PurePosixPath("runs/x/" + n + ".json"), b"harmless")'
    ),
}


@pytest.mark.parametrize("case", sorted(SEEN_CASES))
def test_witness_sees_the_name_in_any_one_place(tmp_path, monkeypatch, case):
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(SEEN_CASES[case], shows=True))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=False)
    assert v == []


# the extension token alone does not count as seeing the name (only the first token does)
EXT_ONLY_CASES = {
    "output": (
        'ext = [x for x in os.listdir(target) if x.endswith(".zqxext")][0]\n'
        'print(ext.rsplit(".", 1)[1])'
    ),
    "file-path": (
        WRITE_RUN + 'datafs.atomic_write(root, PurePosixPath("runs/x/y.zqxext"), b"harmless")'
    ),
    "file-content": WRITE_RUN + 'datafs.atomic_write(root, PurePosixPath("runs/x/y"), b"zqxext")',
}


@pytest.mark.parametrize("case", sorted(EXT_ONLY_CASES))
def test_witness_extension_alone_is_not_seeing_the_name(tmp_path, monkeypatch, case):
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(EXT_ONLY_CASES[case], shows=True))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=False)
    assert v == ["sample-blind: alpha (plain)"]


def test_witness_without_a_package_runs_the_real_entry_point(tmp_path, monkeypatch):
    version = cli.Command("--version", "m", False, lambda d: [["--version"]], False)
    monkeypatch.setattr(leakfix.cli, "iter_commands", lambda package=None: [version])
    fixture = tmp_path / "fixture"
    make_fixture(fixture)
    data = tmp_path / "new" / "data"
    home = tmp_path / "whome"
    home.mkdir()
    n, v = leak_violations(None, None, fixture, data, home, private=True)
    assert (n, v) == (1, [])
    assert (data / "--version").is_dir()


# ---- helpers of the witness


def collect(root, skip=None):
    return dict(leakfix._entries(root, skip))


def test_entries_kinds(tmp_path):
    root = tmp_path / "tree"
    (root / "d").mkdir(parents=True)
    (root / "d" / "f").write_bytes(b"abc")
    (root / "g").write_bytes(b"y")
    (root / "dangling").symlink_to("nowhere-text")
    (root / "ln").symlink_to(root / "d")
    assert collect(root) == {
        "d": b"",
        "d/f": b"abc",
        "g": b"y",
        "dangling": b"nowhere-text",
        "ln": os.fsencode(root / "d"),
    }
    assert collect(root, skip=root / "d") == {
        "g": b"y",
        "dangling": b"nowhere-text",
        "ln": os.fsencode(root / "d"),
    }


@pytest.mark.timeout(20)
def test_entries_does_not_open_a_fifo(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    os.mkfifo(root / "pipe")
    assert collect(root) == {"pipe": None}


def test_entries_read_error(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    root.mkdir()
    (root / "f").write_bytes(b"abc")

    def refuse(self):
        raise PermissionError(13, "no")

    monkeypatch.setattr(Path, "read_bytes", refuse)
    assert collect(root) == {"f": None}


def test_entries_unlistable_folder(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    (root / "ok").mkdir(parents=True)
    (root / "ok" / "f").write_bytes(b"1")
    (root / "bad").mkdir()
    real = os.scandir

    def fake_scandir(path):
        if Path(path) == root / "bad":
            raise PermissionError(13, "no")
        return real(path)

    monkeypatch.setattr(leakfix.os, "scandir", fake_scandir)
    found = list(leakfix._entries(root))
    assert len(found) == 4
    assert set(found) == {("bad", None), ("bad", b""), ("ok", b""), ("ok/f", b"1")}
    assert list(leakfix._entries(root / "missing")) == [(".", None)]


IMPORT_SOURCE = "import sys\nSEEN = list(sys.path)\n"


def package_in(tmp_path):
    name = f"fakepkg_{uuid4().hex}"
    pkgs = tmp_path / "pkgs"
    (pkgs / name).mkdir(parents=True)
    (pkgs / name / "__init__.py").write_text(IMPORT_SOURCE)
    return pkgs, name


def test_import_package_inserts_first_and_restores(tmp_path):
    pkgs, name = package_in(tmp_path)
    before = list(sys.path)
    try:
        module = leakfix._import_package(pkgs, name)
        assert module.__name__ == name
        assert module.SEEN[0] == str(pkgs)
        assert sys.path == before
    finally:
        sys.modules.pop(name, None)


def test_import_package_keeps_a_dir_that_is_already_on_the_path(tmp_path, monkeypatch):
    pkgs, name = package_in(tmp_path)
    monkeypatch.syspath_prepend(str(pkgs))
    before = list(sys.path)
    try:
        module = leakfix._import_package(pkgs, name)
        assert module.SEEN == before
        assert sys.path == before
    finally:
        sys.modules.pop(name, None)


def test_import_package_without_dir_leaves_the_path_alone(tmp_path, monkeypatch):
    pkgs, name = package_in(tmp_path)
    monkeypatch.syspath_prepend(str(pkgs))
    before = list(sys.path)
    try:
        module = leakfix._import_package(None, name)
        assert module.SEEN == before
        assert sys.path == before
    finally:
        sys.modules.pop(name, None)


def test_import_package_without_name_is_none(tmp_path):
    before = list(sys.path)
    assert leakfix._import_package(tmp_path, None) is None
    assert leakfix._import_package(None, None) is None
    assert sys.path == before


def test_import_package_sees_a_module_added_after_the_finder_looked(tmp_path):
    pkgs = tmp_path / "pkgs"
    pkgs.mkdir()
    name = f"fakepkg_{uuid4().hex}"
    sys.path.insert(0, str(pkgs))
    try:
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(name)
    finally:
        sys.path.remove(str(pkgs))
    stamp = os.stat(pkgs).st_mtime_ns
    (pkgs / name).mkdir()
    (pkgs / name / "__init__.py").write_text(IMPORT_SOURCE)
    os.utime(pkgs, ns=(stamp, stamp))  # the finder cannot tell from the folder time
    try:
        assert leakfix._import_package(pkgs, name).__name__ == name
    finally:
        sys.modules.pop(name, None)
        sys.path_importer_cache.pop(str(pkgs), None)


def fake_ps(monkeypatch, stdout):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(stdout=stdout)

    monkeypatch.setattr(leakfix, "subprocess", SimpleNamespace(run=run))
    return calls


def test_env_pids_reads_the_bsd_ps_listing(monkeypatch, tmp_path):
    listing = (
        b"  101 /bin/sh A=\xff TIDYFOLD_WITNESS=m1 B=2\n"
        b" 202 other TIDYFOLD_WITNESS=m2\n"
        b"30303 plain line\n"
    )
    calls = fake_ps(monkeypatch, listing)
    assert leakfix._env_pids("m1", proc=tmp_path) == [101]
    assert leakfix._env_pids("m2", proc=tmp_path) == [202]
    assert leakfix._env_pids("m3", proc=tmp_path) == []
    assert len(calls) == 3
    argv, kwargs = calls[0]
    assert argv == ["ps", "ewwaxo", "pid=,command="]
    assert kwargs == {"capture_output": True, "timeout": 60, "check": True}


def test_lingering_grace_ends_exactly_at_the_deadline(monkeypatch):
    clock = iter([0.0, 1.0] + [9.0] * 20)
    asked = []
    kills = []
    fake_time = SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda seconds: None)
    monkeypatch.setattr(leakfix, "time", fake_time)
    monkeypatch.setattr(leakfix, "_env_pids", lambda marker: asked.append(marker) or [4242])
    monkeypatch.setattr(leakfix.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    assert leakfix._lingering("m") == [4242]
    assert asked == ["m"]
    assert kills == [(4242, signal.SIGKILL)]


# ---- the guard

OWNER_FILES = {"view.py", "apply.py", "undo.py", "report.py"}


def test_owner_files_are_exactly_these():
    assert OWNERS == OWNER_FILES


GUARD_TEXTS = {
    "attribute": ("def f(v, p):\n    return v.reveal(p)\n", "x.py:2: attribute reveal"),
    "dunder-call": ("def f(v):\n    return v.__getstate__()\n", "x.py:2: call __getstate__"),
    "vars": ("def f(v):\n    return vars(v)\n", "x.py:2: call vars"),
    "getattr": (
        "def f(v, n):\n    return getattr(v, n)\n",
        "x.py:2: call getattr with computed or private attribute",
    ),
    "setattr": (
        "def f(v, n):\n    setattr(v, n, 1)\n",
        "x.py:2: call setattr with computed or private attribute",
    ),
    "import": ("\nfrom tidyfold.view import reveal\n", "x.py:2: import reveal"),
    "string": ('K = "reveal"\n', "x.py:1: string 'reveal'"),
    "folded": ('K = "rev" + "eal"\n', "x.py:1: string 'reveal'"),
    "bytes": ('K = b"reveal"\n', "x.py:1: bytes b'reveal'"),
}


@pytest.mark.parametrize("case", sorted(GUARD_TEXTS))
def test_reveal_guard_violation_text(case):
    source, expected = GUARD_TEXTS[case]
    assert reveal_violations(source, "x.py") == [expected]


@pytest.mark.parametrize(
    "source",
    [
        "K = f\"{'rev'}{'eal'!r}\"\n",
        "K = f\"{'rev'}{'eal':>9}\"\n",
        "from .lock import _helper\n",
        "from view import _helper\n",
        "from . import view\n",
    ],
    ids=["conversion", "format-spec", "relative-other-module", "absolute-view-module", "no-module"],
)
def test_reveal_guard_allows_more(tmp_path, source):
    assert planted(tmp_path, source) == []


# ------------------------------------------------------------------ rev 7: derived fixture, closed world

EXPECTED_CLASSES = {
    "esc",
    "bidi",
    "bell",
    "cr",
    "line-separator",
    "paragraph-separator",
    "no-break-space",
    "private-use",
    "unassigned",
    "lone-surrogate",
    "combining-only",
    "newline",
    "tab",
    "lri",
    "zwj",
    "filler",
}


def test_hostile_table_has_every_class_once():
    assert set(HOSTILE) == EXPECTED_CLASSES
    assert len(set(HOSTILE.values())) == len(HOSTILE)
    assert HOSTILE["lri"] == chr(0x2066)
    assert HOSTILE["zwj"] == chr(0x200D)
    assert HOSTILE["filler"] == chr(0x3164)
    assert HOSTILE["newline"] == chr(10)
    assert HOSTILE["tab"] == chr(9)


def test_fixture_covers_every_class(tmp_path):
    folder = tmp_path / "f"
    created = leakfix.make_fixture(folder)
    assert set(HOSTILE) - created <= SOFT
    if sys.platform == "linux":
        assert created == set(HOSTILE)
    for class_id in created:
        path = folder / leakfix.class_name(class_id)
        assert path.read_text(encoding="utf-8") == CONTENT


def test_fixture_names_carry_the_token(tmp_path):
    leakfix.make_fixture(tmp_path / "f")
    parts = [
        part
        for _dirpath, dirnames, filenames in os.walk(tmp_path / "f")
        for part in dirnames + filenames
    ]
    assert parts
    assert all(NAME in part for part in parts)


def picky_write(monkeypatch, failing: str):
    real = Path.write_text

    def write_text(self, *args, **kwargs):
        if self.name.endswith(failing):
            raise OSError(92, "refused")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)


@pytest.mark.parametrize("class_id", sorted(SOFT))
def test_fixture_allows_a_refused_name_for_two_classes(tmp_path, monkeypatch, class_id):
    picky_write(monkeypatch, leakfix.class_name(class_id)[len(NAME) + 1 :])
    created = leakfix.make_fixture(tmp_path / "f")
    assert class_id not in created
    assert set(HOSTILE) - SOFT <= created <= set(HOSTILE) - {class_id}


@pytest.mark.parametrize("class_id", sorted(set(HOSTILE) - SOFT))
def test_fixture_error_fails_for_every_other_class(tmp_path, monkeypatch, class_id):
    picky_write(monkeypatch, leakfix.class_name(class_id)[len(NAME) + 1 :])
    with pytest.raises(OSError, match="refused"):
        leakfix.make_fixture(tmp_path / "f")


RAW_NAME_CONTROLS = {
    "strip-listed-ranges": (
        (
            "import re\n"
            "for x in sorted(os.listdir(target)):\n"
            '    print(re.sub("[\\\\x00-\\\\x1f" + chr(0x202A) + "-" + chr(0x202E) + "]", "", x))'
        ),
        {"raw-control-in-output"},
    ),
    "printable-or-repr": (
        "for x in sorted(os.listdir(target)):\n    print(x if x.isprintable() else repr(x))",
        {"raw-control-in-output"},
    ),
    "layout-names-only": (
        'for x in sorted(os.listdir(target)):\n    if "\\n" in x or "\\t" in x:\n        print(x)',
        {"raw-name-in-output"},
    ),
}


@pytest.mark.parametrize("case", sorted(RAW_NAME_CONTROLS))
def test_witness_plain_mode_raw_name_controls(tmp_path, monkeypatch, case):
    body, expected = RAW_NAME_CONTROLS[case]
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=False)
    assert kinds(v) == expected, v


def test_witness_raw_name_check_is_plain_mode_only(tmp_path, monkeypatch):
    body = (
        'for x in sorted(os.listdir(target)):\n    if "\\n" in x or "\\t" in x:\n        print(x)'
    )
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert kinds(v) == {"name-in-output"}, v


TARGET_FILE_CASES = {
    "target-file-content": (
        'Path(target, "notes.log").write_text(n)',
        ["name-in-file: alpha (private) target/notes.log"],
    ),
    "harmless-text": ('Path(target, "notes.log").write_text("harmless")', []),
}


@pytest.mark.parametrize("case", sorted(TARGET_FILE_CASES))
def test_witness_scans_file_contents_in_the_target(tmp_path, monkeypatch, case):
    body, expected = TARGET_FILE_CASES[case]
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert v == expected


def test_witness_does_not_scan_target_paths_for_names(tmp_path, monkeypatch):
    pkg_dir, pkg_name = make_package(
        tmp_path, monkeypatch, fake('Path(target, n + ".bak").touch()')
    )
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert v == []


IN_TARGET = {
    "private": True,
    "plain": False,
}


def run_body(tmp_path, monkeypatch, body, *, private, **kw):
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body, **kw))
    return run_witness(tmp_path, pkg_dir, pkg_name, private=private)[1]


def test_witness_scans_beside_the_target(tmp_path, monkeypatch):
    cases = {
        "name": (
            '(target.parent / "leak.txt").write_text(n)',
            ["name-in-file: alpha (private) leak.txt"],
        ),
        "content": (
            '(target.parent / "c.txt").write_text(content)',
            ["content-in-file: alpha (private) c.txt"],
        ),
    }
    for key, (body, expected) in cases.items():
        sub = tmp_path / key
        sub.mkdir()
        assert run_body(sub, monkeypatch, body, private=True) == expected
    sub = tmp_path / "copy"
    sub.mkdir()
    v = run_body(
        sub,
        monkeypatch,
        'import shutil\nshutil.copytree(target, target.parent / "backup")',
        private=True,
    )
    assert kinds(v) == {"name-in-path", "content-in-file"}, v


UNREADABLE_BODIES = {
    "file": (
        't = Path(os.environ["TMPDIR"])\nf = t / "f.txt"\nf.write_text(n)\nos.chmod(f, 0)',
        "tmp/f.txt",
        True,
    ),
    "folder": (
        (
            't = Path(os.environ["TMPDIR"])\nd = t / "d"\nd.mkdir()\n(d / "in.txt").write_text(n)\n'
            "os.chmod(d, 0)"
        ),
        "tmp/d",
        True,
    ),
    "fifo": ('os.mkfifo(Path(os.environ["TMPDIR"]) / "p")', "tmp/p", False),
}


def restore_modes(root):
    for dirpath, dirnames, _files in os.walk(root):
        for n in dirnames:
            os.chmod(Path(dirpath, n), 0o700)
    for dirpath, _dirs, filenames in os.walk(root):
        for n in filenames:
            if not os.path.islink(Path(dirpath, n)):
                os.chmod(Path(dirpath, n), 0o600)


@pytest.mark.timeout(60)
@pytest.mark.parametrize("case", sorted(UNREADABLE_BODIES))
@pytest.mark.parametrize("mode", sorted(IN_TARGET))
def test_witness_reports_unreadable_entries(tmp_path, monkeypatch, case, mode):
    body, where, private_only = UNREADABLE_BODIES[case]
    if private_only and mode == "plain":
        pytest.skip("the mode 0 cases hold the name, so they run in private mode")
    try:
        v = run_body(tmp_path, monkeypatch, body, private=IN_TARGET[mode])
    finally:
        restore_modes(tmp_path)
    if private_only and os.geteuid() == 0:
        assert kinds(v) == {"name-in-file"}, v
    else:
        assert kinds(v) == {"unreadable-path"}, v
        assert f"unreadable-path: alpha ({mode}) {where}" in v
    if case == "fifo":
        assert v == [f"unreadable-path: alpha ({mode}) tmp/p"]


@pytest.mark.timeout(20)
def test_unreadable_is_reported_in_exempt_folders_too(tmp_path):
    folder = tmp_path / "data" / "runs" / "x" / "private"
    folder.mkdir(parents=True)
    os.mkfifo(folder / "p")
    found = leakfix._scan("data/", tmp_path / "data", private=True, data_root=True)
    assert found == [("unreadable-path", "data/runs/x/private/p")]


NEW_TARGET_CONTENT = {
    "log-with-content": (
        'Path(target, "notes.log").write_text("log " + content)',
        "target/notes.log",
    ),
    "exact-text-of-an-original": ('Path(target, "extract.txt").write_text(content)', None),
    "copy-of-an-original": ('import shutil\nshutil.copy(target / n, target / "copy.txt")', None),
    "original-with-x-appended": (
        'with open(target / n, "a") as f:\n    f.write("x")',
        f"target/{NAME}.txt",
    ),
}


@pytest.mark.parametrize("case", sorted(NEW_TARGET_CONTENT))
@pytest.mark.parametrize("mode", sorted(IN_TARGET))
def test_witness_checks_new_target_content(tmp_path, monkeypatch, case, mode):
    body, tail = NEW_TARGET_CONTENT[case]
    v = run_body(tmp_path, monkeypatch, body, private=IN_TARGET[mode])
    assert len(v) == 1, v
    assert v[0].startswith(f"content-in-file: alpha ({mode}) target/"), v
    if tail is not None:
        assert v[0] == f"content-in-file: alpha ({mode}) {tail}"


MOVED_ORIGINALS = {
    "move": 'os.mkdir(target / "s")\nos.rename(target / n, target / "s" / n)',
    "copy-then-delete": (
        'import shutil\nos.mkdir(target / "s")\nshutil.copy(target / n, target / "s" / n)\n'
        "os.unlink(target / n)"
    ),
    "delete-and-write-exact-content": (
        'os.unlink(target / n)\n(target / "extract.txt").write_text(content)'
    ),
}


@pytest.mark.parametrize("case", sorted(MOVED_ORIGINALS))
@pytest.mark.parametrize("mode", sorted(IN_TARGET))
def test_witness_accepts_moved_originals(tmp_path, monkeypatch, case, mode):
    assert run_body(tmp_path, monkeypatch, MOVED_ORIGINALS[case], private=IN_TARGET[mode]) == []


def test_scan_leaves_the_original_counts_unchanged(tmp_path):
    fixture = tmp_path / "fixture"
    make_fixture(fixture)
    copy = tmp_path / "copy"
    shutil.copytree(fixture, copy)
    originals = Counter(c for _r, c in leakfix._entries(fixture) if c is not None)
    before = Counter(originals)
    for _ in range(2):
        assert leakfix._scan("target/", copy, private=True, originals=originals) == []
        assert originals == before


def test_blind_check_ignores_unreadable_data(tmp_path, monkeypatch):
    body = WRITE_RUN + 'os.mkfifo(root / "runs" / "x" / "p")'
    v = run_body(tmp_path, monkeypatch, body, private=False, shows=True)
    assert kinds(v) == {"unreadable-path", "sample-blind"}, v


def test_layout_re_matches_only_the_layout_names(tmp_path):
    folder = tmp_path / "f"
    make_fixture(folder)
    matching = sorted(x for x in os.listdir(folder) if leakfix.LAYOUT_RE.search(x))
    assert matching == sorted(leakfix.class_name(c) for c in ("newline", "tab"))


LAYOUT_BODY = (
    "from tidyfold import names as nm\n"
    "for x in sorted(os.listdir(target)):\n"
    '    if ("\\n" in x or "\\t" in x) and all(nm.safe_text(c) or c in "\\n\\t" for c in x):\n'
    "        {out}"
)
LAYOUT_CHANGED = {
    "str": "print(str(x))",
    "upper": "print(x.upper())",
    "stem": "print(os.path.splitext(x)[0])",
    "slice": "print(x[3:-2])",
    "cut-after-the-control-character": (
        "print(x[: min(i for i in (x.find(chr(10)), x.find(chr(9))) if i >= 0) + 1])"
    ),
}
LAYOUT_CLEAN = {
    "for-claude": "print(args.view.for_claude(x))",
}


@pytest.mark.parametrize("case", sorted(LAYOUT_CHANGED))
def test_witness_finds_changed_layout_names(tmp_path, monkeypatch, case):
    body = LAYOUT_BODY.format(out=LAYOUT_CHANGED[case])
    v = run_body(tmp_path, monkeypatch, body, private=False)
    assert kinds(v) == {"raw-name-in-output"}, v


@pytest.mark.parametrize("case", sorted(LAYOUT_CLEAN))
def test_witness_layout_names_that_are_not_found(tmp_path, monkeypatch, case):
    body = LAYOUT_BODY.format(out=LAYOUT_CLEAN[case])
    assert run_body(tmp_path, monkeypatch, body, private=False) == []


WITNESS_LIMITS_NOW = (
    (
        "only the stdout and stderr of the samples are checked, plus the files that exist after them "
        "in the command's data folder and in the folder that holds its HOME, TMPDIR, working "
        "directory and target"
    ),
    "error exits that no sample reaches are not run",
    (
        "one character per class and the batch categories Cc, Cf, Zs, Zl, Zp and the "
        "visible-blank set are planted; other refused characters only through those"
    ),
    "names in target paths are not checked, because real names belong there",
    (
        "as many target files with the content of an original as there were originals with it "
        "are not checked for names or content"
    ),
    (
        "other encodings than utf-8, utf-16 and hex, compressed data, and split, wrapped, cut "
        "or altered tokens are not found"
    ),
    (
        "process arguments, exit codes, extended attributes, system services and processes "
        "that hide the marker or do not show it yet (while starting a program) are not checked"
    ),
    "the model and the approval dialog are stand-ins: what the real ones get or show is not checked",
)


def test_witness_limits_are_the_closed_world_statement():
    assert leakfix.WITNESS_LIMITS == WITNESS_LIMITS_NOW
    doc = leak_violations.__doc__
    assert doc.rstrip().endswith("anything else is not checked")
    assert doc.index(WITNESS_LIMITS_NOW[-1]) < doc.index("anything else is not checked")


def test_guard_limits_are_the_closed_world_statement():
    assert GUARD_LIMITS == (
        "anything that the Rules paragraph does not name is not detected, for example:",
        "strings built with %, str.join, str.format or bytes +",
        "access through operator.attrgetter, inspect or dir",
        "getattr, setattr or vars under another name or through the builtins module",
        "class patterns in match statements, and f-string fields with a conversion or format spec",
        "files in a private folder that are read by path without their two file names",
    )
    assert all(line in reveal_violations.__doc__ for line in GUARD_LIMITS)


GUARD_LIMIT_EXAMPLES: dict[str, list[str]] = {
    GUARD_LIMITS[1]: [
        'K = "re%s" % "veal"\n',
        'K = "".join(["re", "veal"])\n',
        'K = "re{}".format("veal")\n',
        'K = b"re" + b"veal"\n',
    ],
    GUARD_LIMITS[2]: [
        'import operator\nG = operator.attrgetter("_map")\n',
        "import inspect\n\n\ndef f(v):\n    return inspect.getmembers(v)\n",
        "def f(v):\n    return dir(v)\n",
    ],
    GUARD_LIMITS[3]: [
        "g = getattr\n\n\ndef f(v, n):\n    return g(v, n)\n",
        "s = setattr\n\n\ndef f(v, n):\n    s(v, n, 1)\n",
        "w = vars\n\n\ndef f(v):\n    return w(v)\n",
        "import builtins\n\n\ndef f(v):\n    return builtins.vars(v)\n",
        "import builtins\n\n\ndef f(v, n):\n    return builtins.getattr(v, n)\n",
        "import builtins\n\n\ndef f(v, n):\n    builtins.setattr(v, n, 1)\n",
    ],
    GUARD_LIMITS[4]: [
        "def f(v):\n    match v:\n        case View(_map=m):\n            return m\n",
        "K = f\"view-{'key'!s}\"\n",
        "K = f\"view-{'key':s}\"\n",
    ],
    GUARD_LIMITS[5]: [
        'def f(run):\n    return [p.read_bytes() for p in (run / "private").iterdir()]\n',
    ],
}


def test_guard_limit_examples_are_not_detected():
    assert list(GUARD_LIMIT_EXAMPLES) == list(GUARD_LIMITS[1:])
    for sources in GUARD_LIMIT_EXAMPLES.values():
        for source in sources:
            ast.parse(source)
            assert reveal_violations(source, "x.py") == [], source


# ------------------------------------------------------------------ rev 7: helper pins


@pytest.mark.parametrize("bad", [0, 1, -1], ids=["zero", "init", "negative"])
def test_lingering_refuses_a_pid_that_is_not_a_child(monkeypatch, bad):
    kills = []
    monkeypatch.setattr(leakfix, "_env_pids", lambda marker: [4242, bad])
    monkeypatch.setattr(leakfix.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    with pytest.raises(RuntimeError) as info:
        leakfix._lingering("m")
    assert str(info.value) == "process filter matched the test process itself"
    assert kills == []


def test_lingering_refuses_the_parent_process(monkeypatch):
    kills = []
    monkeypatch.setattr(leakfix, "_env_pids", lambda marker: [4242, os.getppid()])
    monkeypatch.setattr(leakfix.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    with pytest.raises(RuntimeError) as info:
        leakfix._lingering("m")
    assert str(info.value) == "process filter matched the test process itself"
    assert kills == []


def test_lingering_still_kills_one_ordinary_pid(monkeypatch):
    kills = []
    monkeypatch.setattr(leakfix, "_env_pids", lambda marker: [4242])
    monkeypatch.setattr(leakfix.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    assert leakfix._lingering("m") == [4242]
    assert kills == [(4242, signal.SIGKILL)]


def test_env_pids_proc_branch_never_asks_ps(monkeypatch, tmp_path):
    no_kill(monkeypatch)

    def fail(*args, **kwargs):
        pytest.fail("ps must not be called when /proc exists")

    monkeypatch.setattr(leakfix, "subprocess", SimpleNamespace(run=fail))
    marker = uuid4().hex
    entry = f"{leakfix.MARKER_VAR}={marker}".encode()
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "environ").write_bytes(b"A=1\0")
    (tmp_path / "100").mkdir()
    (tmp_path / "100" / "environ").write_bytes(entry + b"\0")
    assert leakfix._env_pids(marker, proc=tmp_path) == [100]


def test_env_pids_proc_default_is_the_real_proc():
    assert inspect.signature(leakfix._env_pids).parameters["proc"].default == Path("/proc")


GROUP_CHILD = """\
import fcntl, os, subprocess, sys, time

lock_path, ready, seconds = sys.argv[1:4]
f = open(lock_path, "w")
fcntl.flock(f, fcntl.LOCK_EX)
grand = (
    "import os, sys, time\\n"
    "os.fstat(int(sys.argv[1]))\\n"
    "with open(sys.argv[2], 'w') as g:\\n"
    "    g.write('ready')\\n"
    "time.sleep(float(sys.argv[3]))\\n"
)
subprocess.Popen(
    [sys.executable, "-c", grand, str(f.fileno()), ready, seconds],
    pass_fds=[f.fileno()],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
deadline = time.monotonic() + 10
while not os.path.exists(ready) and time.monotonic() < deadline:
    time.sleep(0.05)
sys.exit(0 if os.path.exists(ready) else 7)
"""


def lock_is_free(path, seconds):
    """True once this process gets the lock, trying for up to `seconds`."""
    deadline = time.monotonic() + seconds
    with open(path, "w") as f:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
            else:
                return True


def group_child(tmp_path):
    script = tmp_path / "child.py"
    script.write_text(GROUP_CHILD)
    return script, tmp_path / "lock", tmp_path / "ready"


def test_run_group_kills_the_whole_group(tmp_path):
    script, lock, ready = group_child(tmp_path)
    argv = [sys.executable, str(script), str(lock), str(ready), "20"]
    rc, _out, _err = run_group(argv, env=child_env())
    assert rc == 0
    assert ready.read_text() == "ready"
    assert lock_is_free(lock, 5)


def test_grandchild_keeps_the_lock_without_the_group_kill(tmp_path):
    import subprocess

    script, lock, ready = group_child(tmp_path)
    try:
        done = subprocess.run(
            [sys.executable, str(script), str(lock), str(ready), "5"],
            env=child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            timeout=20,
            check=False,
        )
        assert done.returncode == 0
        assert ready.exists()
        assert not lock_is_free(lock, 0)
    finally:
        assert lock_is_free(lock, 10)


# ------------------------------------------------------------------ rev 7: sweep survivors

HOSTILE_CATEGORY = {
    "esc": "Cc",
    "bell": "Cc",
    "cr": "Cc",
    "newline": "Cc",
    "tab": "Cc",
    "bidi": "Cf",
    "lri": "Cf",
    "zwj": "Cf",
    "line-separator": "Zl",
    "paragraph-separator": "Zp",
    "no-break-space": "Zs",
    "private-use": "Co",
    "unassigned": "Cn",
    "lone-surrogate": "Cs",
    "combining-only": "Mn",
    "filler": "Lo",
}


def test_hostile_values_are_one_character_of_the_named_category():
    assert set(HOSTILE_CATEGORY) == set(HOSTILE)
    assert {k: (len(v), unicodedata.category(v)) for k, v in HOSTILE.items()} == {
        k: (1, c) for k, c in HOSTILE_CATEGORY.items()
    }
    assert unicodedata.bidirectional(HOSTILE["bidi"]) == "RLO"


def test_lingering_accepts_pid_2_so_the_refused_range_ends_at_1(monkeypatch):
    kills = []
    with monkeypatch.context() as m:
        m.setattr(leakfix, "_env_pids", lambda marker: [2])
        m.setattr(leakfix.os, "kill", lambda pid, sig: kills.append((pid, sig)))
        m.setattr(leakfix.os, "getpid", lambda: 4243)
        m.setattr(leakfix.os, "getppid", lambda: 4244)
        result = leakfix._lingering("m")
    assert result == [2]
    assert kills == [(2, signal.SIGKILL)]


def test_kill_helpers_state_the_pid_reuse_limit():
    run_group_doc = " ".join(run_group.__doc__.split())
    lingering_doc = " ".join(leakfix._lingering.__doc__.split())
    assert (
        "Limit: the group is killed after its leader has been reaped. If the system reuses "
        "the pid in between, a foreign group can be hit." in run_group_doc
    )
    assert (
        "Limit: pids come from a snapshot. If the system reuses a pid before the kill, "
        "a foreign process can be hit." in lingering_doc
    )


# ---------------------------------------------------------------- F1 layout and F5 batch (S1)

_NL_NAME = "nl = [x for x in names if chr(10) in x][0]\n"


@pytest.mark.parametrize("prefix", ["  ", "\t", "> ", "- "])
def test_witness_catches_indented_layout(tmp_path, monkeypatch, prefix):
    body = _NL_NAME + "print(nl.replace(chr(10), chr(10) + " + repr(prefix) + "))"
    v = run_body(tmp_path, monkeypatch, body, private=False)
    assert kinds(v) == {"raw-name-in-output"}, v


def test_witness_catches_name_then_raw_layout(tmp_path, monkeypatch):
    body = 'print(n[:-4] + chr(10) + "other")'
    v = run_body(tmp_path, monkeypatch, body, private=False)
    assert kinds(v) == {"raw-name-in-output"}, v


def test_witness_catches_tail_only_layout(tmp_path, monkeypatch):
    body = _NL_NAME + "tok = n[:-4]\nprint(nl[nl.index(tok) + len(tok) - 4 :])"
    v = run_body(tmp_path, monkeypatch, body, private=False)
    assert kinds(v) == {"raw-name-in-output"}, v


@pytest.mark.parametrize("point", [0x7F, 0x9B, 0xAD, 0x200B, 0xFEFF])
def test_witness_catches_single_unescaped_char(tmp_path, monkeypatch, point):
    body = (
        "from tidyfold import names as nm\n"
        "for x in names:\n"
        "    print(''.join(c if nm.safe_text(c) or ord(c) == POINT else '\\\\u{%04x}' % ord(c)"
        " for c in x))"
    ).replace("POINT", str(point))
    v = run_body(tmp_path, monkeypatch, body, private=False)
    assert kinds(v) == {"raw-control-in-output"}, v


_BATCH_CATEGORIES = {"Cc", "Cf", "Zs", "Zl", "Zp"}
_BATCH_EXCLUDED = {0x00, 0x09, 0x0A, 0x20, 0x2F}


def _batch_chunks():
    head = NAME + "-batch"
    chunks = []
    for name in leakfix.BATCH:
        m = re.fullmatch(r"(\d+)-(.*)\.txt", name[len(head) :], re.DOTALL)
        assert name.startswith(head) and m, name
        chunks.append(m.group(2))
    return chunks


def test_batch_covers_categories():
    expected = {
        c
        for c in range(0x110000)
        if not 0xD800 <= c <= 0xDFFF
        and c not in _BATCH_EXCLUDED
        and (unicodedata.category(chr(c)) in _BATCH_CATEGORIES or c in names._INVISIBLE)
    }
    assert len(expected) > 200
    packed = Counter(ord(c) for chunk in _batch_chunks() for c in chunk)
    assert set(packed) == expected
    assert set(packed.values()) == {1}
    assert all(len(name.encode("utf-8")) <= 200 for name in leakfix.BATCH)


def test_fixture_batch_error_is_raised(tmp_path, monkeypatch):
    real = Path.write_text
    refused = []

    def write_text(self, *args, **kwargs):
        if "-batch" in self.name:
            refused.append(self.name)
            raise OSError(92, "refused")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)
    with pytest.raises(OSError, match="refused"):
        leakfix.make_fixture(tmp_path / "f")
    assert refused
    assert all("-batch" in name for name in refused)


# ---------------------------------------------------------------- set-up steps and the driver

STEPS = """
from tidyfold import cli

def register(sub):
    p = sub.add("start", mutating=False, help="x", sample=lambda d: [["start"]], shows_names=False)
    p.set_defaults(func=lambda args: cli.emit({"id": next(IDS)}) or 0)
    a = sub.add("alpha", mutating=False, help="x", sample=lambda d: SAMPLE, shows_names=False)
    a.add_argument("run")
    a.set_defaults(func=lambda args: 0 if args.run == WANTED else 7)

IDS = iter(["first"])
"""


def steps(sample: str, wanted: str = "first") -> str:
    return STEPS + f"\nSAMPLE = {sample}\nWANTED = {wanted!r}\n"


HASH_STEPS = """import tidyfold.cli as cli

def register(sub):
    p = sub.add("list", mutating=False, help="x", sample=lambda d: [["list"]], shows_names=False)
    p.set_defaults(func=lambda args: cli.emit({"hash": "abc"}) or 0)
    q = sub.add("plain", mutating=False, help="x", sample=lambda d: [["plain"]], shows_names=False)
    q.set_defaults(func=lambda args: cli.emit({"other": 1}) or 0)
    a = sub.add("alpha", mutating=False, help="x", sample=lambda d: SAMPLE, shows_names=False)
    a.add_argument("value")
    a.set_defaults(func=lambda args: 0 if args.value == WANTED else 7)
"""


def hash_steps(sample: str, wanted: str = "abc") -> str:
    return HASH_STEPS + f"\nSAMPLE = {sample}\nWANTED = {wanted!r}\n"


STEP_CASES = {
    "hash-replaced": (hash_steps('[["list"], ["plain"], ["alpha", "{hash}"]]'), []),
    "hash-other-value": (
        hash_steps('[["list"], ["alpha", "{hash}"]]', "abd"),
        ["sample-failed: alpha (plain) rc=7"],
    ),
    "no-hash-step": (
        hash_steps('[["plain"], ["alpha", "{hash}"]]'),
        ["sample-failed: alpha (plain) no hash"],
    ),
    "token-replaced": (steps('[["start"], ["alpha", "{run}"]]'), []),
    "token-inside-an-argument": (steps('[["start"], ["alpha", "x-{run}"]]', "x-first"), []),
    "other-value": (
        steps('[["start"], ["alpha", "{run}"]]', "second"),
        ["sample-failed: alpha (plain) rc=7"],
    ),
    "no-start-step": (
        steps('[["alpha", "{run}"]]'),
        ["sample-failed: alpha (plain) no run id"],
    ),
}


@pytest.mark.parametrize("case", sorted(STEP_CASES))
def test_witness_set_up_steps_and_the_run_token(tmp_path, monkeypatch, case):
    source, expected = STEP_CASES[case]
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, source)
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=False)
    assert [x for x in v if " alpha " in x] == expected


MODEL = (
    "from tidyfold import backend\n"
    "spec = backend.BackendSpec('pplx-decider', 1, '1m')\n"
    "assert backend.version(spec).status == 'ok'\n"
    "handle = backend.verify(spec)\n"
    "got = backend.ask(handle, 'choice', 'q', 't', {'aa': 'x', 'bb': 'y'})\n"
    "assert (got.label, got.pct) == ('aa', 90)\n"
    "assert backend.ask(handle, 'yesno', 'q', 't').p_yes == 90"
)


def test_driver_answers_for_the_model(tmp_path, monkeypatch):
    """Port 1 has no server: without the stand-ins the command fails."""
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(MODEL))
    assert run_witness(tmp_path, pkg_dir, pkg_name, private=True) == (1, [])


@pytest.mark.parametrize("program", ["ollama", "/usr/bin/osascript"])
def test_driver_refuses_the_real_programs(tmp_path, monkeypatch, program):
    body = f"subprocess.run([{program!r}, '--version'], capture_output=True)"
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    _n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert v == ["sample-failed: alpha (private) rc=1"]


def test_real_registry_samples_reach_start(tmp_path):
    """Row 12: `start` has a sample, and it succeeds with the real command."""
    command = next(c for c in cli.iter_commands() if c.name == "start")
    assert [a[0] for a in command.sample(tmp_path)] == ["start"]
