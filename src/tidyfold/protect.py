"""What tidyfold may touch (D12-D15): decided by fixed rules from names and stat, never by a model.

`protection` judges one entry of a folder, `root_ok` judges a folder the user wants sorted.
No file is opened and no file content is read; folders are opened only to read the names in them.

Classes: NEVER (not touched), SKIP (not touched in this run), SYMLINK (moved as a link, never
followed), UNIT (moved as a whole, never opened to sort it), FREE.

Order of checks in `protection`; the first hit wins, and the safest class comes first:

1. NEVER by name and stat: hidden, app_container, other_device, other_owner, special_file,
   not_writable.
2. NEVER by looking into a folder: unreadable, changed (not the folder that was stat'ed).
   A cloud placeholder folder is never opened; a bundle or a protected pattern needs no look.
3. SKIP: loose_marker, unfinished_download, too_young.
4. SYMLINK.
5. UNIT: cloud_folder, marker (strong), bundle, protected_pattern, marker (weak).
6. FREE.

A category folder of the run (`category=True`) is a UNIT only by a strong marker (or as a cloud
placeholder): sorted project files in it must not lock it. It is never skipped as young or
unfinished: a move into it must not lock it either.
"""

import enum
import os
import pwd
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from tidyfold import icloud, names, paths
from tidyfold.view import UserError

STRONG_MARKERS = (".git", ".obsidian", ".hg", ".svn")
"""A folder that holds one of these is a repository or a vault: moved as a whole, and refused as
a target or below one."""

WEAK_MARKERS = (
    "package.json",
    "pyproject.toml",
    "setup.py",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "Gemfile",
    "composer.json",
    "Package.swift",
    "CMakeLists.txt",
    "Makefile",
    "pyvenv.cfg",
    ".venv",
    "node_modules",
)
"""A folder that holds one of these is a project: moved as a whole. A loose file with such a
name is left where it is."""

WEAK_MARKER_SUFFIXES = (".xcodeproj", ".xcworkspace", ".sln", ".csproj")
"""Like WEAK_MARKERS, matched by the end of the name."""

BUNDLE_SUFFIXES = (
    ".app",
    ".bundle",
    ".framework",
    ".plugin",
    ".kext",
    ".pkg",
    ".mpkg",
    ".rtfd",
    ".pages",
    ".numbers",
    ".key",
    ".xcodeproj",
    ".xcworkspace",
    ".photoslibrary",
    ".aplibrary",
    ".musiclibrary",
    ".tvlibrary",
    ".imovielibrary",
    ".fcpbundle",
    ".logicx",
    ".band",
    ".lrlibrary",
    ".lrdata",
    ".sparsebundle",
    ".scriv",
    ".vmwarevm",
    ".utm",
)
"""A folder with such a name is a macOS package: moved as a whole and never opened."""

DOWNLOAD_SUFFIXES = (".crdownload", ".part", ".partial", ".download", ".opdownload", ".!ut")
"""Unfinished downloads: skipped."""

EXACT_NODES = ("/", "/Users", "/home", "/Volumes")
"""Refused as a target themselves (also the home folder and every mount root)."""

SYSTEM_TREES = (
    "/System",
    "/Library",
    "/Applications",
    "/private",
    "/var",
    "/opt",
    "/usr",
    "/etc",
    "/bin",
    "/sbin",
    "/dev",
    "/proc",
    "/sys",
    "/run",
    "/boot",
    "/root",
)
"""Refused as a target with everything below. Exceptions: the user's own temp folder (below
/private or /var) and volumes mounted below /run/media. `~/Library` is refused too, except
iCloud Drive (`com~apple~CloudDocs`)."""

_DATA_VOLUME = "/System/Volumes/Data"
_MEDIA = "/run/media"


class Klass(enum.StrEnum):
    FREE = "free"
    UNIT = "unit"
    NEVER = "never"
    SYMLINK = "symlink"
    SKIP = "skip"


@dataclass(frozen=True)
class Verdict:
    klass: Klass
    reason: str = ""


REFUSALS = {
    "empty": "name the folder to sort",
    "missing": "the folder does not exist or cannot be reached",
    "not_folder": "the target is not a folder",
    "unreadable": "the folder or a folder above it cannot be read",
    "home": "the home folder itself cannot be sorted; choose a folder in it",
    "contains_home": "the folder contains the home folder",
    "system_folder": "system folders cannot be sorted",
    "mount_root": "a whole volume cannot be sorted; choose a folder on it",
    "library": "the Library folder cannot be sorted, except iCloud Drive",
    "tidyfold_folder": "the folder overlaps with tidyfold's own code or data",
    "plugin_folder": "the folder overlaps with a plugin folder",
    "hidden": "the folder or a folder above it is hidden",
    "app_container": "the folder belongs to an app's iCloud storage",
    "bundle": "the folder or a folder above it is a package",
    "unfinished_download": "the folder or a folder above it is an unfinished download",
    "cloud_folder": "the folder or a folder above it is not downloaded from the cloud",
    "marker": "the folder or a folder above it is a repository or a vault",
    "protected_pattern": "the folder or a folder above it is protected by protect_extra",
    "other_owner": "the folder belongs to another user",
    "not_writable": "the folder is not writable",
}


class RootRefused(UserError):
    """The folder cannot be sorted; `code` is a key of REFUSALS."""

    private_text = "the folder was refused"

    def __init__(self, code: str) -> None:
        super().__init__(REFUSALS[code])
        self.code = code


def _ends(name: str, suffixes: Sequence[str]) -> bool:
    return names.key(name).endswith(tuple(names.key(s) for s in suffixes))


def _one_of(name: str, wanted: Sequence[str]) -> bool:
    return names.key(name) in {names.key(w) for w in wanted}


def _weak(name: str) -> bool:
    return _one_of(name, WEAK_MARKERS) or _ends(name, WEAK_MARKER_SUFFIXES)


def _extra(name: str, extra: Sequence[str]) -> bool:
    """A protected name: equal to an entry (`Privat [alt]` is a name too) or matched by it."""
    key = names.key(name)
    return any(key == p or fnmatchcase(key, p) for p in map(names.key, extra))


def _homes() -> list[str]:
    """$HOME and the user database: a changed $HOME must not unprotect the containers."""
    homes = [os.path.expanduser("~")]
    try:
        homes.append(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        pass
    return homes


def _app_container(parent: os.stat_result, name: str, homes: Sequence[str]) -> bool:
    if names.key(name).startswith("icloud~"):
        return True
    if "~" not in name:
        return False
    for home in homes:
        try:
            mobile = os.stat(os.path.join(home, "Library", "Mobile Documents"))
        except FileNotFoundError:
            continue
        except OSError:
            return True  # cannot tell
        if os.path.samestat(parent, mobile):
            return True
    return False


def _listing(name: str, st: os.stat_result, parent_fd: int | None = None) -> list[str] | None:
    """Names in the folder `st` describes; None if `name` is now something else.

    Raises OSError if it cannot be opened (also: swapped for a link) or read.
    """
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        if not os.path.samestat(os.fstat(fd), st):
            return None
        return os.listdir(fd)
    finally:
        os.close(fd)


def _never(parent_fd: int, name: str, st: os.stat_result, root_dev: int) -> str:
    if name.startswith("."):
        return "hidden"
    if _app_container(os.fstat(parent_fd), name, _homes()):
        return "app_container"
    if st.st_dev != root_dev:
        return "other_device"
    if st.st_uid != os.geteuid():
        return "other_owner"
    mode = st.st_mode
    if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
        return "special_file"
    needed = stat.S_IWUSR | stat.S_IXUSR
    if stat.S_ISDIR(mode) and mode & needed != needed:
        return "not_writable"
    return ""


def protection(
    parent_fd: int,
    name: str,
    st: os.stat_result,
    *,
    root_dev: int,
    extra: Sequence[str],
    young_seconds: int,
    now: float,
    category: bool = False,
) -> Verdict:
    """Judge the entry `name` of the open folder `parent_fd`; `st` is its lstat.

    The order of the checks is in the module docstring.
    """
    reason = _never(parent_fd, name, st, root_dev)
    if reason:
        return Verdict(Klass.NEVER, reason)

    is_dir = stat.S_ISDIR(st.st_mode)
    bundle = is_dir and not category and _ends(name, BUNDLE_SUFFIXES)
    pattern = not category and _extra(name, extra)
    cloud = is_dir and icloud.of_stat(st).cloud
    inside: list[str] = []
    if is_dir and not (cloud or bundle or pattern):
        try:
            listed = _listing(name, st, parent_fd)
        except OSError:
            return Verdict(Klass.NEVER, "unreadable")
        if listed is None:
            return Verdict(Klass.NEVER, "changed")
        inside = listed

    if not is_dir and _weak(name):
        return Verdict(Klass.SKIP, "loose_marker")
    # a category folder is young after every file moved into it
    if not (category and is_dir):
        if _ends(name, DOWNLOAD_SUFFIXES):
            return Verdict(Klass.SKIP, "unfinished_download")
        if now - max(st.st_mtime, st.st_ctime) < young_seconds:
            return Verdict(Klass.SKIP, "too_young")

    if stat.S_ISLNK(st.st_mode):
        return Verdict(Klass.SYMLINK, "symlink")

    if cloud:
        return Verdict(Klass.UNIT, "cloud_folder")
    if any(_one_of(n, STRONG_MARKERS) for n in inside):
        return Verdict(Klass.UNIT, "marker")
    if bundle:
        return Verdict(Klass.UNIT, "bundle")
    if pattern:
        return Verdict(Klass.UNIT, "protected_pattern")
    if not category and any(_weak(n) for n in inside):
        return Verdict(Klass.UNIT, "marker")
    return Verdict(Klass.FREE)


def _short_form(real: str) -> str:
    """A path through the macOS data volume that is a firmlink, in its usual spelling."""
    if not real.startswith(_DATA_VOLUME + "/"):
        return real
    short = real.removeprefix(_DATA_VOLUME)
    try:
        if os.path.samestat(os.stat(short), os.stat(real)):
            return os.path.realpath(short, strict=True)
    except OSError:
        pass
    return real


def _within(inner: str, outer: str | os.PathLike[str]) -> bool:
    return os.path.exists(outer) and paths.is_within(Path(inner), Path(outer))


def _is(st: os.stat_result, path: str) -> bool:
    return os.path.exists(path) and os.path.samestat(st, os.stat(path))


def _own_temp(real: str) -> bool:
    temp = tempfile.gettempdir()
    return _within(real, temp) and os.stat(temp).st_uid == os.geteuid()


def _device(path: str) -> int:
    return os.lstat(path).st_dev


def _volume_root(path: str) -> bool:
    """True for "/" and for the top folder of a mounted volume (`path` is a real path)."""
    parent = os.path.dirname(path)
    return parent == path or _device(path) != _device(parent)


def _on_media(real: str) -> bool:
    """True if the nearest mount root of `real` is a volume at /run/media/<user>/<volume>."""
    cur = real
    while not os.path.ismount(cur) and cur != os.path.dirname(cur):
        cur = os.path.dirname(cur)
    return cur.startswith(_MEDIA + "/") and cur.removeprefix(_MEDIA + "/").count("/") >= 1


def _system(real: str) -> bool:
    for tree in SYSTEM_TREES:
        if not _within(real, tree):
            continue
        if tree in ("/private", "/var") and _own_temp(real):
            continue
        if tree == "/run" and _on_media(real):
            continue
        return True
    return False


def _node_refusal(real: str, st: os.stat_result, home: Path) -> str:
    """Rules about where the folder is. The home rules hold for every home of `_homes` too."""
    homes = [home, *map(Path, _homes())]
    if any(_is(st, str(h)) for h in homes):
        return "home"
    if any(_is(st, node) for node in EXACT_NODES):
        return "system_folder"
    if any(os.path.exists(h) and _within(str(h), real) for h in homes):
        return "contains_home"
    if _volume_root(real):
        return "mount_root"
    for h in homes:
        library = h / "Library"
        drive = library / "Mobile Documents" / "com~apple~CloudDocs"
        if _within(real, library) and not _within(real, drive):
            return "library"
    if _system(real):
        return "system_folder"
    return ""


def _overlaps(real: str, other: Path) -> bool:
    """True if one of the two folders is or lies in the other. `other` may not exist yet."""
    if other.exists():
        return _within(real, other) or _within(str(other), real)
    return _within(str(paths.existing_parent(other)), real)


def _own_refusal(
    real: str, data_root: Path | None, code_root: Path, home: Path, env: Mapping[str, str]
) -> str:
    """Rules that keep tidyfold and the plugins out of the target."""
    if not code_root.exists() or _overlaps(real, code_root):
        return "tidyfold_folder"
    if data_root is not None and _overlaps(real, data_root):
        return "tidyfold_folder"
    for base in paths.claude_dirs(env, home):
        for sub in paths.PLUGIN_SUBDIRS:
            root = base / "plugins" / sub
            if root.exists() and _overlaps(real, root):
                return "plugin_folder"
    return ""


def _chain_link_refusal(cur: str, home: Path, extra: Sequence[str]) -> str:
    """The target or one folder above it: hidden, container, package, protected or marker."""
    name = os.path.basename(cur)
    st = os.lstat(cur)
    if name.startswith("."):
        return "hidden"
    drive = os.path.join(home, "Library", "Mobile Documents", "com~apple~CloudDocs")
    parent = os.stat(os.path.dirname(cur))
    if not _is(st, drive) and _app_container(parent, name, [str(home), *_homes()]):
        return "app_container"
    if _ends(name, BUNDLE_SUFFIXES):
        return "bundle"
    if _ends(name, DOWNLOAD_SUFFIXES):
        return "unfinished_download"
    if icloud.of_stat(st).cloud:
        return "cloud_folder"
    if _extra(name, extra):
        return "protected_pattern"
    listed = _listing(cur, st)
    if listed is None:
        return "unreadable"
    if any(_one_of(n, STRONG_MARKERS) for n in listed):
        return "marker"
    return ""


def _volume_refusal(top: str, extra: Sequence[str]) -> str:
    """The top folder of the volume the target is on: protected, or a repository or vault."""
    if _extra(os.path.basename(top), extra):
        return "protected_pattern"
    listed = _listing(top, os.lstat(top))
    if listed is None:
        return "unreadable"
    if any(_one_of(n, STRONG_MARKERS) for n in listed):
        return "marker"
    return ""


def _chain_refusal(real: str, st: os.stat_result, home: Path, extra: Sequence[str]) -> str:
    """The target and every folder above it, up to home (excluded) or the volume's top folder.

    "/" itself is not looked at.
    """
    if st.st_uid != os.geteuid():
        return "other_owner"
    needed = stat.S_IWUSR | stat.S_IXUSR
    if st.st_mode & needed != needed:
        return "not_writable"
    home_st = os.stat(home)
    cur = real
    while True:
        reason = _chain_link_refusal(cur, home, extra)
        if reason:
            return reason
        cur = os.path.dirname(cur)
        if os.path.samestat(os.stat(cur), home_st):
            return ""
        if _volume_root(cur):
            return "" if cur == os.path.dirname(cur) else _volume_refusal(cur, extra)


def root_ok(
    path: str,
    *,
    data_root: Path | None,
    code_root: Path,
    home: Path,
    env: Mapping[str, str],
    extra: Sequence[str],
) -> tuple[str, tuple[int, int]]:
    """Real path and (dev, ino) of a folder that may be sorted, else `RootRefused`.

    All comparisons are by (dev, ino), so links, firmlinks and other spellings change nothing.
    """
    if path == "":  # realpath would answer with the current folder; Path("") is Path(".")
        raise RootRefused("empty")
    try:
        real = _short_form(os.path.realpath(path, strict=True))
        st = os.stat(real)
    except (OSError, ValueError):
        raise RootRefused("missing") from None
    if not stat.S_ISDIR(st.st_mode):
        raise RootRefused("not_folder")
    try:
        reason = (
            _node_refusal(real, st, home)
            or _own_refusal(real, data_root, code_root, home, env)
            or _chain_refusal(real, st, home, extra)
        )
    except (OSError, ValueError):
        raise RootRefused("unreadable") from None
    if reason:
        raise RootRefused(reason)
    return real, (st.st_dev, st.st_ino)
