"""Smoke test: `tidyfold scan` through the installed console script."""

import json
import sys
from pathlib import Path

from subproc import child_env, run_group

ENTRY = Path(sys.executable).parent / "tidyfold"


def smoke_ok(stdout: bytes, expected: set[str]) -> bool:
    """True iff the scan output lists exactly the expected names; False on any parse/shape error."""
    try:
        doc = json.loads(stdout.decode("utf-8"))
        names = {row["name"] for row in doc["entries"]}
        return names == expected and doc["counts"]["entries"] == len(expected)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "h"
    tmp = tmp_path / "tmp"
    home.mkdir()
    tmp.mkdir()
    return child_env(HOME=str(home), TMPDIR=str(tmp), TIDYFOLD_DATA_DIR=str(tmp_path / "newdata"))


def _target(tmp_path: Path, *, empty: bool = False) -> Path:
    d = tmp_path / "t"
    d.mkdir()
    if not empty:
        (d / "Steuer 2024.pdf").write_bytes(b"x")
        (d / "Fotos").mkdir()
    return d


def _scan(tmp_path: Path, d: Path, *flags: str):
    assert ENTRY.exists(), f"console script missing: {ENTRY}"
    return run_group([str(ENTRY), *flags, "scan", str(d)], env=_env(tmp_path))


def test_smoke_scan(tmp_path):
    rc, out, err = _scan(tmp_path, _target(tmp_path))
    assert rc == 0, err
    assert smoke_ok(out.encode("utf-8"), {"Steuer 2024.pdf", "Fotos"})


def test_smoke_null_control(tmp_path):
    rc, out, err = _scan(tmp_path, _target(tmp_path, empty=True))
    assert rc == 0, err
    assert smoke_ok(out.encode("utf-8"), {"Steuer 2024.pdf", "Fotos"}) is False
    assert smoke_ok(b"{}", {"Steuer 2024.pdf"}) is False
    assert smoke_ok(b"not json", {"Steuer 2024.pdf"}) is False


def test_smoke_private(tmp_path):
    rc, out, err = _scan(tmp_path, _target(tmp_path), "--private-names")
    assert rc == 0, err
    assert "Steuer" not in out
    assert "Fotos" not in out
    assert json.loads(out)["counts"]["entries"] == 2
