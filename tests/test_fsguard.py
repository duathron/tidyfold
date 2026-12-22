import ctypes
import errno
import inspect
import os
import sys
import unicodedata

import pytest

from tidyfold import cli, folders, fsguard

MAC = sys.platform == "darwin"


@pytest.fixture
def mutating():
    token = cli.MUTATING.set(True)
    yield
    cli.MUTATING.reset(token)


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "root"
    (path / "src").mkdir(parents=True)
    (path / "dst").mkdir()
    return path


@pytest.fixture
def opened():
    held = []

    def open_dir(path):
        held.append(os.open(path, os.O_RDONLY | os.O_DIRECTORY))
        return held[-1]

    yield open_dir
    for fd in held:
        os.close(fd)


@pytest.fixture
def fdpair(root, opened):
    return opened(root / "src"), opened(root / "dst")


def ident(path):
    st = os.lstat(path)
    return st.st_dev, st.st_ino


def tree(path):
    """Every entry below `path`: mode, inode, content or link target."""
    out = {}
    for base, dirs, files in os.walk(path):
        for name in dirs + files:
            full = os.path.join(base, name)
            st = os.lstat(full)
            if os.path.islink(full):
                what = os.readlink(full)
            elif os.path.isfile(full):
                with open(full, "rb") as f:
                    what = f.read()
            else:
                what = None
            out[os.path.relpath(full, path)] = (st.st_mode, st.st_ino, what)
    return out


def fds():
    return len(os.listdir("/dev/fd"))


def broken(*args, **kwargs):
    raise OSError(errno.EIO, "io")


def fake_rename(monkeypatch, err):
    monkeypatch.setattr(fsguard, "_native", lambda: lambda *a: err)


def racing_rename(monkeypatch, before):
    real = fsguard._native()

    def call(*args):
        before()
        return real(*args)

    monkeypatch.setattr(fsguard, "_native", lambda: call)


# --- outside a mutating command -------------------------------------------------------------

PUBLIC = sorted(
    name
    for name, value in vars(fsguard).items()
    if not name.startswith("_")
    and inspect.isfunction(value)
    and value.__module__ == fsguard.__name__
)

CALLS = {
    "noreplace_supported": lambda s, d: fsguard.noreplace_supported(s),
    "move_noreplace": lambda s, d: fsguard.move_noreplace(s, "file", d, "file"),
    "mkdir_one": lambda s, d: fsguard.mkdir_one(s, "new"),
    "restore_dir": lambda s, d: fsguard.restore_dir(s, "new", 0o755),
    "rmdir_at": lambda s, d: fsguard.rmdir_at(s, "empty", (0, 0)),
    "unlink_ds_store": lambda s, d: fsguard.unlink_ds_store(s),
}


def test_every_public_function_has_a_cell():
    assert PUBLIC == sorted(CALLS)


@pytest.mark.parametrize("name", PUBLIC)
def test_dry_run_raises_and_changes_nothing(root, fdpair, monkeypatch, name):
    (root / "src" / "file").write_text("x")
    (root / "src" / ".DS_Store").write_text("x")
    (root / "src" / "empty").mkdir()
    before = tree(root)
    touched = []
    with monkeypatch.context() as patch:
        for attr in ("open", "stat", "mkdir", "unlink", "rmdir", "listdir"):
            patch.setattr(os, attr, lambda *a, _n=attr, **k: touched.append(_n))
        with pytest.raises(cli.NotMutating):
            CALLS[name](*fdpair)
    assert touched == []
    assert tree(root) == before


# --- the probe ------------------------------------------------------------------------------


def test_probe_says_supported_and_leaves_nothing(mutating, root, opened):
    fd = opened(root)
    before = tree(root), fds()
    assert fsguard.noreplace_supported(fd) is True
    assert (tree(root), fds()) == before


@pytest.mark.parametrize("err", [errno.EINVAL, errno.ENOTSUP, errno.ENOSYS, errno.EOPNOTSUPP])
def test_probe_says_unsupported_and_leaves_nothing(mutating, root, opened, monkeypatch, err):
    fd = opened(root)
    before = tree(root)
    fake_rename(monkeypatch, err)
    assert fsguard.noreplace_supported(fd) is False
    assert tree(root) == before


@pytest.mark.parametrize("err", [errno.EIO, errno.ENOENT, errno.EACCES])
def test_probe_raises_anything_else(mutating, root, opened, monkeypatch, err):
    fd = opened(root)
    before = tree(root)
    fake_rename(monkeypatch, err)
    with pytest.raises(OSError) as caught:
        fsguard.noreplace_supported(fd)
    assert caught.value.errno == err
    assert tree(root) == before


def test_probe_renames_a_file_that_exists(mutating, root, opened, monkeypatch):
    """A missing source is answered before the file system is asked, so it proves nothing."""
    fd = opened(root)
    seen = []
    real = fsguard._native()

    def call(src_fd, src, dst_fd, dst):
        seen.append((root / os.fsdecode(src)).exists())
        return real(src_fd, src, dst_fd, dst)

    monkeypatch.setattr(fsguard, "_native", lambda: call)
    assert fsguard.noreplace_supported(fd)
    assert seen == [True]


# --- move -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["plain", "new\nline", "-rf", "x" * 255, "a b  .", "\u202egpj.exe", "\\..\\x"]
)
def test_move_keeps_content_and_inode(mutating, root, fdpair, name):
    (root / "src" / name).write_text("content")
    key = ident(root / "src" / name)
    before = fds()
    moved = fsguard.move_noreplace(fdpair[0], name, fdpair[1], name)
    assert (moved.st_dev, moved.st_ino) == key == ident(root / "dst" / name)
    assert (root / "dst" / name).read_text() == "content"
    assert os.listdir(root / "src") == []
    assert fds() == before


@pytest.mark.skipif(MAC, reason="APFS refuses names that are not UTF-8")
def test_move_keeps_a_name_that_is_not_utf8(mutating, root, fdpair):
    name = os.fsdecode(b"bad\xff\xfe")
    (root / "src" / name).write_text("x")
    fsguard.move_noreplace(fdpair[0], name, fdpair[1], name)
    assert os.listdir(os.fsencode(root / "dst")) == [b"bad\xff\xfe"]


def test_move_of_a_folder_keeps_everything(mutating, root, fdpair):
    (root / "src" / "d" / "sub").mkdir(parents=True)
    (root / "src" / "d" / "sub" / "f").write_text("deep")
    before = tree(root / "src")
    fsguard.move_noreplace(fdpair[0], "d", fdpair[1], "d")
    assert tree(root / "dst") == before


@pytest.mark.parametrize("source", ["file", "folder", "link"])
@pytest.mark.parametrize("occupant", ["file", "empty folder", "full folder", "dangling link"])
def test_destination_is_never_replaced(mutating, root, fdpair, monkeypatch, source, occupant):
    """The destination appears after any check of the caller, right before the call."""
    src = root / "src" / "x"
    if source == "file":
        src.write_text("mine")
    elif source == "folder":
        src.mkdir()
    else:
        src.symlink_to("nowhere-src")
    dst = root / "dst" / "x"

    def appear():
        if occupant == "file":
            dst.write_text("theirs")
        elif occupant == "dangling link":
            dst.symlink_to("nowhere-dst")
        else:
            dst.mkdir()
            if occupant == "full folder":
                (dst / "f").write_text("theirs")

    mine = tree(root / "src")
    racing_rename(monkeypatch, appear)
    before = fds()
    with pytest.raises(FileExistsError):
        fsguard.move_noreplace(fdpair[0], "x", fdpair[1], "x")
    assert fds() == before
    assert tree(root / "src") == mine
    if occupant == "file":
        assert dst.read_text() == "theirs"
    elif occupant == "dangling link":
        assert os.readlink(dst) == "nowhere-dst"
    else:
        assert os.listdir(dst) == (["f"] if occupant == "full folder" else [])


@pytest.mark.skipif(not MAC, reason="APFS equality of names")
@pytest.mark.parametrize("taken, wanted", [("Name", "name"), ("\u00e4", "a\u0308")])
def test_equal_names_on_apfs_are_not_replaced(mutating, root, fdpair, taken, wanted):
    assert taken != wanted
    assert unicodedata.normalize("NFC", wanted).casefold() == taken.casefold()
    (root / "dst" / taken).write_text("theirs")
    (root / "src" / wanted).write_text("mine")
    before = tree(root)
    with pytest.raises(FileExistsError):
        fsguard.move_noreplace(fdpair[0], wanted, fdpair[1], wanted)
    assert tree(root) == before


def test_a_link_is_moved_as_a_link(mutating, root, fdpair, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (root / "src" / "l").symlink_to(outside)
    moved = fsguard.move_noreplace(fdpair[0], "l", fdpair[1], "l")
    assert (moved.st_dev, moved.st_ino) == ident(root / "dst" / "l")
    assert os.readlink(root / "dst" / "l") == str(outside)
    assert outside.read_text() == "keep"
    assert not os.path.lexists(root / "src" / "l")


@pytest.mark.parametrize("rel", ["d", "d/sub"])
def test_folder_into_itself_is_not_unsupported(mutating, root, fdpair, opened, rel):
    (root / "src" / "d" / "sub").mkdir(parents=True)
    into = opened(root / "src" / rel)
    before = tree(root), fds()
    with pytest.raises(OSError) as caught:
        fsguard.move_noreplace(fdpair[0], "d", into, "d")
    assert not isinstance(caught.value, fsguard.NoReplaceUnsupported)
    assert caught.value.errno == errno.EINVAL
    assert (tree(root), fds()) == before


@pytest.mark.parametrize("kind", ["file", "folder"])
@pytest.mark.parametrize("err", [errno.EINVAL, errno.ENOTSUP, errno.ENOSYS, errno.EOPNOTSUPP])
def test_unsupported_has_its_own_error(mutating, root, fdpair, monkeypatch, err, kind):
    if kind == "file":
        (root / "src" / "x").write_text("x")
    else:
        (root / "src" / "x").mkdir()
    before = tree(root)
    fake_rename(monkeypatch, err)
    with pytest.raises(fsguard.NoReplaceUnsupported):
        fsguard.move_noreplace(fdpair[0], "x", fdpair[1], "x")
    assert tree(root) == before


def test_missing_source(mutating, fdpair):
    with pytest.raises(FileNotFoundError):
        fsguard.move_noreplace(fdpair[0], "nope", fdpair[1], "nope")


def test_move_never_crosses_devices(mutating, root, fdpair, opened):
    (root / "src" / "x").write_text("x")
    other = opened("/dev")
    assert os.fstat(other).st_dev != os.fstat(fdpair[0]).st_dev
    before = tree(root)
    with pytest.raises(OSError) as caught:
        fsguard.move_noreplace(fdpair[0], "x", other, "tidyfold-test")
    assert caught.value.errno == errno.EXDEV
    assert tree(root) == before


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "../x", "/abs", "a\0b"])
@pytest.mark.parametrize("side", ["src", "dst"])
def test_move_refuses_what_is_not_one_name(mutating, root, fdpair, monkeypatch, bad, side):
    (root / "src" / "a").mkdir()
    (root / "src" / "a" / "b").write_text("x")
    (root / "src" / "x").write_text("x")
    called = []
    monkeypatch.setattr(fsguard, "_native", lambda: lambda *a: called.append(a) or 0)
    args = [fdpair[0], "x", fdpair[1], "y"]
    args[1 if side == "src" else 3] = bad
    with pytest.raises(fsguard.NameRefused):
        fsguard.move_noreplace(*args)
    assert called == []


def test_parent_swapped_for_a_link_does_not_redirect(mutating, root, opened, monkeypatch, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "src" / "x").write_text("x")
    src_fd, dst_fd = opened(root / "src"), opened(root / "dst")

    def swap():
        os.rename(root / "dst", root / "dst.old")
        (root / "dst").symlink_to(outside)

    racing_rename(monkeypatch, swap)
    fsguard.move_noreplace(src_fd, "x", dst_fd, "x")
    assert os.listdir(outside) == []
    assert os.listdir(root / "dst.old") == ["x"]


def test_both_folders_are_made_durable(mutating, root, fdpair, monkeypatch):
    (root / "src" / "x").write_text("x")
    synced = []
    monkeypatch.setattr(fsguard.datafs, "durable_fsync", synced.append)
    fsguard.move_noreplace(fdpair[0], "x", fdpair[1], "x")
    assert synced == list(fdpair)


@pytest.mark.parametrize("step", ["fsync", "lstat"])
def test_failure_after_the_move_says_that_it_happened(mutating, root, fdpair, monkeypatch, step):
    (root / "src" / "x").write_text("x")
    before = fds()
    with monkeypatch.context() as patch:
        if step == "fsync":
            patch.setattr(fsguard.datafs, "durable_fsync", broken)
        else:
            patch.setattr(os, "stat", broken)
        with pytest.raises(fsguard.NotDurable):
            fsguard.move_noreplace(fdpair[0], "x", fdpair[1], "x")
    assert fds() == before
    assert os.listdir(root / "dst") == ["x"]


def test_no_message_carries_a_name(mutating, root, fdpair):
    (root / "src" / "secret-name").write_text("x")
    (root / "dst" / "secret-name").write_text("x")
    with pytest.raises(FileExistsError) as caught:
        fsguard.move_noreplace(fdpair[0], "secret-name", fdpair[1], "secret-name")
    assert "secret-name" not in str(caught.value)


class _Symbol:
    def __init__(self):
        self.argtypes = self.restype = None
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        return 0


class _Lib:
    def __init__(self, *symbols):
        for symbol in symbols:
            setattr(self, symbol, _Symbol())


@pytest.mark.parametrize(
    "platform, symbol, flag", [("darwin", "renameatx_np", 4), ("linux", "renameat2", 1)]
)
def test_libc_symbol_is_declared(monkeypatch, platform, symbol, flag):
    lib = _Lib(symbol)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: lib)
    assert fsguard._native()(3, b"a", 4, b"b") == 0
    fn = getattr(lib, symbol)
    assert fn.calls == [(3, b"a", 4, b"b", flag)]
    c_int, c_char_p = ctypes.c_int, ctypes.c_char_p
    assert fn.argtypes == [c_int, c_char_p, c_int, c_char_p, ctypes.c_uint]
    assert fn.restype is c_int


@pytest.mark.parametrize("machine, number", [("x86_64", 316), ("aarch64", 276)])
def test_syscall_is_the_fallback_with_long_types(monkeypatch, machine, number):
    lib = _Lib("syscall")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: lib)
    monkeypatch.setattr(os, "uname", lambda: os.uname_result(("L", "h", "r", "v", machine)))
    assert fsguard._native()(3, b"a", 4, b"b") == 0
    assert lib.syscall.calls == [(number, 3, b"a", 4, b"b", 1)]
    c_int, c_char_p = ctypes.c_int, ctypes.c_char_p
    want = [ctypes.c_long, c_int, c_char_p, c_int, c_char_p, ctypes.c_uint]
    assert lib.syscall.argtypes == want
    assert lib.syscall.restype is ctypes.c_long


@pytest.mark.parametrize("platform", ["linux", "sunos5"])
def test_no_known_call_means_unsupported(monkeypatch, platform):
    lib = _Lib("syscall")
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: lib)
    monkeypatch.setattr(os, "uname", lambda: os.uname_result(("L", "h", "r", "v", "mips")))
    assert fsguard._native()(3, b"a", 4, b"b") == errno.ENOSYS
    assert lib.syscall.calls == []


@pytest.mark.skipif(MAC, reason="Linux syscall numbers")
def test_real_syscall_fallback_does_not_replace(mutating, root, fdpair, monkeypatch):
    real = ctypes.CDLL(None, use_errno=True)

    class OnlySyscall:
        syscall = real.syscall

    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: OnlySyscall())
    (root / "src" / "x").write_text("mine")
    (root / "dst" / "x").write_text("theirs")
    with pytest.raises(FileExistsError):
        fsguard.move_noreplace(fdpair[0], "x", fdpair[1], "x")
    fsguard.move_noreplace(fdpair[0], "x", fdpair[1], "y")
    assert (root / "dst" / "y").read_text() == "mine"
    assert (root / "dst" / "x").read_text() == "theirs"


# --- mkdir / restore ------------------------------------------------------------------------


@pytest.fixture
def umask():
    old = os.umask(0o007)  # tells 0755 from 0777
    yield
    os.umask(old)


def test_mkdir_one(mutating, root, fdpair, umask, monkeypatch):
    synced = []
    monkeypatch.setattr(fsguard.datafs, "durable_fsync", synced.append)
    before = fds()
    got = fsguard.mkdir_one(fdpair[0], "Musik")
    assert got == ident(root / "src" / "Musik")
    assert os.stat(root / "src" / "Musik").st_mode & 0o777 == 0o750
    assert synced == [fdpair[0]]
    assert fds() == before


@pytest.mark.parametrize(
    "name", [".hidden", "-x", "a/b", "..", "", "a\0", "\u041c\u0443\u0437\u044b\u043a\u0430"]
)
def test_mkdir_one_refuses_unsafe_names(mutating, root, fdpair, name):
    before = tree(root)
    with pytest.raises(fsguard.NameRefused):
        fsguard.mkdir_one(fdpair[0], name)
    assert tree(root) == before


def test_mkdir_one_takes_an_allowed_name_but_never_a_path(mutating, root, fdpair):
    fsguard.mkdir_one(fdpair[0], "_x\u041c", allow=("_x\u041c",))
    assert (root / "src" / "_x\u041c").is_dir()
    for name in ("a/b", "..", "", "."):
        with pytest.raises(fsguard.NameRefused):
            fsguard.mkdir_one(fdpair[0], name, allow=(name,))


@pytest.mark.parametrize("call", ["mkdir_one", "restore_dir"])
@pytest.mark.parametrize("there", ["file", "folder", "link"])
def test_making_a_folder_takes_nothing_over(mutating, root, fdpair, call, there):
    path = root / "src" / "x"
    if there == "file":
        path.write_text("x")
    elif there == "folder":
        path.mkdir(0o700)
    else:
        path.symlink_to(root / "dst")
    before = tree(root), fds()
    args = (fdpair[0], "x") if call == "mkdir_one" else (fdpair[0], "x", 0o777)
    with pytest.raises(FileExistsError):
        getattr(fsguard, call)(*args)
    assert (tree(root), fds()) == before


@pytest.mark.parametrize("name", [".hidden", "-x", "\u041c", "new\nline"])
def test_restore_dir_takes_any_single_name_with_its_mode(mutating, root, fdpair, umask, name):
    before = fds()
    got = fsguard.restore_dir(fdpair[0], name, 0o775)
    assert got == ident(root / "src" / name)
    assert os.stat(root / "src" / name).st_mode & 0o777 == 0o775
    assert fds() == before


def test_restore_dir_limits_the_mode(mutating, root, fdpair):
    fsguard.restore_dir(fdpair[0], "x", 0o47755)
    assert os.stat(root / "src" / "x").st_mode & 0o5000 == 0
    assert os.stat(root / "src" / "x").st_mode & 0o777 == 0o755


@pytest.mark.parametrize("name", ["a/b", "..", "", ".", "a\0"])
def test_restore_dir_refuses_paths(mutating, root, fdpair, name):
    with pytest.raises(fsguard.NameRefused):
        fsguard.restore_dir(fdpair[0], name, 0o755)


@pytest.mark.parametrize("call", ["mkdir_one", "restore_dir"])
def test_folder_made_but_not_durable(mutating, root, fdpair, monkeypatch, call):
    monkeypatch.setattr(fsguard.datafs, "durable_fsync", broken)
    before = fds()
    args = (fdpair[0], "x") if call == "mkdir_one" else (fdpair[0], "x", 0o755)
    with pytest.raises(fsguard.NotDurable):
        getattr(fsguard, call)(*args)
    assert (root / "src" / "x").is_dir()
    assert fds() == before


# --- removing -------------------------------------------------------------------------------


def test_rmdir_at_removes_the_known_empty_folder(mutating, root, fdpair, monkeypatch):
    (root / "src" / "x").mkdir()
    synced = []
    monkeypatch.setattr(fsguard.datafs, "durable_fsync", synced.append)
    before = fds()
    fsguard.rmdir_at(fdpair[0], "x", ident(root / "src" / "x"))
    assert os.listdir(root / "src") == []
    assert synced == [fdpair[0]]
    assert fds() == before


@pytest.mark.parametrize("case", ["other folder", "not empty", "link", "file", "missing"])
def test_rmdir_at_refuses(mutating, root, fdpair, case):
    path = root / "src" / "x"
    key = ident(root / "dst")
    if case in ("other folder", "not empty"):
        path.mkdir()
    if case == "not empty":
        (path / "f").write_text("x")
        key = ident(path)
    if case == "link":
        path.symlink_to(root / "dst")
    if case == "file":
        path.write_text("x")
        key = ident(path)
    before = tree(root), fds()
    with pytest.raises(folders.FolderRefused if case == "other folder" else OSError):
        fsguard.rmdir_at(fdpair[0], "x", key)
    assert (tree(root), fds()) == before


@pytest.mark.parametrize("name", ["..", ".", "", "a/b"])
def test_rmdir_at_refuses_paths(mutating, root, fdpair, name):
    (root / "src" / "a" / "b").mkdir(parents=True)
    with pytest.raises(fsguard.NameRefused):
        fsguard.rmdir_at(fdpair[0], name, ident(root / "src" / "a" / "b"))
    assert (root / "src" / "a" / "b").is_dir()


def test_unlink_ds_store(mutating, root, fdpair, monkeypatch):
    (root / "src" / ".DS_Store").write_text("x")
    (root / "src" / "keep").write_text("x")
    synced = []
    monkeypatch.setattr(fsguard.datafs, "durable_fsync", synced.append)
    before = fds()
    assert fsguard.unlink_ds_store(fdpair[0]) is True
    assert os.listdir(root / "src") == ["keep"]
    assert synced == [fdpair[0]]
    assert fsguard.unlink_ds_store(fdpair[0]) is False
    assert fds() == before


def test_unlink_ds_store_does_not_trust_the_listing_of_an_old_descriptor(
    mutating, root, fdpair, monkeypatch
):
    (root / "src" / ".DS_Store").write_text("x")
    real = os.listdir
    monkeypatch.setattr(os, "listdir", lambda fd: [] if fd == fdpair[0] else real(fd))
    before = fds()
    monkeypatch.setattr(fsguard.datafs, "durable_fsync", lambda fd: None)
    assert fsguard.unlink_ds_store(fdpair[0]) is True
    monkeypatch.undo()
    assert fds() == before


@pytest.mark.parametrize("case", ["folder", "link", "other spelling"])
def test_unlink_ds_store_removes_nothing_else(mutating, root, fdpair, case):
    if case == "folder":
        (root / "src" / ".DS_Store").mkdir()
    elif case == "link":
        (root / "src" / ".DS_Store").symlink_to("nowhere")
    else:
        (root / "src" / ".ds_store").write_text("x")
    before = tree(root)
    assert fsguard.unlink_ds_store(fdpair[0]) is False
    assert tree(root) == before


@pytest.mark.parametrize("call", ["rmdir_at", "unlink_ds_store"])
def test_removed_but_not_durable(mutating, root, fdpair, monkeypatch, call):
    (root / "src" / "x").mkdir()
    (root / "src" / ".DS_Store").write_text("x")
    key = ident(root / "src" / "x")
    monkeypatch.setattr(fsguard.datafs, "durable_fsync", broken)
    args = (fdpair[0], "x", key) if call == "rmdir_at" else (fdpair[0],)
    with pytest.raises(fsguard.NotDurable):
        getattr(fsguard, call)(*args)


@pytest.mark.parametrize("call", ["mkdir_one", "restore_dir"])
def test_new_folder_swapped_for_a_link_is_not_followed(
    mutating, root, fdpair, monkeypatch, tmp_path, call
):
    outside = tmp_path / "outside"
    outside.mkdir(0o700)
    real = os.mkdir

    def make_and_swap(name, mode, *, dir_fd):
        real(name, mode, dir_fd=dir_fd)
        os.rename(root / "src" / name, root / "gone")
        (root / "src" / name).symlink_to(outside)

    args = (fdpair[0], "x") if call == "mkdir_one" else (fdpair[0], "x", 0o755)
    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", make_and_swap)
        with pytest.raises(fsguard.NotDurable):
            getattr(fsguard, call)(*args)
    assert os.stat(outside).st_mode & 0o777 == 0o700
