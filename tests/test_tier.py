"""Tests for scripts/tier.py (pure classify() plus the git path on a tiny temp repo)."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("tier", ROOT / "scripts" / "tier.py")
tier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tier)


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "docs/notes.md",
        "tests/test_x.py",
        "tests/sub/deep/helper.py",
        "src/tidyfold/view.py",
        "src/tidyfold/__main__.py",
        "LICENSE",
        ".github/PULL_REQUEST_TEMPLATE.md",
    ],
)
def test_light_rule(path):
    assert tier.classify([path]) == ("LIGHT", [])


def test_markdown_under_skills_is_high():
    level, why = tier.classify(["skills/x.md"])
    assert level == "HIGH"
    assert [p for p, _ in why] == ["skills/x.md"]


def test_unknown_new_file_is_high():
    level, why = tier.classify(["brand_new_thing.txt"])
    assert level == "HIGH"
    assert [p for p, _ in why] == ["brand_new_thing.txt"]


def test_datafs_is_high():
    assert tier.classify(["src/tidyfold/datafs.py"])[0] == "HIGH"


def test_mixed_lists_only_the_high_file():
    level, why = tier.classify(["README.md", "src/tidyfold/datafs.py", "tests/test_a.py"])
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
    assert len(lines) == 2 and lines[1].startswith("x.py  (")


def test_main_git_path_light(tmp_path, monkeypatch, capsys, _git_env):
    repo = make_repo(tmp_path)
    (repo / "README.md").write_text("b")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    monkeypatch.chdir(repo)
    assert tier.main(["main"]) == 0
    assert capsys.readouterr().out.splitlines() == ["LIGHT"]


def commit_all(repo, msg="change"):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


def test_plugin_markdown_is_high():
    level, why = tier.classify([".claude-plugin/commands/run.md"])
    assert level == "HIGH"
    assert [p for p, _ in why] == [".claude-plugin/commands/run.md"]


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
    assert capsys.readouterr().out.splitlines() == ["LIGHT"]


@pytest.mark.parametrize(
    "path",
    ["CLAUDE.md", "AGENTS.md", "CONTRIBUTING.md", "sub/CLAUDE.md", "sub/dir/AGENTS.md"],
)
def test_agent_docs_are_high(path):
    level, why = tier.classify([path])
    assert level == "HIGH"
    assert [p for p, _ in why] == [path]


@pytest.mark.parametrize(
    "path", ["Skills/x/SKILL.md", ".Claude-Plugin/commands/run.md", "claude.MD"]
)
def test_overrides_ignore_case(path):
    assert tier.classify([path])[0] == "HIGH"


def test_plain_docs_stay_light():
    assert tier.classify(["docs/notes.md"]) == ("LIGHT", [])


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
