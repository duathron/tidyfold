"""protect: what may be touched. Real folders in tmp_path; system paths are only looked at."""

import os
import pwd
import socket
import sys
import tempfile
import time
from pathlib import Path

import pytest

from tidyfold import icloud, protect, view
from tidyfold.protect import Klass, RootRefused, Verdict

FREE = Verdict(Klass.FREE, "")
# Literal on purpose: a suffix dropped from the module constant must turn a test red.
BUNDLES = [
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
]
DOWNLOADS = [".crdownload", ".part", ".partial", ".download", ".opdownload", ".!ut"]
STRONG = [".git", ".obsidian", ".hg", ".svn"]
WEAK = [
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
    "App.xcodeproj",
    "App.xcworkspace",
    "App.sln",
    "App.csproj",
]


def judge(path: Path, **kw) -> Verdict:
    st = os.lstat(path)
    args = {"root_dev": st.st_dev, "extra": (), "young_seconds": 0, "now": time.time() + 5}
    args.update(kw)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        return protect.protection(fd, path.name, st, **args)
    finally:
        os.close(fd)


def folder(base: Path, *parts: str) -> Path:
    p = base.joinpath(*parts)
    p.mkdir(parents=True, exist_ok=True)
    return p


def file(base: Path, name: str) -> Path:
    p = base / name
    p.write_text("x")
    return p


@pytest.fixture
def box(tmp_path):
    return folder(tmp_path, "box")


@pytest.fixture
def cloud(monkeypatch):
    """Paths added to the returned set look like cloud placeholders."""
    inodes: set[int] = set()
    real = icloud.of_stat
    monkeypatch.setattr(
        icloud, "of_stat", lambda st: icloud.Status.CLOUD if st.st_ino in inodes else real(st)
    )
    return lambda path: inodes.add(os.lstat(path).st_ino)


# --- protection ---------------------------------------------------------------------------


def test_plain_file_and_folder_are_free(box):
    assert judge(file(box, "a.txt")) == FREE
    assert judge(folder(box, "d")) == FREE


def test_hidden(box):
    assert judge(file(box, ".secret")) == Verdict(Klass.NEVER, "hidden")
    assert judge(folder(box, ".git")) == Verdict(Klass.NEVER, "hidden")


def test_other_owner(box, monkeypatch):
    f = file(box, "a")
    me = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: me + 1)
    assert judge(f) == Verdict(Klass.NEVER, "other_owner")


def test_other_device(box):
    f = file(box, "a")
    assert judge(f, root_dev=os.lstat(f).st_dev + 1) == Verdict(Klass.NEVER, "other_device")


def test_fifo_and_socket(box, monkeypatch):
    os.mkfifo(box / "pipe")
    monkeypatch.chdir(box)  # socket paths are short
    with socket.socket(socket.AF_UNIX) as s:
        s.bind("sock")
        assert judge(box / "sock") == Verdict(Klass.NEVER, "special_file")
    assert judge(box / "pipe") == Verdict(Klass.NEVER, "special_file")


@pytest.mark.parametrize("mode", [0o500, 0o600])
def test_folder_not_writable(box, mode):
    d = folder(box, "d")
    d.chmod(mode)
    try:
        assert judge(d) == Verdict(Klass.NEVER, "not_writable")
    finally:
        d.chmod(0o700)


def test_read_only_file_is_free(box):
    f = file(box, "a")
    f.chmod(0o400)
    assert judge(f) == FREE


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_unreadable_folder_beats_skip(box):
    d = folder(box, "d.part")
    d.chmod(0o300)
    try:
        assert judge(d, young_seconds=999) == Verdict(Klass.NEVER, "unreadable")
    finally:
        d.chmod(0o700)


def test_folder_swapped_for_link(box):
    d = folder(box, "d")
    other = folder(box, "other")
    st = os.lstat(d)
    d.rename(box / "aside")
    d.symlink_to(other)
    fd = os.open(box, os.O_RDONLY)
    try:
        got = protect.protection(
            fd, "d", st, root_dev=st.st_dev, extra=(), young_seconds=0, now=time.time() + 5
        )
    finally:
        os.close(fd)
    assert got == Verdict(Klass.NEVER, "unreadable")


def test_folder_swapped_for_folder(box):
    d = folder(box, "d")
    st = os.lstat(d)
    d.rename(box / "aside")
    d.mkdir()
    fd = os.open(box, os.O_RDONLY)
    try:
        got = protect.protection(
            fd, "d", st, root_dev=st.st_dev, extra=(), young_seconds=0, now=time.time() + 5
        )
    finally:
        os.close(fd)
    assert got == Verdict(Klass.NEVER, "changed")


def test_app_container_by_parent_identity(tmp_path):
    mobile = folder(tmp_path, "home", "Library", "Mobile Documents")
    assert judge(folder(mobile, "ABC~com~x")) == Verdict(Klass.NEVER, "app_container")
    assert judge(folder(mobile, "plain")) == FREE
    assert judge(folder(tmp_path, "elsewhere", "ABC~com~x")) == FREE


def test_app_container_through_user_database(tmp_path, monkeypatch):
    mobile = folder(tmp_path, "real", "Library", "Mobile Documents")
    entry = type("E", (), {"pw_dir": str(tmp_path / "real")})
    monkeypatch.setattr(protect.pwd, "getpwuid", lambda uid: entry)
    assert judge(folder(mobile, "ABC~com~x")) == Verdict(Klass.NEVER, "app_container")


def test_app_container_name_anywhere(box):
    assert judge(folder(box, "iCloud~md~obsidian")) == Verdict(Klass.NEVER, "app_container")
    assert judge(folder(box, "a~b")) == FREE


def test_symlink(box):
    (box / "l").symlink_to(folder(box, "d"))
    assert judge(box / "l") == Verdict(Klass.SYMLINK, "symlink")
    (box / "dangling").symlink_to(box / "nowhere")
    assert judge(box / "dangling") == Verdict(Klass.SYMLINK, "symlink")


@pytest.mark.parametrize("suffix", DOWNLOADS)
def test_unfinished_download(box, suffix):
    expected = Verdict(Klass.SKIP, "unfinished_download")
    assert judge(file(box, "a" + suffix.upper())) == expected
    assert judge(folder(box, "b" + suffix)) == expected


def test_young(box):
    f = file(box, "a")
    st = os.lstat(f)
    newest = max(st.st_mtime, st.st_ctime)
    young = Verdict(Klass.SKIP, "too_young")
    assert judge(f, young_seconds=120, now=newest + 119) == young
    assert judge(f, young_seconds=120, now=newest + 121) == FREE


def test_young_by_ctime_and_by_mtime(box):
    f = file(box, "a")
    now = time.time()
    young = Verdict(Klass.SKIP, "too_young")
    os.utime(f, (now - 9999, now - 9999))  # old mtime, new ctime
    assert judge(f, young_seconds=120, now=now + 1) == young
    os.utime(f, (now + 9999, now + 9999))  # a clock in the future
    assert judge(f, young_seconds=0, now=now + 1) == young


@pytest.mark.parametrize("marker", STRONG)
def test_strong_marker(box, marker):
    d = folder(box, "d")
    folder(d, marker)
    assert judge(d) == Verdict(Klass.UNIT, "marker")
    assert judge(d, category=True) == Verdict(Klass.UNIT, "marker")


def test_git_file_is_a_marker(box):
    d = folder(box, "d")
    file(d, ".git")
    assert judge(d) == Verdict(Klass.UNIT, "marker")


@pytest.mark.parametrize("marker", [*WEAK, "MAKEFILE"])
def test_weak_marker(box, marker):
    d = folder(box, "d")
    file(d, marker)
    assert judge(d) == Verdict(Klass.UNIT, "marker")
    assert judge(d, category=True) == FREE


@pytest.mark.parametrize("name", ["package.json", "pyproject.toml", "Cargo.toml", "x.sln"])
def test_loose_marker_file_is_left_alone(box, name):
    assert judge(file(box, name)) == Verdict(Klass.SKIP, "loose_marker")


def test_marker_folder_entry_is_not_a_loose_file(box):
    assert judge(folder(box, "node_modules")) == FREE


@pytest.mark.parametrize("suffix", BUNDLES)
def test_bundle_is_unit_and_not_opened(box, suffix, monkeypatch):
    d = folder(box, "X" + suffix.upper())
    monkeypatch.setattr(protect, "_listing", lambda *a: pytest.fail("opened"))
    assert judge(d) == Verdict(Klass.UNIT, "bundle")


def test_bundle_suffix_on_file_is_free(box):
    assert judge(file(box, "server.key")) == FREE


def test_bundle_in_category_mode_is_free(box):
    assert judge(folder(box, "Cat.app"), category=True) == FREE


def test_extra(box):
    d = folder(box, "Steuer-2024")
    f = file(box, "steuer.txt")
    expected = Verdict(Klass.UNIT, "protected_pattern")
    assert judge(d, extra=("STEUER*",)) == expected
    assert judge(f, extra=("other", "steuer*")) == expected
    assert judge(d, extra=("tax*",)) == FREE
    assert judge(d, extra=("STEUER*",), category=True) == FREE


def test_cloud_folder_is_never_opened(box, cloud, monkeypatch):
    d = folder(box, "d")
    cloud(d)
    monkeypatch.setattr(protect, "_listing", lambda *a: pytest.fail("opened"))
    assert judge(d) == Verdict(Klass.UNIT, "cloud_folder")
    assert judge(d, category=True) == Verdict(Klass.UNIT, "cloud_folder")


def test_order_never_skip_symlink_unit(box):
    young = {"young_seconds": 999}
    assert judge(file(box, ".a.part"), **young) == Verdict(Klass.NEVER, "hidden")
    (box / "l").symlink_to(box / "nowhere")
    assert judge(box / "l", **young) == Verdict(Klass.SKIP, "too_young")
    (box / "l.part").symlink_to(box / "nowhere")
    assert judge(box / "l.part") == Verdict(Klass.SKIP, "unfinished_download")
    d = folder(box, "d")
    file(d, "Makefile")
    assert judge(d, **young) == Verdict(Klass.SKIP, "too_young")


def test_protection_opens_no_file(box, monkeypatch):
    f = file(box, "package.json")
    fd = os.open(box, os.O_RDONLY)
    monkeypatch.setattr(os, "open", lambda *a, **k: pytest.fail("opened"))
    st = os.lstat(f)
    try:
        protect.protection(fd, f.name, st, root_dev=st.st_dev, extra=(), young_seconds=0, now=0)
    finally:
        os.close(fd)


# --- root_ok ------------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path):
    home = folder(tmp_path, "home")
    code = folder(tmp_path, "code")
    data = folder(tmp_path, "data")

    def ok(path, **kw):
        args = {"data_root": data, "code_root": code, "home": home, "env": {}, "extra": ()}
        args.update(kw)
        return protect.root_ok(os.fspath(path), **args)

    def refused(path, **kw) -> str:
        with pytest.raises(RootRefused) as e:
            ok(path, **kw)
        assert str(e.value) == protect.REFUSALS[e.value.code]
        return e.value.code

    return type("W", (), {"home": home, "code": code, "data": data, "tmp": tmp_path})(), ok, refused


def test_accepted_folders(world):
    w, ok, _ = world
    for name in ("Desktop", "Documents", "Downloads"):
        d = folder(w.home, name)
        st = os.stat(d)
        assert ok(d) == (os.path.realpath(d), (st.st_dev, st.st_ino))


def test_link_resolves_to_real_path(world):
    w, ok, _ = world
    d = folder(w.home, "Downloads")
    (w.home / "l").symlink_to(d)
    assert ok(w.home / "l")[0] == os.path.realpath(d)


def test_refusal_is_a_user_error(world):
    _w, _, _ = world
    e = RootRefused("home")
    assert isinstance(e, view.UserError)
    assert e.private_text == "the folder was refused"


def test_empty_missing_and_file(world):
    w, _, refused = world
    assert refused("") == "empty"
    assert refused(w.home / "nope") == "missing"
    assert refused(Path("a\0b")) == "missing"
    assert refused(file(w.home, "f")) == "not_folder"


def test_dot_is_the_current_folder_and_judged_like_it(world, monkeypatch):
    w, ok, refused = world
    d = folder(w.home, "Downloads")
    monkeypatch.chdir(d)
    st = os.stat(d)
    assert ok(".") == (os.path.realpath(d), (st.st_dev, st.st_ino))
    monkeypatch.chdir(w.home)
    assert refused(".") == "home"
    assert refused("") == "empty"


def test_home_and_above(world):
    w, _, refused = world
    assert refused(w.home) == "home"
    (w.tmp / "h").symlink_to(w.home)
    assert refused(w.tmp / "h") == "home"
    assert refused(w.tmp) == "contains_home"


@pytest.mark.parametrize("node", ["/", "/Users", "/home", "/Volumes"])
def test_exact_nodes(world, node):
    _, _, refused = world
    expected = "system_folder" if os.path.isdir(node) else "missing"
    assert refused(Path(node)) == expected


def test_shipped_nodes():
    assert protect.EXACT_NODES == ("/", "/Users", "/home", "/Volumes")
    assert sorted(protect.SYSTEM_TREES) == sorted(
        [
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
        ]
    )


@pytest.mark.parametrize(
    "path", ["/System", "/usr/bin", "/usr", "/etc", "/bin", "/dev", "/Library", "/Applications"]
)
def test_system_paths(world, path):
    _, _, refused = world
    if not os.path.isdir(path):
        assert refused(Path(path)) == "missing"
        return
    assert refused(Path(path)) in ("system_folder", "mount_root")


def test_system_tree_refuses_below(world, monkeypatch):
    w, ok, refused = world
    d = folder(w.tmp, "sys", "a", "b")
    assert ok(d)
    monkeypatch.setattr(protect, "SYSTEM_TREES", (str(w.tmp / "sys"),))
    assert refused(d) == "system_folder"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS temp folders lie below /private")
def test_only_the_own_temp_folder_is_exempt(world, monkeypatch):
    w, ok, refused = world
    d = folder(w.home, "Downloads")
    assert ok(d)
    monkeypatch.setattr(tempfile, "tempdir", str(folder(w.tmp, "othertemp")))
    assert refused(d) == "system_folder"


def test_temp_folder_of_another_owner_is_not_exempt(world, monkeypatch):
    w, _, _ = world
    real = os.path.realpath(w.tmp)
    monkeypatch.setattr(tempfile, "tempdir", real)
    assert protect._own_temp(real)
    me = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: me + 1)
    assert not protect._own_temp(real)


@pytest.mark.parametrize(
    ("mount", "exempt"),
    [("/run/media/u/X", True), ("/run/media/u", False), ("/run", False), ("/run/other/u/X", False)],
)
def test_run_media(monkeypatch, mount, exempt):
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) == mount)
    assert protect._on_media(mount + "/sub") is exempt


@pytest.mark.parametrize(
    ("tree", "helper"), [("/private", "_own_temp"), ("/var", "_own_temp"), ("/run", "_on_media")]
)
def test_exemptions_belong_to_their_tree(monkeypatch, tree, helper):
    monkeypatch.setattr(protect, "_within", lambda inner, outer: outer == tree)
    monkeypatch.setattr(protect, "_own_temp", lambda real: False)
    monkeypatch.setattr(protect, "_on_media", lambda real: False)
    assert protect._system("/x")
    other = "_on_media" if helper == "_own_temp" else "_own_temp"
    monkeypatch.setattr(protect, other, lambda real: True)
    assert protect._system("/x")
    monkeypatch.setattr(protect, helper, lambda real: True)
    assert not protect._system("/x")


@pytest.mark.skipif(sys.platform != "darwin", reason="firmlinks are macOS")
def test_data_volume_spelling(world):
    w, ok, refused = world
    d = folder(w.home, "Downloads")
    long = Path("/System/Volumes/Data" + os.path.realpath(d))
    assert ok(long) == ok(d)
    assert refused(Path("/System/Volumes/Data" + os.path.realpath(w.home))) == "home"
    lib = folder(w.home, "Library", "x")
    assert refused(Path("/System/Volumes/Data" + os.path.realpath(lib))) == "library"
    for system in ("/System/Volumes/Data", "/System/Volumes/Data/private/etc"):
        assert refused(Path(system)) in ("system_folder", "mount_root")


def test_library_and_icloud_drive(world):
    w, ok, refused = world
    lib = folder(w.home, "Library")
    mobile = folder(lib, "Mobile Documents")
    drive = folder(mobile, "com~apple~CloudDocs")
    for d in (drive, folder(drive, "sub", "deeper")):
        assert ok(d)[0] == os.path.realpath(d)
    for d in (
        lib,
        mobile,
        folder(mobile, "iCloud~md~obsidian", "Documents"),
        folder(mobile, "ABC~com~x"),
        folder(lib, "CloudStorage", "Dropbox"),
    ):
        assert refused(d) == "library"
    (w.home / "l").symlink_to(folder(lib, "Caches"))
    assert refused(w.home / "l") == "library"


def test_app_container_outside_library(world):
    w, _, refused = world
    assert refused(folder(w.tmp, "iCloud~md~obsidian", "vault")) == "app_container"


def test_container_of_the_given_home(world):
    """`home` counts, also when $HOME and the user database say otherwise."""
    w, _, _ = world
    mobile = folder(w.tmp, "h2", "Library", "Mobile Documents")
    d = folder(mobile, "ABC~com~x")
    assert protect._chain_link_refusal(str(d), w.tmp / "h2", ()) == "app_container"


def test_mount_root(world, monkeypatch):
    w, ok, refused = world
    vol = folder(w.tmp, "vol")
    sub = folder(vol, "sub")
    volume(monkeypatch, vol)
    assert refused(vol) == "mount_root"
    assert ok(sub)


def test_own_folders(world):
    w, _, refused = world
    for d in (w.code, w.data, folder(w.code, "sub"), folder(w.data, "runs")):
        assert refused(d) == "tidyfold_folder"
    outer = folder(w.tmp, "outer")
    for key in ("code_root", "data_root"):
        assert refused(outer, **{key: folder(outer, "inside")}) == "tidyfold_folder"
    assert refused(outer, data_root=outer / "not" / "yet") == "tidyfold_folder"


def test_no_data_root_and_missing_code_root(world):
    w, ok, refused = world
    d = folder(w.home, "d")
    assert ok(d, data_root=None)
    assert refused(d, code_root=w.tmp / "gone") == "tidyfold_folder"


@pytest.mark.parametrize("sub", ["cache", "marketplaces"])
def test_plugin_folders(world, sub):
    w, ok, refused = world
    cfg = folder(w.tmp, "cfg")
    root = folder(cfg, "plugins", sub)
    env = {"CLAUDE_CONFIG_DIR": str(cfg)}
    for d in (root, folder(root, "p"), cfg):
        assert refused(d, env=env) == "plugin_folder"
    assert ok(root)  # not a config folder without the variable


@pytest.mark.parametrize("marker", STRONG)
def test_strong_marker_on_target_and_above(world, marker):
    w, _, refused = world
    repo = folder(w.home, "repo")
    folder(repo, marker)
    assert refused(repo) == "marker"
    assert refused(folder(repo, "a", "b")) == "marker"


def test_marker_in_home_has_no_effect(world):
    w, ok, _ = world
    folder(w.home, ".git")
    assert ok(folder(w.home, "Downloads"))


def test_loose_weak_markers_block_nothing(world):
    w, ok, _ = world
    down = folder(w.home, "Downloads")
    for name in WEAK:
        file(down, name)
    assert ok(down)
    assert ok(folder(down, "Software"))


@pytest.mark.parametrize(
    ("name", "code"),
    [(".hid", "hidden"), ("A.app", "bundle"), ("x.photoslibrary", "bundle"),
     ("d.download", "unfinished_download"), ("iCloud~x", "app_container")],
)  # fmt: skip
def test_names_on_target_and_above(world, name, code):
    w, _, refused = world
    d = folder(w.home, name)
    assert refused(d) == code
    assert refused(folder(d, "sub")) == code


def test_cloud_target_and_ancestor(world, cloud):
    w, _, refused = world
    d = folder(w.home, "d", "sub")
    cloud(d.parent)
    assert refused(d.parent) == "cloud_folder"
    assert refused(d) == "cloud_folder"


def test_target_owner_and_mode(world, monkeypatch):
    w, _, refused = world
    d = folder(w.home, "d")
    d.chmod(0o500)
    try:
        assert refused(d) == "not_writable"
    finally:
        d.chmod(0o700)
    me = os.geteuid()
    monkeypatch.setattr(protect, "_own_temp", lambda real: True)
    monkeypatch.setattr(os, "geteuid", lambda: me + 1)
    assert refused(d) == "other_owner"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_unreadable_ancestor(world):
    w, _, refused = world
    d = folder(w.home, "a", "b")
    d.parent.chmod(0o300)
    try:
        assert refused(d) == "unreadable"
    finally:
        d.parent.chmod(0o700)


@pytest.mark.parametrize("pattern", ["Downloads", "down*", "above", "ab?ve"])
def test_protect_extra_holds_for_the_target_and_above(world, pattern):
    w, ok, refused = world
    d = folder(folder(w.home, "above"), "Downloads")
    assert ok(d, extra=("elsewhere",))[0] == os.path.realpath(d)
    assert refused(d, extra=(pattern,)) == "protected_pattern"


def judged(parent: Path, name: str, **kw) -> Verdict:
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        args = {"root_dev": st.st_dev, "extra": (), "young_seconds": 0, "now": 2**40}
        args.update(kw)
        return protect.protection(fd, name, st, **args)
    finally:
        os.close(fd)


@pytest.mark.parametrize("name", ["Privat [alt]", "a[1]", "what?"])
def test_a_protected_name_is_protected_literally(world, name):
    w, ok, refused = world
    d = folder(w.home, name)
    assert ok(d, extra=("Privat alt",))
    assert refused(d, extra=(name,)) == "protected_pattern"
    assert judged(w.home, name, extra=(name,)) == Verdict(Klass.UNIT, "protected_pattern")


@pytest.mark.parametrize("name", ["Media", "x.download"])
def test_a_category_folder_that_was_just_written_is_free(world, name):
    w, _ok, _refused = world
    put = folder(w.home, name)
    file(put, "moved-in")
    young = {"young_seconds": 3600, "now": os.stat(put).st_mtime}
    assert judged(w.home, name, category=True, **young) == FREE
    assert judged(w.home, name, **young).klass is Klass.SKIP
    # only folders: a young loose file stays skipped
    file(w.home, "f")
    assert judged(w.home, "f", category=True, **young) == Verdict(Klass.SKIP, "too_young")
    # the other rules stay
    assert judged(w.home, name, category=True, extra=(), root_dev=-1).klass is Klass.NEVER
    folder(put, ".git")
    assert judged(w.home, name, category=True, **young) == Verdict(Klass.UNIT, "marker")


def test_a_container_that_cannot_be_judged_is_one(world, monkeypatch):
    w, _ok, _refused = world
    folder(w.home, "a~b")
    assert judged(w.home, "a~b") == FREE
    real = os.stat

    def stat(path, *args, **kw):
        if str(path).endswith("Mobile Documents"):
            raise PermissionError
        return real(path, *args, **kw)

    monkeypatch.setattr(os, "stat", stat)
    assert judged(w.home, "a~b") == Verdict(Klass.NEVER, "app_container")


def test_a_folder_swapped_while_its_chain_is_read_is_refused(world, monkeypatch):
    w, _ok, refused = world
    d = folder(w.home, "Downloads")
    monkeypatch.setattr(protect, "_listing", lambda *a: None)
    assert refused(d) == "unreadable"


def test_the_data_volume_spelling_is_shortened_only_for_the_same_folder(world, monkeypatch):
    w, _ok, _refused = world
    volume_root = folder(w.tmp, "dv")
    other = os.path.realpath(folder(w.tmp, "target"))
    twin = Path(os.path.realpath(volume_root) + other)
    twin.mkdir(parents=True)
    monkeypatch.setattr(protect, "_DATA_VOLUME", os.path.realpath(volume_root))
    assert protect._short_form(str(twin)) == str(twin)


def volume(monkeypatch, top: Path) -> None:
    """`top` and all below look like another device, as a mounted volume does."""
    real = protect._device
    inside = os.path.realpath(top)
    monkeypatch.setattr(
        protect,
        "_device",
        lambda p: -1 if p == inside or p.startswith(inside + os.sep) else real(p),
    )


@pytest.mark.parametrize("marker", [".git", ".obsidian"])
def test_a_repository_or_vault_at_the_top_of_a_volume(world, monkeypatch, marker):
    w, ok, refused = world
    top = folder(w.tmp, "vol")
    d = folder(folder(top, "a"), "b")
    volume(monkeypatch, top)
    assert refused(top) == "mount_root"
    assert ok(d)[0] == os.path.realpath(d)
    folder(top, marker)
    assert refused(d) == "marker"
    assert refused(d.parent) == "marker"


def test_the_top_of_a_volume_can_be_a_protected_name(world, monkeypatch):
    w, ok, refused = world
    top = folder(w.tmp, "vol")
    d = folder(top, "a")
    volume(monkeypatch, top)
    assert ok(d)
    assert refused(d, extra=("vol",)) == "protected_pattern"


def test_a_volume_top_that_changes_while_read_is_refused(world, monkeypatch):
    w, _ok, refused = world
    top = folder(w.tmp, "vol")
    d = folder(top, "a")
    volume(monkeypatch, top)
    real = protect._listing
    monkeypatch.setattr(
        protect,
        "_listing",
        lambda name, st, parent_fd=None: (
            None if name.endswith("vol") else real(name, st, parent_fd)
        ),
    )
    assert refused(d) == "unreadable"


def test_a_marker_above_the_volume_does_not_count(world, monkeypatch):
    w, ok, _ = world
    top = folder(w.tmp, "vol")
    d = folder(top, "a")
    folder(w.tmp, ".git")
    volume(monkeypatch, top)
    assert ok(d)


@pytest.mark.parametrize("suffix", [".scriv", ".vmwarevm", ".utm"])
def test_more_packages(world, suffix):
    w, _ok, refused = world
    assert refused(folder(folder(w.home, "x" + suffix), "inside")) == "bundle"


def test_the_home_rules_hold_for_every_home_not_only_the_given_one(world, monkeypatch):
    w, ok, refused = world
    other = folder(folder(w.tmp, "accounts"), "me")
    kept = folder(folder(other, "Library"), "x")
    drive = folder(folder(folder(other, "Library"), "Mobile Documents"), "com~apple~CloudDocs")
    plain = folder(other, "Downloads")
    for d in (other, other.parent, kept):
        assert ok(d)  # an ordinary folder as long as it is nobody's home
    monkeypatch.setattr(protect, "_homes", lambda: [str(other), str(w.tmp / "gone")])
    assert refused(other) == "home"
    assert refused(other.parent) == "contains_home"
    assert refused(kept) == "library"
    assert refused(folder(drive, "ok")) == "app_container"  # its iCloud Drive: refused too
    assert ok(plain)


def test_the_user_database_names_a_home_too(world, monkeypatch):
    w, _ok, refused = world
    other = folder(w.tmp, "account")
    entry = list(pwd.getpwuid(os.getuid()))
    entry[5] = str(other)
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: pwd.struct_passwd(entry))
    assert refused(other) == "home"
