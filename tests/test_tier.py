"""Tests for scripts/tier.py (pure classify() plus the git path on a tiny temp repo)."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("tier", ROOT / "scripts" / "tier.py")
tier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tier)


def test_unknown_new_file_is_high():
    level, why = tier.classify(["brand_new_thing.txt"])
    assert level == "HIGH"
    assert [p for p, _ in why] == ["brand_new_thing.txt"]


def test_datafs_is_high():
    assert tier.classify(["src/tidyfold/datafs.py"])[0] == "HIGH"


def test_mixed_lists_only_the_high_file():
    level, why = tier.classify(["CHANGELOG.md", "src/tidyfold/datafs.py", "LICENSE"])
    assert level == "HIGH"
    assert [p for p, _ in why] == ["src/tidyfold/datafs.py"]
    assert all(reason for _, reason in why)


def test_empty_is_light():
    assert tier.classify([]) == ("LIGHT", [])


@pytest.fixture
def _git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        timeout=30,
    )


def make_repo(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("a")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "side")
    return repo


def test_main_git_path_high(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    (repo / "README.md").write_text("b")
    (repo / "x.py").write_text("print(1)")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    monkeypatch.chdir(repo)
    assert tier.main(["main"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "HIGH"
    assert len(lines) == 3
    assert lines[1].startswith("README.md  (") and lines[2].startswith("x.py  (")


def test_main_git_path_light(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    (repo / "CHANGELOG.md").write_text("b")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    monkeypatch.chdir(repo)
    assert tier.main(["main"]) == 0
    assert capsys.readouterr().out.splitlines() == ["LIGHT"]


def commit_all(repo, msg="change"):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


def test_rename_lists_old_high_path(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    (repo / "src" / "tidyfold").mkdir(parents=True)
    (repo / "src" / "tidyfold" / "datafs.py").write_text("x = 1\n" * 20)
    git(repo, "checkout", "-q", "main")
    commit_all(repo, "add datafs")
    git(repo, "checkout", "-q", "-b", "ren")
    git(repo, "mv", "src/tidyfold/datafs.py", "notes.md")
    commit_all(repo, "rename")
    monkeypatch.chdir(repo)
    assert tier.main(["main"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "HIGH"
    assert any(line.startswith("src/tidyfold/datafs.py  (") for line in lines[1:])


def test_delete_only_high_file(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    (repo / "x.py").write_text("print(1)")
    git(repo, "checkout", "-q", "main")
    commit_all(repo, "add x")
    git(repo, "checkout", "-q", "-b", "del")
    git(repo, "rm", "-q", "x.py")
    commit_all(repo, "delete")
    monkeypatch.chdir(repo)
    assert tier.main(["main"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "HIGH"
    assert lines[1].startswith("x.py  (")


def test_non_ascii_name_is_not_quoted(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests" / (chr(0xE4) + ".md")).write_text("a")
    commit_all(repo)
    monkeypatch.chdir(repo)
    assert tier.main(["main"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "HIGH"
    assert lines[1] == "tests/" + chr(0xE4) + ".md  (not on the LIGHT list)"


def test_plain_docs_are_high():
    assert tier.classify(["docs/notes.md"])[0] == "HIGH"


def test_option_injection_via_base_is_refused(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert tier.main(["--output=" + str(tmp_path / "pwn")]) == 2
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err.strip()
    assert list(tmp_path.glob("pwn*")) == []


def test_symlink_change_is_high(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    (repo / "notes.md").symlink_to("src/tidyfold/x.py")
    commit_all(repo)
    monkeypatch.chdir(repo)
    assert tier.main(["main"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "HIGH"
    assert lines[1] == "notes.md  (symlink or submodule)"


def test_non_utf8_name_does_not_raise(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    (repo / "blob.txt").write_text("a")
    sha = git(repo, "hash-object", "-w", "blob.txt").stdout.decode().strip()
    name = b"src/\xff.py"
    git(repo, "update-index", "--add", "--cacheinfo", b"100644," + sha.encode() + b"," + name)
    git(repo, "commit", "-q", "-m", "odd")
    monkeypatch.chdir(repo)
    assert tier.main(["main"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "HIGH"
    assert out[1].endswith("  (not on the LIGHT list)")


def test_main_bad_base_exits_2(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert tier.main(["no-such-ref"]) == 2
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err.strip()


# --- S2 rows T1-T4 ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["CHANGELOG.md", "LICENSE"])
def test_t1_exact_light_names(path):
    assert tier.classify([path]) == ("LIGHT", [])


@pytest.mark.parametrize(
    "path",
    [
        "docs/CHANGELOG.md",
        "changelog.md",
        "LICENSE.txt",
        "README.md",
        "tests/x.py",
        "CHANGELOG.md.bak",
    ],
)
def test_t1_near_misses_are_high(path):
    level, why = tier.classify([path])
    assert level == "HIGH"
    assert [p for p, _ in why] == [path]


def test_t2_light_set_is_exactly_two_names():
    assert tier.LIGHT_NAMES == frozenset({"CHANGELOG.md", "LICENSE"})
    assert not hasattr(tier, "HIGH_OVERRIDES")


def _high_repo(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "x.py").write_text("print(1)")
    commit_all(repo)
    return repo


def _light_repo(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "CHANGELOG.md").write_text("c")
    commit_all(repo)
    return repo


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("Tier: LIGHT", 3),
        ("intro\nTier: LIGHT\r\nmore", 3),
        ("Tier: HIGH", 0),
        ("no claim here", 0),
        ("Tier: LIGHTER", 0),
        (" Tier: LIGHT", 0),
        ("x Tier: LIGHT", 0),
        ("Tier: HIGH\nTier: LIGHT", 3),
        ("Tier: LIGHT\nTier: HIGH", 3),
    ],
)
def test_t3_claim_against_high(tmp_path, monkeypatch, capsys, _git_env, body, code):
    repo = _high_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PR_BODY", body)
    assert tier.main(["main"]) == code
    cap = capsys.readouterr()
    assert cap.out.splitlines()[0] == "HIGH"
    if code == 3:
        assert cap.err == "declared Tier: LIGHT but the changed files are HIGH\n"
    else:
        assert cap.err == ""


def test_t3_unset_body_is_no_claim(tmp_path, monkeypatch, capsys, _git_env):
    repo = _high_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.delenv("PR_BODY", raising=False)
    assert tier.main(["main"]) == 0
    assert capsys.readouterr().err == ""


def test_t3_light_claim_with_light_change_is_fine(tmp_path, monkeypatch, capsys, _git_env):
    repo = _light_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PR_BODY", "Tier: LIGHT")
    assert tier.main(["main"]) == 0
    cap = capsys.readouterr()
    assert cap.out.splitlines() == ["LIGHT"]
    assert cap.err == ""


def test_t4_extra_argument_exits_2(tmp_path, monkeypatch, capsys, _git_env):
    repo = _high_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert tier.main(["main", "other"]) == 2
    assert capsys.readouterr().out == ""


# --- code-gate minors: output lines cannot be forged or split ---------------------------------


@pytest.mark.parametrize(
    "name",
    ["::error title=x::y", "evil\nLIGHT\n", "x\r::warning::cr", "a\tb", "a\x7fb"],
)
def test_output_is_one_safe_line_per_path(tmp_path, monkeypatch, capsys, _git_env, name):
    repo = make_repo(tmp_path)
    (repo / name).write_text("a")
    commit_all(repo)
    monkeypatch.chdir(repo)
    assert tier.main(["main"]) == 0
    out = capsys.readouterr().out
    lines = out.split("\n")
    assert lines[-1] == ""
    lines = lines[:-1]
    assert len(lines) == 2
    assert lines[0] == "HIGH"
    assert not lines[1].startswith("::")
    assert "\r" not in out
    assert lines[1].endswith("  (not on the LIGHT list)")


def test_printable_keeps_surrogate_escape_and_plain_names():
    assert tier._printable("src/a.py") == "src/a.py"
    assert tier._printable("b\udcffc") == "b\\udcffc"
    assert tier._printable(":x") == "\\x3ax"
    assert tier._printable("a:b") == "a:b"
    assert tier._printable("a\x00b\tc\nd\re\x1f\x7f") == "a\\x00b\\x09c\\x0ad\\x0de\\x1f\\x7f"


def test_printable_pins_the_c1_range():
    for code in ("80", "85", "9f"):
        assert tier._printable(f"a{chr(int(code, 16))}b") == f"a\\x{code}b"
    assert tier._printable("a\xa0b") == "a\xa0b"


@pytest.mark.parametrize(
    ("name", "want"),
    [
        (" ::error::x", " \\x3a:error\\x3a:x"),
        ("\xa0::warning::y", "\xa0\\x3a:warning\\x3a:y"),
        ("a::b", "a\\x3a:b"),
        ("a:::b", "a\\x3a\\x3a:b"),
        ("a:b", "a:b"),
    ],
)
def test_printable_has_no_double_colon(name, want):
    assert tier._printable(name) == want
    assert "::" not in tier._printable(name)
