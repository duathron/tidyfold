"""The volume identity: the parsers, this machine, and on macOS real disk images."""

import os
import shutil
import subprocess
import sys
import uuid

import pytest

from tidyfold import lock, run, volume

UUID = uuid.UUID("0c4c12aa-2a13-4c31-8c28-d89e22b7a676").bytes


def answer(kind: bytes, ident: bytes = UUID, offset: int = 8, total: int | None = None) -> bytes:
    name = kind + b"\0"
    body = ident + offset.to_bytes(4, sys.byteorder) + len(name).to_bytes(4, sys.byteorder) + name
    size = len(body) + 4 if total is None else total
    return size.to_bytes(4, sys.byteorder) + body + bytes(64)


@pytest.mark.parametrize("kind", [b"apfs", b"hfs"])
def test_kept_file_systems(kind):
    assert volume._from_attributes(answer(kind)) == f"mac:{UUID.hex()}"


@pytest.mark.parametrize(
    "data",
    [
        answer(b"exfat"),
        answer(b"msdos"),
        answer(b"nfs"),
        answer(b"apfs", bytes(16)),
        answer(b"apfs", offset=4),
        answer(b"apfs", offset=1000),
        answer(b"apfs", total=28),
        b"\0" * 20,
    ],
    ids=["exfat", "fat", "nfs", "no-uuid", "into-the-reference", "past-the-end", "cut", "short"],
)
def test_other_answers_are_no_identity(data):
    assert volume._from_attributes(data) is None


def test_statfs():
    assert volume._from_statfs(0xEF53, 0x60CB34C3535E2C6A) == "ext:60cb34c3535e2c6a"
    assert volume._from_statfs(0xEF53, 0) is None
    for other in (0x58465342, 0x4D44, 0x2011BAB0, 0x794C7630, 0x01021994, 0x9123683E):
        assert volume._from_statfs(other, 1) is None


def look(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return volume.identity(fd)
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform != "darwin", reason="the temp folder of macOS is on APFS")
def test_this_volume(tmp_path):
    (tmp_path / "below").mkdir()
    found = look(tmp_path)
    assert found is not None and found.startswith("mac:") and len(found) == 36
    assert look(tmp_path / "below") == found


def test_here(tmp_path):
    found = look(tmp_path)
    assert found is None or found.partition(":")[0] in ("mac", "ext")


# ---------------------------------------------------------------- real disk images


class Images:
    """Disk images made by one test; only what it attached is detached."""

    def __init__(self, folder):
        self.folder = folder
        self.attached = []

    def make(self, name, fs="APFS"):
        image = self.folder / f"{name}.dmg"
        argv = [
            "hdiutil",
            "create",
            "-size",
            "12m",
            "-fs",
            fs,
            "-volname",
            f"tfv{name}",
            str(image),
        ]
        done = subprocess.run(argv, capture_output=True, timeout=120, check=False)
        if done.returncode:
            pytest.skip(f"hdiutil cannot make a {fs} image here")
        return image

    def attach(self, image, at):
        at.mkdir(exist_ok=True)
        argv = ["hdiutil", "attach", str(image), "-nobrowse", "-mountpoint", str(at)]
        self.attached.append(at)  # before the call: a failed attach may have mounted
        subprocess.run(argv, capture_output=True, timeout=120, check=True)

    def detach(self, at):
        # only a mount point: any other path could name the volume that holds it
        if os.path.ismount(at):
            argv = ["hdiutil", "detach", str(at), "-force"]
            subprocess.run(argv, capture_output=True, timeout=120, check=True)
        self.attached.remove(at)


@pytest.fixture
def images(tmp_path):
    if sys.platform != "darwin" or shutil.which("hdiutil") is None:
        pytest.skip("needs hdiutil")
    made = Images(tmp_path)
    try:
        yield made
    finally:
        for at in list(made.attached):
            made.detach(at)


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "state"
    (root / "runs").mkdir(parents=True)
    (root / "data").mkdir()
    return root


@pytest.mark.timeout(300)
@pytest.mark.parametrize("fs", ["APFS", "HFS+"])
def test_replug_of_a_real_volume(images, tmp_path, root, fs):
    image, other = images.make("one", fs), images.make("two", fs)
    mnt, mnt2 = tmp_path / "mnt", tmp_path / "mnt2"
    images.attach(image, mnt)
    (mnt / "target").mkdir()
    real, key = lock.resolve(mnt / "target")
    made = run.create(root, real, key, overrides={}, private=False)
    made.open_journal().append({"dev": key[0], "ino": 1})
    first = look(mnt)
    images.detach(mnt)

    images.attach(other, mnt2)  # takes the free number
    images.attach(image, mnt)
    new = os.stat(mnt / "target").st_dev
    assert new != key[0], "the number did not change: the test shows nothing"
    assert look(mnt) == first != look(mnt2)
    got = run.load(root, made.id)
    assert got.key == (new, key[1])
    assert got.read_journal() == [{"dev": new, "ino": 1}]

    # another volume with a folder of the same inode at the same path is not the target
    images.detach(mnt)
    images.detach(mnt2)
    images.attach(other, mnt)
    (mnt / "target").mkdir()
    assert os.stat(mnt / "target").st_ino == key[1], "the inodes differ: the test shows nothing"
    with pytest.raises(run.RunError, match="could not be recognised"):
        run.load(root, made.id)


@pytest.mark.timeout(300)
def test_a_byte_copy_has_the_same_identity(images, tmp_path, root):
    """Known limit: a copy of the whole volume cannot be told from the original."""
    image = images.make("one")
    mnt, mnt2 = tmp_path / "mnt", tmp_path / "mnt2"
    images.attach(image, mnt)
    (mnt / "target").mkdir()
    real, key = lock.resolve(mnt / "target")
    made = run.create(root, real, key, overrides={}, private=False)
    images.detach(mnt)
    copy = tmp_path / "copy.dmg"
    shutil.copyfile(image, copy)

    images.attach(copy, mnt2)
    images.attach(image, mnt)  # beside the copy, at the stored path: the original
    assert look(mnt) == look(mnt2)
    assert run.load(root, made.id).key[0] == os.stat(mnt / "target").st_dev
    images.detach(mnt)
    images.detach(mnt2)

    images.attach(copy, mnt)  # the copy at the stored path is taken for the target
    assert run.load(root, made.id).key[1] == key[1]
