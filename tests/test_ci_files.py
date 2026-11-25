"""Text-level checks that CI and the Linux script run the same single check list."""

import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def read(rel: str) -> str:
    text = (ROOT / rel).read_text()
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def test_ci_runs_local_script():
    for rel in (".github/workflows/ci.yml", "scripts/ci-linux.sh"):
        assert "sh scripts/ci-local.sh" in read(rel), rel


def test_matrix_contents():
    text = read(".github/workflows/ci.yml")
    assert "UV_PYTHON: ${{ matrix.python }}" in text
    assert re.search(r"os:\s*\[[^\]]*macos-latest[^\]]*ubuntu-latest[^\]]*\]", text)
    assert re.search(r'python:\s*\[[^\]]*"3\.12"[^\]]*"3\.14"[^\]]*\]', text)


def test_interpreter_matches_uv_python():
    want = os.environ.get("UV_PYTHON")
    if not want:
        pytest.skip("UV_PYTHON not set")
    assert sys.version_info[:2] == tuple(int(x) for x in want.split(".")[:2])


def test_actions_pinned():
    uses = [line for line in read(".github/workflows/ci.yml").splitlines() if "uses:" in line]
    assert len(uses) >= 2
    for line in uses:
        assert re.search(r"@[0-9a-f]{40}", line), line
