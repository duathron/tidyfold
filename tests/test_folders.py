import errno
import os

import pytest

from tidyfold import folders, view


def ident(path):
    st = os.lstat(path)
    return st.st_dev, st.st_ino


def fds():
    return len(os.listdir("/dev/fd"))


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "root"
    (path / "a" / "b").mkdir(parents=True)
    (path / "a" / "b" / "file").write_text("x")
    return path


@pytest.fixture
def root_fd(root):
    fd = folders.open_root(str(root), ident(root))
    yield fd
    os.close(fd)


def test_open_root_opens_the_folder_read_only(root):
    fd = folders.open_root(str(root), ident(root))
    try:
        st = os.fstat(fd)
        assert (st.st_dev, st.st_ino) == ident(root)
        assert not os.get_inheritable(fd)
        with pytest.raises(OSError):
            os.write(fd, b"x")
    finally:
        os.close(fd)


def test_open_root_refuses_another_identity(root):
    before = fds()
    with pytest.raises(folders.FolderRefused):
        folders.open_root(str(root), ident(root / "a"))
    assert fds() == before


@pytest.mark.parametrize("kind", ["symlink", "file", "missing"])
def test_open_root_refuses_what_is_no_real_folder(root, tmp_path, kind):
    path = tmp_path / "other"
    if kind == "symlink":
        path.symlink_to(root)
    elif kind == "file":
        path.write_text("x")
    before = fds()
    with pytest.raises(OSError):
        folders.open_root(str(path), ident(root))
    assert fds() == before


def test_dir_chain_opens_the_last_component(root, root_fd):
    before = fds()
    fd = folders.dir_chain(root_fd, "a/b")
    try:
        assert fds() == before + 1
        assert os.fstat(fd).st_ino == ident(root / "a" / "b")[1]
    finally:
        os.close(fd)


def test_dir_chain_empty_is_a_duplicate_of_the_root(root_fd):
    fd = folders.dir_chain(root_fd, "")
    try:
        assert fd != root_fd
        assert os.path.sameopenfile(fd, root_fd)
    finally:
        os.close(fd)


@pytest.mark.parametrize(
    "rel", ["/", "/etc", "..", "a/..", "a/../a", ".", "a/.", "a//b", "a/", "a/b/.."]
)
def test_dir_chain_refuses_bad_paths_before_opening(root_fd, rel):
    before = fds()
    seen = []
    with pytest.raises(folders.FolderRefused):
        folders.dir_chain(root_fd, rel, check=lambda *a: seen.append(a))
    assert seen == []
    assert fds() == before


@pytest.mark.parametrize("target", ["inside", "outside"])
def test_dir_chain_never_follows_a_link(root, root_fd, tmp_path, target):
    outside = tmp_path / "outside" / "b"
    outside.mkdir(parents=True)
    (root / "l").symlink_to(root / "a" if target == "inside" else outside.parent)
    before = fds()
    for rel in ("l", "l/b"):
        with pytest.raises(OSError):
            folders.dir_chain(root_fd, rel)
    assert fds() == before


@pytest.mark.parametrize("rel", ["a/missing", "a/b/file"])
def test_dir_chain_leaks_nothing_on_os_errors(root_fd, rel):
    before = fds()
    with pytest.raises(OSError):
        folders.dir_chain(root_fd, rel)
    assert fds() == before


def test_dir_chain_stops_at_another_device():
    fd = folders.open_root("/", ident("/"))
    try:
        assert os.stat("/dev").st_dev != os.fstat(fd).st_dev
        before = fds()
        with pytest.raises(folders.FolderRefused):
            folders.dir_chain(fd, "dev")
        assert fds() == before
    finally:
        os.close(fd)


def test_check_sees_every_component_with_its_parent(root, root_fd):
    seen = []

    def check(parent_fd, name, st):
        assert os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_ino == st.st_ino
        seen.append((name, (st.st_dev, st.st_ino)))

    os.close(folders.dir_chain(root_fd, "a/b", check=check))
    assert seen == [("a", ident(root / "a")), ("b", ident(root / "a" / "b"))]


def test_check_may_refuse_and_nothing_leaks(root_fd):
    def check(parent_fd, name, st):
        if name == "b":
            raise view.UserError("unit")

    before = fds()
    with pytest.raises(view.UserError, match="unit"):
        folders.dir_chain(root_fd, "a/b", check=check)
    assert fds() == before


@pytest.mark.parametrize("swap", ["symlink", "folder"])
def test_component_swapped_after_the_check_is_refused(root, root_fd, tmp_path, swap):
    outside = tmp_path / "outside"
    outside.mkdir()

    def check(parent_fd, name, st):
        if name == "b":
            os.rename(root / "a" / "b", tmp_path / "gone")
            if swap == "symlink":
                (root / "a" / "b").symlink_to(outside)
            else:
                (root / "a" / "b").mkdir()

    before = fds()
    with pytest.raises((folders.FolderRefused, OSError)) as caught:
        folders.dir_chain(root_fd, "a/b", check=check)
    if swap == "symlink":
        assert getattr(caught.value, "errno", None) in (errno.ELOOP, errno.ENOTDIR)
    assert fds() == before


def test_refusal_text_is_fixed():
    assert str(folders.FolderRefused()) == folders.FolderRefused.private_text
