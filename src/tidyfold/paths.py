"""Location decisions: inside-checks, plugin cache, data directory."""

import os
import stat
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

PLUGIN_SUBDIRS = ("cache", "marketplaces")


class UnsafeDataRoot(Exception):
    pass


def is_within(inner: Path, outer: Path) -> bool:
    """True if inner is outer or below it, decided by (st_dev, st_ino) chain.

    Raises OSError for missing or dangling paths (fail closed).
    """
    r = os.path.realpath(inner, strict=True)
    o = os.path.realpath(outer, strict=True)
    st = os.stat(o)
    target = (st.st_dev, st.st_ino)
    cur = r
    while True:
        s = os.stat(cur)
        if (s.st_dev, s.st_ino) == target:
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def existing_parent(p: Path) -> Path:
    """Nearest existing ancestor of a normalized absolute path (or p itself)."""
    if not p.is_absolute() or os.path.normpath(p) != str(p) or ".." in p.parts:
        raise ValueError(f"not a normalized absolute path: {p}")
    cur = p
    while not os.path.lexists(cur):
        cur = cur.parent
    return cur


def claude_dirs(env: Mapping[str, str], home: Path) -> list[Path]:
    dirs = [home / ".claude"]
    cfg = env.get("CLAUDE_CONFIG_DIR", "")
    if cfg and os.path.isabs(cfg):
        dirs.append(Path(cfg))
    return dirs


def plugin_root(path: Path, home: Path, env: Mapping[str, str]) -> Path | None:
    """Plugin cache/marketplace root containing path (which must exist), else None."""
    for d in claude_dirs(env, home):
        for sub in PLUGIN_SUBDIRS:
            root = d / "plugins" / sub
            if root.exists() and is_within(path, root):
                return root
    return None


def _default_temp_dirs() -> list[Path]:
    return [
        Path(tempfile.gettempdir()),
        Path("/tmp"),
        Path("/private/tmp"),
        Path("/var/tmp"),
        Path("/private/var/folders"),
    ]


def data_root(
    env: Mapping[str, str],
    code_root: Path,
    home: Path,
    temp_dirs: Sequence[Path] | None = None,
) -> Path:
    if temp_dirs is None:
        temp_dirs = _default_temp_dirs()
    env_val = env.get("TIDYFOLD_DATA_DIR", "")
    from_env = bool(env_val)
    if from_env:
        if not os.path.isabs(env_val) or os.path.normpath(env_val) != env_val:
            raise UnsafeDataRoot("not absolute")
        result = Path(env_val)
    else:
        try:
            code_probe = existing_parent(code_root)
        except ValueError as e:
            raise UnsafeDataRoot(f"code root: {e}") from e
        if code_probe != code_root or not code_root.exists():
            raise UnsafeDataRoot("code root does not exist")
        if plugin_root(code_root, home, env):
            result = home / "tidyfold-data"
        else:
            result = code_root
    try:
        probe = existing_parent(result)
    except ValueError as e:
        raise UnsafeDataRoot("not absolute") from e
    if not probe.exists():
        raise UnsafeDataRoot("dangling")
    if plugin_root(probe, home, env):
        raise UnsafeDataRoot("plugin cache")
    if not from_env and any(is_within(probe, t) for t in temp_dirs if t.exists()):
        raise UnsafeDataRoot("temp dir")
    return result


def ensure_data_root(root: Path) -> Path:
    """Create root and its data/runs subdirs (0700). Never chmods an existing root."""
    if not root.exists():
        os.makedirs(root, mode=0o700, exist_ok=True)
    for name in ("data", "runs"):
        sub = root / name
        try:
            st = os.lstat(sub)
        except FileNotFoundError:
            st = None
        if st is not None and not stat.S_ISDIR(st.st_mode):
            raise UnsafeDataRoot("not a directory")
        if st is None:
            sub.mkdir(mode=0o700)
        os.chmod(sub, 0o700)
    return root
