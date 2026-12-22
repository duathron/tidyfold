"""Tests for the session-level isolation guard in conftest.py."""

import os
import pwd
import textwrap
from pathlib import Path

import conftest
import pytest

CONFTEST_TEXT = Path(conftest.__file__).read_text()
JSONTRAP_TEXT = (Path(conftest.__file__).parent / "jsontrap.py").read_text()  # conftest imports it
REPO = Path(conftest.__file__).resolve().parents[1]


def test_home_is_isolated(tmp_path):
    assert Path(os.environ["HOME"]) == tmp_path / "home"
    assert (tmp_path / "home").is_dir()


def test_data_dir_env_is_isolated(tmp_path):
    assert Path(os.environ["TIDYFOLD_DATA_DIR"]) == tmp_path / "data"
    assert (tmp_path / "data").is_dir()


def test_watched_dirs_default(monkeypatch):
    monkeypatch.delenv("TIDYFOLD_TEST_REPO_ROOT", raising=False)
    monkeypatch.delenv("TIDYFOLD_TEST_REAL_HOME", raising=False)
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert conftest.watched_dirs() == [
        REPO / "data",
        REPO / "runs",
        real_home / "tidyfold-data",
        real_home / "Library" / "Application Support" / "tidyfold",
        real_home / ".local" / "state" / "tidyfold",
    ]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    home = tmp_path / "realhome"
    repo.mkdir()
    home.mkdir()
    monkeypatch.setenv("TIDYFOLD_TEST_REPO_ROOT", str(repo))
    monkeypatch.setenv("TIDYFOLD_TEST_REAL_HOME", str(home))
    return repo, home


def _run(pytester, body):
    pytester.makeconftest(CONFTEST_TEXT)
    pytester.makepyfile(jsontrap=JSONTRAP_TEXT)
    pytester.makepyfile(test_planted=textwrap.dedent(body))
    return pytester.runpytest_subprocess(timeout=45)


def _assert_red(res):
    assert res.ret != 0
    res.stdout.fnmatch_lines(["*isolation: watched dir changed*"])


def test_write_to_watched_dir_fails(pytester, fake):
    repo, _ = fake
    (repo / "data").mkdir()
    res = _run(
        pytester,
        f"""
        from pathlib import Path
        def test_x():
            Path({str(repo / "data" / "leak.txt")!r}).write_text("x")
        """,
    )
    _assert_red(res)


LOCK_ROOT_RELS = ["Library/Application Support/tidyfold", ".local/state/tidyfold"]


@pytest.mark.parametrize("rel", LOCK_ROOT_RELS)
def test_write_to_lock_root_fails(pytester, fake, rel):
    _, home = fake
    target = home / rel
    assert target in conftest.watched_dirs()
    res = _run(
        pytester,
        f"""
        from pathlib import Path
        def test_x():
            p = Path({str(target / "runs" / "locks" / "private")!r})
            p.mkdir(parents=True)
            (p / "lock-1-2").write_text("x")
        """,
    )
    _assert_red(res)


def test_overwrite_detected(pytester, fake):
    _, home = fake
    d = home / "tidyfold-data"
    d.mkdir()
    (d / "f.txt").write_text("one")
    res = _run(
        pytester,
        f"""
        from pathlib import Path
        def test_x():
            Path({str(d / "f.txt")!r}).write_text("much longer")
        """,
    )
    _assert_red(res)


def test_clean_run_passes(pytester, fake):
    repo, _ = fake
    (repo / "data").mkdir()
    res = _run(
        pytester,
        """
        def test_x(tmp_path):
            (tmp_path / "ok.txt").write_text("x")
        """,
    )
    assert res.ret == 0


def test_new_file_in_runs(pytester, fake):
    repo, _ = fake
    (repo / "runs").mkdir()
    res = _run(
        pytester,
        f"""
        from pathlib import Path
        def test_x():
            Path({str(repo / "runs" / "n.txt")!r}).write_text("x")
        """,
    )
    _assert_red(res)


def test_deleted_file_in_data(pytester, fake):
    repo, _ = fake
    (repo / "data").mkdir()
    f = repo / "data" / "gone.txt"
    f.write_text("x")
    res = _run(
        pytester,
        f"""
        from pathlib import Path
        def test_x():
            Path({str(f)!r}).unlink()
        """,
    )
    _assert_red(res)


def test_new_file_in_subdir(pytester, fake):
    repo, _ = fake
    sub = repo / "data" / "sub"
    sub.mkdir(parents=True)
    res = _run(
        pytester,
        f"""
        from pathlib import Path
        def test_x():
            Path({str(sub / "n.txt")!r}).write_text("x")
        """,
    )
    _assert_red(res)


def test_mtime_change_detected(pytester, fake):
    _, home = fake
    d = home / "tidyfold-data"
    d.mkdir()
    f = d / "f.txt"
    f.write_text("same")
    res = _run(
        pytester,
        f"""
        import os
        def test_x():
            os.utime({str(f)!r}, ns=(1_000_000_000, 1_000_000_000))
        """,
    )
    _assert_red(res)


def test_dir_missing_at_start(pytester, fake):
    _, home = fake
    target = home / "tidyfold-data"
    res = _run(
        pytester,
        f"""
        from pathlib import Path
        def test_x():
            p = Path({str(target)!r})
            p.mkdir()
            (p / "x").write_text("x")
        """,
    )
    _assert_red(res)


def test_empty_dir_created(pytester, fake):
    repo, _ = fake
    (repo / "data").mkdir()
    res = _run(
        pytester,
        f"""
        import os
        def test_x():
            os.mkdir({str(repo / "data" / "empty")!r})
        """,
    )
    _assert_red(res)


def test_broken_symlink_created(pytester, fake):
    repo, _ = fake
    (repo / "data").mkdir()
    res = _run(
        pytester,
        f"""
        import os
        def test_x():
            os.symlink("/nonexistent-target", {str(repo / "data" / "lnk")!r})
        """,
    )
    _assert_red(res)


def test_missing_start_snapshot_fails(pytester, fake):
    pytester.makeconftest(CONFTEST_TEXT + "\n\ndef pytest_sessionstart(session):\n    pass\n")
    pytester.makepyfile(jsontrap=JSONTRAP_TEXT)
    pytester.makepyfile(test_planted="def test_x():\n    pass\n")
    res = pytester.runpytest_subprocess(timeout=45)
    assert res.ret != 0
    res.stdout.fnmatch_lines(["*isolation: no start snapshot*"])


def test_symlink_retarget_same_size_and_mtime(pytester, fake):
    repo, _ = fake
    d = repo / "data"
    d.mkdir()
    lnk = d / "lnk"
    os.symlink("/nonexistent-aaa", lnk)
    os.utime(lnk, ns=(1_000_000_000, 1_000_000_000), follow_symlinks=False)
    res = _run(
        pytester,
        f"""
        import os
        def test_x():
            p = {str(lnk)!r}
            os.unlink(p)
            os.symlink("/nonexistent-bbb", p)
            os.utime(p, ns=(1_000_000_000, 1_000_000_000), follow_symlinks=False)
        """,
    )
    _assert_red(res)
