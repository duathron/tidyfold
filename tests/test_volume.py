"""The volume identity: the parsers, this machine, and on macOS real disk images."""

import itertools
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from tidyfold import lock, run, volume

SPARES = 6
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


# by full path: a caller's PATH without /sbin would leave images attached
HDIUTIL, UMOUNT = "/usr/bin/hdiutil", "/sbin/umount"


def hdiutil(*argv, check=True):
    # shorter than the limit of the test, so a hung call fails here and the images are detached
    return subprocess.run([HDIUTIL, *argv], capture_output=True, timeout=60, check=check)


def whole_disk(entities):
    """The disk of an image: the lowest number; an APFS container comes after it."""
    entries = [e["dev-entry"] for e in entities]
    disks = [e for e in entries if re.fullmatch(r"/dev/disk[0-9]+", e)]
    return min(disks, key=lambda d: int(d.removeprefix("/dev/disk")), default=None)


class Images:
    """Disk images of one test, all files in `folder`; no other image is ever detached."""

    def __init__(self, folder):
        self.folder = folder
        self.mounted = {}  # mount point -> disk

    def make(self, name, fs="APFS"):
        image = self.folder / f"{name}.dmg"
        argv = ["create", "-size", "12m", "-fs", fs, "-volname", f"tfv{name}", str(image)]
        if hdiutil(*argv, check=False).returncode:
            pytest.skip(f"hdiutil cannot make a {fs} image here")
        return image

    def attach(self, image, at):
        at.mkdir(exist_ok=True)
        argv = ["attach", str(image), "-nobrowse", "-noverify", "-plist", "-mountpoint", str(at)]
        self.mounted[at] = whole_disk(plistlib.loads(hdiutil(*argv).stdout)["system-entities"])

    def detach(self, at):
        self._eject(self.mounted.pop(at), [at])

    def _eject(self, disk, mount_points, check=True):
        # `hdiutil detach` of a mounted image takes many times longer than these two steps;
        # if `umount` fails, `-force` still takes the image away
        for at in mount_points:
            subprocess.run([UMOUNT, str(at)], capture_output=True, timeout=60, check=False)
        return hdiutil("detach", disk, "-force", check=check)

    def left(self):
        """Disk -> mount points of every attached image of this test, as the system lists them."""
        found = {}
        for image in plistlib.loads(hdiutil("info", "-plist").stdout)["images"]:
            if Path(image["image-path"]).is_relative_to(self.folder.resolve()):
                entities = image.get("system-entities", [])
                if disk := whole_disk(entities):
                    found[disk] = [e["mount-point"] for e in entities if "mount-point" in e]
        return found

    def close(self):
        """Also what a failed or timed out attach left, with or without a mount point."""
        deadline = time.monotonic() + 60
        said = []
        # a busy system can refuse a detach, or list an image for a moment after it
        while left := self.left():
            assert time.monotonic() < deadline, f"still attached: {left}; {said}"
            said = [self._eject(*item, check=False).stderr for item in left.items()]
            time.sleep(1)


@pytest.fixture
def images(tmp_path):
    if sys.platform != "darwin" or not os.path.exists(HDIUTIL):
        pytest.skip("needs hdiutil")
    made = Images(tmp_path)
    try:
        yield made
    finally:
        made.close()


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "state"
    (root / "runs").mkdir(parents=True)
    (root / "data").mkdir()
    return root


@pytest.mark.timeout(300)
def test_a_timed_out_attach_leaves_nothing_attached(images, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # none of the tools is on it
    image = images.make("one", "HFS+")
    real = subprocess.run

    def late(argv, **kwargs):
        done = real(argv, **kwargs)
        if argv[1] == "attach":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return done

    with monkeypatch.context() as patched:
        patched.setattr(subprocess, "run", late)
        with pytest.raises(subprocess.TimeoutExpired):
            images.attach(image, tmp_path / "mnt")
    assert images.left()
    images.close()
    assert not images.left()
    assert not os.path.ismount(tmp_path / "mnt")


def device(at):
    return os.stat(at).st_dev


def attach_elsewhere(images, image, at, old, blockers, number=device):
    """Attach `image` at `at` with a device number other than `old`; returns it.

    The system gives out the lowest free number, and other processes attach and detach images
    at any time, so which one comes is not known. An attempt that got `old` again is detached,
    and one of `blockers` (pairs of image and mount point) is attached to hold that number. When
    the blockers are used up the test fails: with an unchanged number it would show nothing.
    """
    tries = 0
    for blocker in itertools.chain([None], blockers):
        if blocker is not None:
            images.attach(*blocker)
        images.attach(image, at)
        tries += 1
        if (new := number(at)) != old:
            return new
        images.detach(at)
    pytest.fail(f"the device number stayed {old} in {tries} attempts: nothing to test")


@pytest.mark.parametrize("given", [[5, 5, 7], [5, 5, 5, 5]], ids=["changes", "never-changes"])
def test_attach_elsewhere_gives_no_unchanged_number(given):
    held = []
    fake = SimpleNamespace(
        attach=lambda image, at: held.append(image), detach=lambda at: held.remove("target")
    )
    numbers = iter(given)
    blockers = [("b1", None), ("b2", None), ("b3", None)]

    def call():
        return attach_elsewhere(fake, "target", None, 5, blockers, lambda at: next(numbers))

    if 7 in given:
        assert call() == 7 and held == ["b1", "b2", "target"]
    else:
        with pytest.raises(pytest.fail.Exception, match="stayed 5 in 4 attempts"):
            call()
        assert held == ["b1", "b2", "b3"]


def targets_with_one_inode(one, two):
    """A folder `target` on both volumes with the same inode number.

    How many inodes a new volume has used for system files differs, so many folders are made on
    both and a number that both gave out is taken.
    """
    made = []
    for volume_root in (one, two):
        inodes = {}
        for n in range(100):
            folder = volume_root / f"d{n}"
            folder.mkdir()
            inodes[folder.stat().st_ino] = folder
        made.append(inodes)
    shared = max(made[0].keys() & made[1].keys())
    made[0][shared].rename(one / "target")
    made[1][shared].rename(two / "target")


@pytest.mark.timeout(300)
@pytest.mark.parametrize("fs", ["APFS", "HFS+"])
def test_replug_of_a_real_volume(images, tmp_path, root, fs):
    image, other = images.make("one", fs), images.make("two", fs)
    mnt, mnt2 = tmp_path / "mnt", tmp_path / "mnt2"
    images.attach(other, mnt2)  # takes the lower device number
    images.attach(image, mnt)
    targets_with_one_inode(mnt, mnt2)
    real, key = lock.resolve(mnt / "target")
    made = run.create(root, real, key, overrides={}, private=False)
    made.open_journal().append({"dev": key[0], "ino": 1})
    first = look(mnt)
    assert first != look(mnt2)
    images.detach(mnt)
    images.detach(mnt2)

    def blockers():  # the second image first, then spares, made only if needed
        yield other, mnt2
        for n in range(SPARES):
            yield images.make(f"spare{n}", fs), tmp_path / f"spare{n}"

    # the lower number is free now, so the image normally gets another one at once
    new = attach_elsewhere(images, image, mnt, key[0], blockers())
    assert new == os.stat(mnt / "target").st_dev != key[0]
    assert look(mnt) == first
    got = run.load(root, made.id)
    assert got.key == (new, key[1])
    assert got.read_journal() == [{"dev": new, "ino": 1}]

    # another volume with a folder of the same inode at the same path is not the target
    images.detach(mnt)
    if mnt2 in images.mounted:
        images.detach(mnt2)
    images.attach(other, mnt)
    assert os.stat(mnt / "target").st_ino == key[1]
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
