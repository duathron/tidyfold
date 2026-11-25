"""Guard tests: forbidden FS calls and shell-like subprocess use, with planted controls."""

from pathlib import Path

import pytest
from guards import find_violations

ROOT = Path(__file__).resolve().parents[1]

POSITIVES = [
    "os.rename(a, b)",
    "f = os.rename",
    "import os as o\no.replace(a, b)",
    "from os import rename as r",
    "from shutil import move",
    'getattr(os, "unlink")(p)',
    "Path(x).unlink()",
    "p.replace(q)",
    "subprocess.run(c, shell=True)",
    "subprocess.run(c, shell=flag)",
    "subprocess.run(c, **kw)",
    "from subprocess import run\nrun(c, **kw)",
    "os.system(c)",
    "os.popen(c)",
    "import os as o\no.execv(p, a)",
    "subprocess.getoutput(c)",
    "os.posix_spawn(p, a, e)",
    "o = os\no.remove(p)",
    "o = os\no.system(c)",
    "S = shutil\nS.rmtree(p)",
    "sp = subprocess\nsp.getoutput(c)",
    "a = os\nb = a\nb.remove(p)",
]

NEGATIVES = [
    '"a-b".replace("-", "_")',
    "os.path.join(a)",
    'subprocess.run(["ls"])',
    'subprocess.run(["ls"], shell=False)',
    'x = "os.rename"',
]


@pytest.mark.parametrize("src", POSITIVES)
def test_positive_flagged_once(src):
    assert len(find_violations(src, "src/tidyfold/x.py")) == 1, src


@pytest.mark.parametrize("src", NEGATIVES)
def test_negative_clean(src):
    assert find_violations(src, "src/tidyfold/x.py") == [], src


@pytest.mark.parametrize("path", ["src/tidyfold/fsguard.py", "src/tidyfold/datafs.py"])
def test_exempt_path_allows_forbidden_fs(path):
    assert find_violations("os.rename(a, b)\nPath(x).unlink()", path) == []


def test_exemption_is_exact():
    assert len(find_violations("os.rename(a, b)", "src/tidyfold/x/fsguard.py")) == 1


@pytest.mark.parametrize("src", ["subprocess.run(c, shell=True)", "os.system(c)"])
def test_exempt_path_never_allows_shell(src):
    assert len(find_violations(src, "src/tidyfold/fsguard.py")) == 1


def test_tree_clean():
    files = sorted((ROOT / "src" / "tidyfold").glob("*.py"))
    scripts = ROOT / "scripts"
    if scripts.is_dir():
        files += sorted(scripts.glob("*.py"))
    assert files
    found = []
    for f in files:
        found += find_violations(f.read_text(), f.relative_to(ROOT).as_posix())
    assert found == []
