import os
from pathlib import Path

import pytest

from tidyfold.paths import UnsafeDataRoot, data_root, existing_parent, is_within, plugin_root


def test_child_and_same(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    assert is_within(tmp_path / "a" / "b", tmp_path / "a")
    assert is_within(tmp_path / "a", tmp_path / "a")
    assert not is_within(tmp_path / "a", tmp_path / "a" / "b")


def test_string_prefix_sibling(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "bc").mkdir()
    assert not is_within(tmp_path / "a" / "bc", tmp_path / "a" / "b")


def test_symlink_inner(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / "a")
    assert is_within(tmp_path / "link" / "x", tmp_path / "a")


def test_missing_inner_raises(tmp_path):
    (tmp_path / "a").mkdir()
    with pytest.raises(OSError):
        is_within(tmp_path / "a" / "nope", tmp_path / "a")


def test_dangling_symlink_raises(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "d").symlink_to(tmp_path / "gone")
    with pytest.raises(OSError):
        is_within(tmp_path / "a" / "d", tmp_path / "a")


def test_missing_outer_raises(tmp_path):
    (tmp_path / "a").mkdir()
    with pytest.raises(OSError):
        is_within(tmp_path / "a", tmp_path / "nope")


def test_dotdot_inner_resolved(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert not is_within(tmp_path / "a" / ".." / "b", tmp_path / "a")


def test_case_variant(tmp_path):
    (tmp_path / "a" / "Child").mkdir(parents=True)
    upper = str(tmp_path / "a" / "CHILD")
    if not os.path.exists(upper):
        pytest.skip("case-sensitive volume")
    assert is_within(Path(upper), tmp_path / "a")


def test_existing_parent(tmp_path):
    (tmp_path / "a").mkdir()
    assert existing_parent(tmp_path / "a" / "new" / "deeper") == tmp_path / "a"
    assert existing_parent(tmp_path / "a") == tmp_path / "a"


def test_existing_parent_rejects(tmp_path):
    (tmp_path / "a").mkdir()
    with pytest.raises(ValueError):
        existing_parent(Path("rel"))
    with pytest.raises(ValueError):
        existing_parent(tmp_path / "a" / ".." / "b")


# --- Task 2 ---


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "fakehome"
    h.mkdir()
    return h


def _cache(home, *rest, sub="cache", d=".claude"):
    p = home / d / "plugins" / sub
    for r in rest:
        p = p / r
    p.mkdir(parents=True, exist_ok=True)
    return p


def test_env_path_used(tmp_path, home):
    d = tmp_path / "envdata"
    got = data_root({"TIDYFOLD_DATA_DIR": str(d)}, tmp_path / "repo", home, temp_dirs=())
    assert got == d


def test_env_empty_ignored(tmp_path, home):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert data_root({"TIDYFOLD_DATA_DIR": ""}, repo, home, temp_dirs=()) == repo


@pytest.mark.parametrize("bad", ["data", "~/x", "/a/../b", "/a//b", "/a/./b"])
def test_env_not_absolute(tmp_path, home, bad):
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(UnsafeDataRoot, match="not absolute"):
        data_root({"TIDYFOLD_DATA_DIR": bad}, repo, home, temp_dirs=())


def test_plugin_code_root_goes_to_home(home):
    code = _cache(home, "m", "tidyfold", "1.0")
    assert data_root({}, code, home, temp_dirs=()) == home / "tidyfold-data"


def test_checkout_code_root_itself(tmp_path, home):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert data_root({}, repo, home, temp_dirs=()) == repo


def test_default_temp_dirs_pinned(tmp_path, home):
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(UnsafeDataRoot, match="temp dir"):
        data_root({}, repo, home)
    d = tmp_path / "envdata"
    assert data_root({"TIDYFOLD_DATA_DIR": str(d)}, repo, home) == d


def test_temp_dirs_explicit(tmp_path, home):
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(UnsafeDataRoot, match="temp dir"):
        data_root({}, repo, home, temp_dirs=(repo,))
    assert data_root({"TIDYFOLD_DATA_DIR": str(repo)}, repo, home, temp_dirs=(repo,)) == repo


def test_env_into_plugin_cache(tmp_path, home):
    x = _cache(home, "x")
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(UnsafeDataRoot, match="plugin cache"):
        data_root({"TIDYFOLD_DATA_DIR": str(x)}, repo, home, temp_dirs=())


def test_env_into_plugin_cache_case_variant(tmp_path, home):
    x = _cache(home, "x")
    variant = home / ".Claude" / "Plugins" / "Cache" / "x"
    if not variant.exists():
        pytest.skip("case-sensitive volume")
    with pytest.raises(UnsafeDataRoot, match="plugin cache"):
        data_root({"TIDYFOLD_DATA_DIR": str(variant)}, tmp_path, home, temp_dirs=())
    assert x.exists()


def test_env_into_plugin_cache_symlinked_home(tmp_path):
    real = tmp_path / "real"
    x = _cache(real, "x")
    link = tmp_path / "linkhome"
    link.symlink_to(real)
    with pytest.raises(UnsafeDataRoot, match="plugin cache"):
        data_root({"TIDYFOLD_DATA_DIR": str(x)}, tmp_path, link, temp_dirs=())
    with pytest.raises(UnsafeDataRoot, match="plugin cache"):
        data_root(
            {"TIDYFOLD_DATA_DIR": str(link / ".claude/plugins/cache/x")},
            tmp_path,
            real,
            temp_dirs=(),
        )


def test_env_nonexisting_below_cache(tmp_path, home):
    x = _cache(home, "x")
    with pytest.raises(UnsafeDataRoot, match="plugin cache"):
        data_root({"TIDYFOLD_DATA_DIR": str(x / "new")}, tmp_path, home, temp_dirs=())


def test_env_dangling_symlink(tmp_path, home):
    d = tmp_path / "dang"
    d.symlink_to(tmp_path / "gone")
    with pytest.raises(UnsafeDataRoot, match="dangling"):
        data_root({"TIDYFOLD_DATA_DIR": str(d)}, tmp_path, home, temp_dirs=())


def test_relative_or_unnormalized_code_root(tmp_path, home):
    with pytest.raises(UnsafeDataRoot):
        data_root({}, Path("rel"), home, temp_dirs=())
    (tmp_path / "a").mkdir()
    with pytest.raises(UnsafeDataRoot):
        data_root({}, tmp_path / "a" / ".." / "a", home, temp_dirs=())


def test_data_root_claude_config_dir(tmp_path, home):
    cfg = tmp_path / "cfg"
    code = _cache(cfg, "m", "t", d=".")
    env = {"CLAUDE_CONFIG_DIR": str(cfg)}
    assert data_root(env, code, home, temp_dirs=()) == home / "tidyfold-data"


def test_plugin_root_marketplaces(home):
    p = _cache(home, "a", sub="marketplaces")
    assert plugin_root(p, home, {}) == home / ".claude" / "plugins" / "marketplaces"


def test_plugin_root_none(home):
    p = home / ".claude" / "projects" / "x"
    p.mkdir(parents=True)
    assert plugin_root(p, home, {}) is None


def test_plugin_root_config_dir_and_default(tmp_path, home):
    cfg = tmp_path / "cfg"
    a = _cache(cfg, "a", d=".")
    b = _cache(home, "b")
    env = {"CLAUDE_CONFIG_DIR": str(cfg)}
    assert plugin_root(a, home, env) == cfg / "plugins" / "cache"
    assert plugin_root(b, home, env) == home / ".claude" / "plugins" / "cache"


@pytest.mark.parametrize(("val", "sub"), [("", "."), ("rel", "rel")])
def test_plugin_root_config_dir_ignored(tmp_path, home, monkeypatch, val, sub):
    cwd = tmp_path / "cwd"
    q = cwd / sub / "plugins" / "cache" / "q"
    q.mkdir(parents=True)
    monkeypatch.chdir(cwd)
    assert plugin_root(q, home, {"CLAUDE_CONFIG_DIR": val}) is None


def test_data_root_missing_code_root(tmp_path, home):
    with pytest.raises(UnsafeDataRoot, match="code root does not exist"):
        data_root({}, tmp_path / "nope", home, temp_dirs=())
