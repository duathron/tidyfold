"""Golden pins for CI files: any change needs an explicit review + hash update."""

import hashlib
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

EXPECTED = {
    ".github/workflows/ci.yml": "f4c569c243ab392d5cdaf856e3cbe8b6e6731ca19b73ab7629bac2d012aa7db1",
    "scripts/ci-local.sh": "52a4bf0a625f76833a80499ad18bfdbe2aabe7331be70b7e802b7fdf234dd642",
    "scripts/ci-linux.sh": "f3b70834d243f85152c330722eed037c5debac6e2f980db338a42f6e5952f97a",
}


def read(rel: str) -> str:
    text = (ROOT / rel).read_text()
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


@pytest.mark.parametrize("rel", sorted(EXPECTED))
def test_ci_file_is_reviewed_version(rel):
    digest = hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
    assert digest == EXPECTED[rel], (
        f"CI file changed — review the change, then update EXPECTED in tests/test_ci_files.py: {rel}"
    )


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
