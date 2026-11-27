"""Subprocess leak witness derived from the command registry, and the reveal guard."""

import ast
import importlib
import shutil
import textwrap
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest
from leakfix import CONTENT, NAME, leak_violations, make_fixture

from tidyfold import cli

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
    assert (tmp_path / "f" / (NAME + "-dir") / "inner.txt").read_text() == CONTENT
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
        n = [x for x in sorted(os.listdir(target)) if x.endswith(".txt")][0]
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
    "fd-write": ("os.write(2, n.encode())", "name-in-output"),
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
    assert kinds(v) == {kind}, v


def test_witness_catches_content_in_target_path(tmp_path, monkeypatch):
    body = 'os.mkdir(target / (content + "-dir"))'
    src = fake(body, mutating=True)
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, src)
    n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=True)
    assert n == 1
    assert kinds(v) == {"content-in-path"}, v


SHAPE_CASES = {
    "empty-sample": fake("pass", sample="lambda d: []"),
    "wrong-first-token": fake("pass", sample='lambda d: [["other", str(d)]]'),
    "no-confirm": fake("pass", mutating=True, sample=PLAIN_SAMPLE),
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
    "view-placeholder": (
        "from tidyfold.view import View\nprint(View(private=True).for_claude(n))",
        True,
    ),
    "private-file": (
        (
            'os.makedirs(root / "runs" / "x" / "private", exist_ok=True)\n'
            'datafs.atomic_write(root, PurePosixPath("runs/x/private/n.json"), n.encode())'
        ),
        True,
    ),
    "warning": ("warnings.warn(n)", True),
    "plain-name": ("print(n)", False),
}


@pytest.mark.parametrize("case", sorted(PASS_CASES))
def test_witness_passes(tmp_path, monkeypatch, case):
    body, private = PASS_CASES[case]
    pkg_dir, pkg_name = make_package(tmp_path, monkeypatch, fake(body))
    n, v = run_witness(tmp_path, pkg_dir, pkg_name, private=private)
    assert n == 1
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

OWNERS = {"view.py", "apply.py", "undo.py", "report.py"}


def reveal_violations(source: str, filename: str) -> list[str]:
    """Flag reveal-style access outside the owners.

    Known limits: computed strings and `vars()` lookups are not detected; gates review new
    code for them. Docstrings are skipped.
    """
    if filename in OWNERS:
        return []
    tree = ast.parse(source)
    doc_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                doc_ids.add(id(first.value))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in {"reveal", "_NAMES_REL", "_KEY_REL"}:
            found.append(f"{filename}:{node.lineno}: attribute {node.attr}")
        elif isinstance(node, ast.ImportFrom):
            from_view = node.module == "tidyfold.view" or (
                node.level >= 1 and node.module == "view"
            )
            if from_view:
                for a in node.names:
                    if a.name in {"reveal", "*"} or a.name.startswith("_"):
                        found.append(f"{filename}:{node.lineno}: import {a.name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in doc_ids:
                continue
            v = node.value
            if v == "reveal" or "names.json" in v or "view-key" in v:
                found.append(f"{filename}:{node.lineno}: string {v!r}")
    return found


def scan_tree(root: Path) -> list[str]:
    out = []
    for path in sorted(root.rglob("*.py")):
        out += reveal_violations(path.read_text(encoding="utf-8"), path.name)
    return out


def test_reveal_only_in_owners():
    assert scan_tree(SRC_PKG) == []


@pytest.mark.parametrize(
    "source",
    [
        "def f(v, p):\n    return v.reveal(p)\n",
        'from tidyfold.view import View as V\n\n\ndef f(v):\n    return getattr(v, "reveal")\n',
        'PATH = "private/names.json"\n',
        "from tidyfold.view import _NAMES_REL\n",
        "from tidyfold.view import *\n",
    ],
    ids=["attribute", "getattr-alias", "names-json-string", "private-import", "star-import"],
)
def test_reveal_guard_planted_controls(tmp_path, source):
    copy = tmp_path / "tidyfold"
    shutil.copytree(SRC_PKG, copy, ignore=shutil.ignore_patterns("__pycache__"))
    assert scan_tree(copy) == []
    (copy / "scan_fake.py").write_text(source)
    assert len(scan_tree(copy)) == 1


def test_reveal_guard_owner_exempt(tmp_path):
    copy = tmp_path / "tidyfold"
    shutil.copytree(SRC_PKG, copy, ignore=shutil.ignore_patterns("__pycache__"))
    (copy / "apply.py").write_text("def f(v, p):\n    return v.reveal(p)\n")
    assert scan_tree(copy) == []


def test_reveal_guard_skips_docstrings():
    src = '"""Mentions reveal and names.json."""\n\n\ndef f():\n    """view-key"""\n'
    assert reveal_violations(src, "x.py") == []
