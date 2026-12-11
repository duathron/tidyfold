"""CI file checks: the interpreter matches uv python, and every action is pinned to a SHA."""

import importlib.util
import os
import re
import shutil
import sys
import textwrap
from pathlib import Path

import pytest
from subproc import child_env, run_group

ROOT = Path(__file__).resolve().parents[1]


def read(rel: str) -> str:
    text = (ROOT / rel).read_text()
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def test_interpreter_matches_uv_python():
    want = os.environ.get("UV_PYTHON")
    if not want:
        pytest.skip("UV_PYTHON not set")
    assert sys.version_info[:2] == tuple(int(x) for x in want.split(".")[:2])


# --- S2 rows T7-T9 ---------------------------------------------------------------------------

SCRIPTS = ROOT / "scripts"
_spec = importlib.util.spec_from_file_location("count_tests", SCRIPTS / "count_tests.py")
count_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(count_tests)


def junit(*suites: tuple[int, int, int]) -> str:
    """A junit file with one testsuite per (tests, failures, errors) triple."""
    body = "".join(
        f'<testsuite name="s{i}" tests="{t}" failures="{f}" errors="{e}" skipped="0"/>'
        for i, (t, f, e) in enumerate(suites)
    )
    return f"<?xml version='1.0'?><testsuites>{body}</testsuites>"


def run_count(tmp_path, collect: str | None, xml: str | None) -> int:
    c = tmp_path / "collect.txt"
    j = tmp_path / "junit.xml"
    if collect is not None:
        c.write_text(collect)
    if xml is not None:
        j.write_text(xml)
    return count_tests.main([str(c), str(j)])


FULL = "a::t1\nb::t2\n\n3 tests collected in 0.01s\n"


@pytest.mark.parametrize("xml", [junit((3, 0, 0)), junit((1, 0, 0), (2, 0, 0))])
def test_t7_full_run_passes(tmp_path, capsys, xml):
    assert run_count(tmp_path, FULL, xml) == 0
    assert capsys.readouterr().err == ""


def test_t7_singular_collect_line(tmp_path):
    assert run_count(tmp_path, "1 test collected in 0.01s\n", junit((1, 0, 0))) == 0


@pytest.mark.parametrize(
    ("collect", "xml", "reason"),
    [
        (FULL, junit((2, 0, 0)), "ran 2 of 3"),
        (FULL, junit((4, 0, 0)), "ran 4 of 3"),
        (FULL, None, "no junit file"),
        (FULL, junit((3, 1, 0)), "1 failed"),
        (FULL, junit((3, 0, 1)), "1 errored"),
        (FULL, junit((1, 0, 0), (2, 0, 2)), "2 errored"),
        ("", junit((3, 0, 0)), "collect output"),
        ("\n\n  \n", junit((3, 0, 0)), "collect output"),
        ("many tests collected in 1s\n", junit((3, 0, 0)), "collect output"),
        ("2/3 tests collected (1 deselected) in 0.01s\n", junit((2, 0, 0)), "collect output"),
        ("3 tests collected in 0.01s\nWarnings summary\n", junit((3, 0, 0)), "collect output"),
        ("no tests collected in 0.01s\n", junit((0, 0, 0)), "collect output"),
        (None, junit((3, 0, 0)), "collect output"),
        (FULL, "<testsuites", "junit file"),
    ],
)
def test_t7_each_term_fails_alone(tmp_path, capsys, collect, xml, reason):
    assert run_count(tmp_path, collect, xml) == 1
    err = capsys.readouterr().err
    assert reason in err
    assert err.startswith("count_tests: ")


def test_t7_wrong_argument_count(capsys):
    assert count_tests.main(["only-one"]) == 1
    assert "usage" in capsys.readouterr().err


# T8: ci-local.sh wiring with a stub `uv` that replays recorded outputs.

STUB_UV = """\
#!/bin/sh
case "$*" in
  "run pytest --collect-only -q") cat "$STUB_COLLECT" ;;
  "run pytest --junitxml="*)
    out=${3#--junitxml=}
    dirname "$out" > "$STUB_TMPREC"
    if [ -s "$STUB_JUNIT" ]; then cp "$STUB_JUNIT" "$out"; fi ;;
  "run python scripts/"*) shift 2; exec "$STUB_PY" "$@" ;;
  *) : ;;
esac
"""


def stub_env(tmp_path, collect: str, xml: str | None):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text(STUB_UV)
    uv.chmod(0o755)
    (tmp_path / "collect.txt").write_text(collect)
    (tmp_path / "junit.xml").write_text(xml or "")
    env = child_env(
        STUB_COLLECT=str(tmp_path / "collect.txt"),
        STUB_JUNIT=str(tmp_path / "junit.xml"),
        STUB_TMPREC=str(tmp_path / "tmprec.txt"),
        STUB_PY=sys.executable,
    )
    env["PATH"] = f"{bindir}:{env['PATH']}"
    return env


def copy_scripts(tmp_path):
    work = tmp_path / "work"
    shutil.copytree(SCRIPTS, work / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    return work


@pytest.mark.parametrize(
    ("collect", "xml", "ok"),
    [
        (FULL, junit((3, 0, 0)), True),
        (FULL, None, False),
        (FULL, junit((2, 0, 0)), False),
        (FULL, junit((3, 1, 0)), False),
    ],
)
def test_t8_ci_local_wiring(tmp_path, collect, xml, ok):
    env = stub_env(tmp_path, collect, xml)
    work = copy_scripts(tmp_path)
    rc, _out, err = run_group(["sh", "scripts/ci-local.sh"], env=env, cwd=work, timeout=60)
    assert (rc == 0) is ok, err
    rec = (tmp_path / "tmprec.txt").read_text().strip()
    assert rec and not Path(rec).exists()


def test_t8_collect_step_runs_first_and_feeds_the_count(tmp_path):
    # A collect output that no longer matches the junit file must turn the run red.
    env = stub_env(tmp_path, "4 tests collected in 0.01s\n", junit((3, 0, 0)))
    work = copy_scripts(tmp_path)
    rc, _out, err = run_group(["sh", "scripts/ci-local.sh"], env=env, cwd=work, timeout=60)
    assert rc == 1
    assert "ran 3 of 4" in err


# T9: check.sh passes the exit code through and starts in the repo root.


@pytest.mark.parametrize("code", [0, 7])
def test_t9_check_sh(tmp_path, code):
    work = copy_scripts(tmp_path)
    (work / "scripts" / "ci-local.sh").write_text(
        textwrap.dedent(f"""\
        #!/bin/sh
        pwd
        exit {code}
        """)
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    rc, out, _err = run_group(
        ["sh", str(work / "scripts" / "check.sh")], env=child_env(), cwd=elsewhere, timeout=60
    )
    assert rc == code
    assert Path(out.strip()).resolve() == work.resolve()


def test_actions_pinned():
    uses = [line for line in read(".github/workflows/ci.yml").splitlines() if "uses:" in line]
    assert len(uses) >= 2
    for line in uses:
        assert re.search(r"@[0-9a-f]{40}", line), line
