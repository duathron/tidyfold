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


def run_count(tmp_path, collect: str | bytes | None, xml: str | None) -> int:
    c = tmp_path / "collect.txt"
    j = tmp_path / "junit.xml"
    if collect is not None:
        c.write_bytes(collect if isinstance(collect, bytes) else collect.encode())
    if xml is not None:
        j.write_text(xml)
    return count_tests.main([str(c), str(j)])


FULL = "a::t1\nb::t2\n\n3 tests collected in 0.01s\n"


@pytest.mark.parametrize(
    ("collect", "xml"),
    [
        (FULL, junit((3, 0, 0))),
        (FULL, junit((1, 0, 0), (2, 0, 0))),
        # a test id that is not UTF-8 must not stop the count
        (b"\xff\n3 tests collected in 0.01s\n", junit((3, 0, 0))),
        # a suite without failures/errors attributes counts as zero of each
        (FULL, "<testsuites><testsuite name='s' tests='3'/></testsuites>"),
    ],
)
def test_t7_full_run_passes(tmp_path, capsys, collect, xml):
    assert run_count(tmp_path, collect, xml) == 0
    cap = capsys.readouterr()
    assert cap.out == "count_tests: ok, 3 tests ran\n"
    assert cap.err == ""


def test_t7_singular_collect_line(tmp_path):
    assert run_count(tmp_path, "1 test collected in 0.01s\n", junit((1, 0, 0))) == 0


NO_SUMMARY = "collect output has no 'N tests collected in ...' last line"
NO_JUNIT = "no junit file: the test run ended before pytest wrote its report"


@pytest.mark.parametrize(
    ("collect", "xml", "reason"),
    [
        (FULL, junit((2, 0, 0)), "ran 2 of 3 collected tests"),
        (FULL, junit((4, 0, 0)), "ran 4 of 3 collected tests"),
        (FULL, None, NO_JUNIT),
        (FULL, junit((3, 1, 0)), "1 failed"),
        (FULL, junit((3, 0, 1)), "1 errored"),
        (FULL, junit((1, 0, 0), (2, 0, 2)), "2 errored"),
        ("", junit((3, 0, 0)), NO_SUMMARY),
        ("\n\n  \n", junit((3, 0, 0)), NO_SUMMARY),
        ("many tests collected in 1s\n", junit((3, 0, 0)), NO_SUMMARY),
        ("2/3 tests collected (1 deselected) in 0.01s\n", junit((2, 0, 0)), NO_SUMMARY),
        ("3 tests collected in 0.01s\nWarnings summary\n", junit((3, 0, 0)), NO_SUMMARY),
        ("no tests collected in 0.01s\n", junit((0, 0, 0)), NO_SUMMARY),
        (None, junit((3, 0, 0)), NO_SUMMARY),
        (FULL, "<testsuites", "junit file is not readable"),
    ],
)
def test_t7_each_term_fails_alone(tmp_path, capsys, collect, xml, reason):
    assert run_count(tmp_path, collect, xml) == 1
    assert capsys.readouterr().err == f"count_tests: {reason}\n"


@pytest.mark.parametrize("bad", ["-1", "1_0", "+1", "\uff11"])
@pytest.mark.parametrize("attr", ["tests", "failures", "errors"])
def test_t7_attributes_must_be_ascii_digits(tmp_path, capsys, attr, bad):
    vals = {"tests": "1", "failures": "0", "errors": "0", attr: bad}
    xml = (
        "<testsuites><testsuite name='s' "
        + " ".join(f'{k}="{v}"' for k, v in vals.items())
        + "/></testsuites>"
    )
    assert run_count(tmp_path, "1 test collected in 0.01s\n", xml) == 1
    err = capsys.readouterr().err
    assert err == f"count_tests: junit attribute {attr} is not a plain number\n"


def test_t7_wrong_argument_count(capsys):
    assert count_tests.main(["only-one"]) == 1
    err = capsys.readouterr().err
    assert err == "count_tests: usage: count_tests.py COLLECT_FILE JUNIT_FILE\n"


# T8: ci-local.sh wiring with a stub `uv` that replays recorded outputs.

STUB_UV = """\
#!/bin/sh
case "$*" in
  "run pytest --collect-only -q --color=no") cat "$STUB_COLLECT" ;;
  "run pytest --collect-only -q") printf '\033[32m3 tests collected in 0.01s\033[0m\n' ;;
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


def test_t8_collect_command_has_no_colour():
    assert "--collect-only -q --color=no >" in (SCRIPTS / "ci-local.sh").read_text()


def test_t8_collect_step_runs_first_and_feeds_the_count(tmp_path):
    # A collect output that no longer matches the junit file must turn the run red.
    env = stub_env(tmp_path, "4 tests collected in 0.01s\n", junit((3, 0, 0)))
    work = copy_scripts(tmp_path)
    rc, _out, err = run_group(["sh", "scripts/ci-local.sh"], env=env, cwd=work, timeout=60)
    assert rc == 1
    assert "ran 3 of 4" in err


# T9: check.sh passes the exit code through and starts in the repo root. On macOS the check gets
# a temp folder of its own below /private/tmp, which is gone afterwards.

MACOS = sys.platform == "darwin"


# the push hook starts the tests with SIGTERM blocked, and children inherit that
CLEAN_SIGNALS = """
import os, signal, sys
signal.signal(signal.SIGTERM, signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_SETMASK, [])
os.execvp(sys.argv[1], sys.argv[1:])
"""


def run_check(tmp_path, stub: str, **env):
    """check.sh with `stub` in place of ci-local.sh: (exit code, stdout lines, stderr, repo)."""
    work = copy_scripts(tmp_path)
    (work / "scripts" / "ci-local.sh").write_text("#!/bin/sh\n" + textwrap.dedent(stub))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = {**child_env(), **env}
    script = str(work / "scripts" / "check.sh")
    command = [sys.executable, "-c", CLEAN_SIGNALS, "sh", script]
    rc, out, err = run_group(command, env=env, cwd=elsewhere, timeout=60)
    return rc, out.splitlines(), err, work


def check_folder(line: str) -> Path:
    assert re.fullmatch(r"/private/tmp/tidyfold-check\.[A-Za-z0-9]{6}", line), line
    return Path(line)


@pytest.mark.parametrize("code", [0, 7])
def test_t9_check_sh(tmp_path, code):
    stub = f"""\
        pwd
        echo "${{TMPDIR-}}"
        if [ -d "${{TMPDIR-}}" ]; then mkdir "$TMPDIR/left" && : > "$TMPDIR/left/file"; fi
        exit {code}
        """
    rc, out, _err, work = run_check(tmp_path, stub, TMPDIR=str(tmp_path))
    assert rc == code
    assert Path(out[0]).resolve() == work.resolve()
    if MACOS:
        assert not check_folder(out[1]).exists()
    else:
        assert out[1] == str(tmp_path)


@pytest.mark.skipif(not MACOS, reason="only macOS gets a folder of its own")
def test_t9_interrupted_check_leaves_no_folder(tmp_path):
    # the signal goes to the parent only if that is check.sh, never to the test run
    stub = """\
        echo "$TMPDIR"
        case $(ps -o command= -p $PPID) in
            *scripts/check.sh*) kill -TERM $PPID ;;
        esac
        """
    rc, out, _err, _work = run_check(tmp_path, stub)
    assert rc == 143
    assert not check_folder(out[0]).exists()


@pytest.mark.skipif(not MACOS, reason="only macOS gets a folder of its own")
@pytest.mark.parametrize("answer", ["exit 1", ":", "echo VICTIM", "echo VICTIM; exit 1"])
def test_t9_without_a_new_folder_nothing_runs(tmp_path, answer):
    victim = tmp_path / "victim"  # what a wrong removal would hit: only ever below tmp_path
    victim.mkdir()
    (victim / "file").write_text("x")
    fake = tmp_path / "bin" / "mktemp"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\n{answer.replace('VICTIM', str(victim))}\n")
    fake.chmod(0o755)
    path = f"{fake.parent}:{child_env()['PATH']}"
    rc, out, _err, _work = run_check(tmp_path, "echo ran\n", PATH=path)
    assert rc != 0 and out == []
    assert (victim / "file").read_text() == "x"


# --- S2 rows T5, T5b, T6, T11, T12 -------------------------------------------------------------

WORKFLOWS = ROOT / ".github" / "workflows"
TIER_YML = (WORKFLOWS / "tier.yml").read_text() if (WORKFLOWS / "tier.yml").exists() else ""


def run_block(text: str) -> str:
    """The body of the first `run: |` block (lines indented deeper than the key)."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "run: |":
            indent = len(line) - len(line.lstrip())
            body = []
            for nxt in lines[i + 1 :]:
                if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                    break
                body.append(nxt.strip())
            return "\n".join(body)
    raise AssertionError("no run: | block")


def test_t5_tier_workflow_structure():
    text = TIER_YML
    assert "name: tier" in text
    assert re.search(r"types:\s*\[[^\]]*\bedited\b[^\]]*\]", text)
    assert "pull_request:" in text
    assert "permissions:\n  contents: read" in text
    assert "shell: bash" in text
    assert "PR_BODY: ${{ github.event.pull_request.body }}" in text
    assert "fetch-depth: 0" in text
    assert re.search(r"^    timeout-minutes: 5$", text, re.MULTILINE)
    assert "persist-credentials: false" in text
    block = run_block(text)
    assert "${{" not in block
    assert "refs/remotes/origin/main" in block
    assert "python3 -I" in block
    assert "core.fsmonitor=false" in block
    assert "GITHUB_STEP_SUMMARY" in block


def test_t5_ci_yml_has_no_tier_job_and_no_edited():
    text = (ROOT / ".github/workflows/ci.yml").read_text()
    assert not re.search(r"^  tier:", text, re.MULTILINE)
    assert "edited" not in text
    assert "tier.py" not in text
    assert re.search(r"^  checks:", text, re.MULTILINE)


def test_t5_body_only_travels_through_env():
    for line in TIER_YML.splitlines():
        if "github.event.pull_request.body" in line:
            assert line.strip().startswith("PR_BODY:")


def test_actions_pinned():
    files = sorted(WORKFLOWS.glob("*.yml"))
    assert files
    assert "tier.yml" in {f.name for f in files}
    total = 0
    for f in files:
        for line in read(f".github/workflows/{f.name}").splitlines():
            if "uses:" in line:
                total += 1
                assert re.search(r"@[0-9a-f]{40}\s*$", line.rstrip()), (f.name, line)
    assert total >= 3


GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def tier_env(tmp_path, body: str = "") -> dict[str, str]:
    bindir = tmp_path / "pybin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    env = child_env(GITHUB_STEP_SUMMARY=str(tmp_path / "summary.md"), PR_BODY=body, **GIT_ENV)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    return env


def g(repo, *args):
    ok = run_group(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        env=child_env(**GIT_ENV),
        cwd=repo,
        timeout=30,
    )
    assert ok[0] == 0, ok[2]
    return ok[1].strip()


def tier_repo(tmp_path, *, tier_on_main: bool):
    """main has the real tier.py (or none); branch pr adds x.py; a tag origin/main shadows it."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    g(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("a")
    if tier_on_main:
        shutil.copy(SCRIPTS / "tier.py", repo / "scripts" / "tier.py")
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", "base")
    base = g(repo, "rev-parse", "HEAD")
    g(repo, "update-ref", "refs/remotes/origin/main", base)
    # a decoy commit whose tier.py always prints LIGHT, tagged with the short name
    g(repo, "checkout", "-q", "-b", "decoy")
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "tier.py").write_text("print('LIGHT')\n")
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", "decoy")
    g(repo, "tag", "origin/main")
    g(repo, "checkout", "-q", "-b", "pr", base)
    (repo / "x.py").write_text("print(1)")
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", "change")
    return repo


def run_tier_step(tmp_path, repo, body=""):
    # `-eo pipefail` is hardcoded because that is what GitHub runs for `shell: bash`;
    # test_t5_tier_workflow_structure pins `shell: bash`.
    block = run_block(TIER_YML)
    return run_group(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", block],
        env=tier_env(tmp_path, body),
        cwd=repo,
        timeout=60,
    )


def test_t6_full_ref_beats_shadowing_tag(tmp_path):
    repo = tier_repo(tmp_path, tier_on_main=True)
    rc, out, err = run_tier_step(tmp_path, repo)
    assert rc == 0, err
    assert out.splitlines()[0] == "HIGH"
    assert (tmp_path / "summary.md").read_text().splitlines()[0] == "HIGH"


def test_t6_light_claim_fails_the_step(tmp_path):
    repo = tier_repo(tmp_path, tier_on_main=True)
    rc, _out, err = run_tier_step(tmp_path, repo, body="Tier: LIGHT")
    assert rc == 3
    assert "declared Tier: LIGHT but the changed files are HIGH" in err


def test_t6_body_with_shell_metacharacters_runs_nothing(tmp_path):
    repo = tier_repo(tmp_path, tier_on_main=True)
    mark = tmp_path / "pwned"
    body = f"$(touch {mark})\n`touch {mark}`\n'; touch {mark}; '"
    rc, _out, _err = run_tier_step(tmp_path, repo, body=body)
    assert rc == 0
    assert not mark.exists()


def test_t6_missing_tier_py_on_main_fails(tmp_path):
    repo = tier_repo(tmp_path, tier_on_main=False)
    rc, _out, _err = run_tier_step(tmp_path, repo)
    assert rc != 0


def test_t11_pr_template_has_one_tier_line():
    text = (ROOT / ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    tier_lines = [line for line in text.splitlines() if line.startswith("Tier:")]
    assert tier_lines == ["Tier: HIGH"]
    assert "paste the output" not in text.lower()


def test_t12_docs_carry_no_stale_merge_or_tier_text():
    files = ["CONTRIBUTING.md", "AGENTS.md", "CLAUDE.md", ".github/PULL_REQUEST_TEMPLATE.md"]
    for rel in files:
        text = (ROOT / rel).read_text().lower()
        for stale in ("merge --auto", "auto-merge", "tier.py origin/main"):
            assert stale not in text, (rel, stale)
    agents = (ROOT / "AGENTS.md").read_text().splitlines()
    assert (
        "- The `tier` check computes the tier of a change with `main`'s `scripts/tier.py`. "
        "Put the line `Tier: HIGH` or `Tier: LIGHT` in the PR text; the check fails if you "
        "write `Tier: LIGHT` and the changed files are HIGH." in agents
    )
    contributing = (ROOT / "CONTRIBUTING.md").read_text()
    assert "Tier: HIGH" in contributing
    assert "Tier: LIGHT" in contributing
