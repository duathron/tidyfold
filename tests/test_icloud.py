import inspect
import os
import sys
from types import SimpleNamespace

import pytest

from tidyfold import icloud
from tidyfold.icloud import SF_DATALESS, Status, of_stat, status

DARWIN = "darwin"
on_darwin = pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
on_other = pytest.mark.skipif(sys.platform == "darwin", reason="not macOS only")


def _plat(monkeypatch, name):
    monkeypatch.setattr(icloud, "sys", SimpleNamespace(platform=name))


def _raiser(exc):
    def f(*a, **k):
        raise exc

    return f


def test_flag_set_is_cloud(monkeypatch):
    _plat(monkeypatch, "darwin")
    assert of_stat(SimpleNamespace(st_flags=0x40000000)) is Status.CLOUD


def test_flag_with_other_bits_is_cloud(monkeypatch):
    _plat(monkeypatch, "darwin")
    assert of_stat(SimpleNamespace(st_flags=0x40000060)) is Status.CLOUD


def test_other_bits_only_is_local(monkeypatch):
    _plat(monkeypatch, "darwin")
    for flags in (0x60, 0, 0x8000):
        assert of_stat(SimpleNamespace(st_flags=flags)) is Status.LOCAL


def test_single_bit_sweep(monkeypatch):
    _plat(monkeypatch, "darwin")
    for i in range(32):
        bit = 1 << i
        want = Status.CLOUD if bit == SF_DATALESS else Status.LOCAL
        assert of_stat(SimpleNamespace(st_flags=bit)) is want
    st = SimpleNamespace(st_flags=0xFFFFFFFF & ~SF_DATALESS)
    assert of_stat(st) is Status.LOCAL


def test_missing_flags_is_unknown(monkeypatch):
    _plat(monkeypatch, "darwin")
    assert of_stat(SimpleNamespace()) is Status.UNKNOWN
    assert of_stat(SimpleNamespace(st_flags=None)) is Status.UNKNOWN
    assert of_stat(SimpleNamespace(st_flags="0x40000000")) is Status.UNKNOWN
    assert of_stat(SimpleNamespace(st_flags=1.5)) is Status.UNKNOWN


def test_not_macos_wins(monkeypatch):
    _plat(monkeypatch, "linux")
    st = SimpleNamespace(st_flags=0x40000000)
    result = of_stat(st)
    assert result is Status.NOT_MACOS
    assert result.cloud is False


def test_status_linux_never_stats(monkeypatch):
    _plat(monkeypatch, "linux")
    monkeypatch.setattr(icloud, "os", SimpleNamespace(lstat=_raiser(AssertionError("stat"))))
    assert status("/nonexistent") is Status.NOT_MACOS


def test_status_missing_path_unknown(tmp_path, monkeypatch):
    _plat(monkeypatch, "darwin")
    assert status(tmp_path / "gone") is Status.UNKNOWN


def test_status_permission_error_unknown(monkeypatch):
    _plat(monkeypatch, "darwin")
    monkeypatch.setattr(icloud, "os", SimpleNamespace(lstat=_raiser(PermissionError())))
    assert status("/x") is Status.UNKNOWN


def test_status_uses_lstat(monkeypatch):
    _plat(monkeypatch, "darwin")
    seen = []

    def spy(p):
        seen.append(p)
        return SimpleNamespace(st_flags=0x40000000)

    monkeypatch.setattr(icloud, "os", SimpleNamespace(lstat=spy))
    assert status("/some/p") is Status.CLOUD
    assert seen == ["/some/p"]


@on_darwin
def test_status_symlink_is_link_itself(tmp_path, monkeypatch):
    target = tmp_path / "t"
    target.write_text("x")
    link = tmp_path / "l"
    link.symlink_to(target)
    seen = []
    real = os.lstat

    def spy(p):
        seen.append(p)
        return real(p)

    monkeypatch.setattr(icloud, "os", SimpleNamespace(lstat=spy))
    assert status(link) is Status.LOCAL
    assert seen == [link]


@on_darwin
def test_real_file_local_on_macos(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    assert status(f) is Status.LOCAL
    assert of_stat(os.stat(f)) is Status.LOCAL


@on_other
def test_real_stat_on_linux(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_text("x")
    st = os.stat(f)
    _plat(monkeypatch, "darwin")
    assert of_stat(st) is Status.UNKNOWN
    _plat(monkeypatch, sys.platform)
    assert status(f) is Status.NOT_MACOS


def test_default_platform_read_at_call(monkeypatch):
    monkeypatch.setattr(icloud, "sys", SimpleNamespace(platform="linux"))
    assert status("/x") is Status.NOT_MACOS
    monkeypatch.setattr(icloud, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(icloud, "os", SimpleNamespace(lstat=lambda p: SimpleNamespace(st_flags=0)))
    assert status("/x") is Status.LOCAL


def test_cloud_property():
    assert [s.cloud for s in Status] == [False, True, False, True]
    assert list(Status) == [Status.LOCAL, Status.CLOUD, Status.NOT_MACOS, Status.UNKNOWN]
    assert [s.value for s in Status] == ["local", "cloud", "not_macos", "unknown"]


def test_empty_platform_is_not_macos(monkeypatch):
    monkeypatch.setattr(icloud, "os", SimpleNamespace(lstat=_raiser(AssertionError)))
    _plat(monkeypatch, "")
    assert status("/x") is Status.NOT_MACOS
    assert of_stat(SimpleNamespace(st_flags=SF_DATALESS)) is Status.NOT_MACOS


def test_type_error_propagates(monkeypatch):
    _plat(monkeypatch, "darwin")
    with pytest.raises(TypeError):
        status(None)
    with pytest.raises(ValueError):
        status("a\0b")


def test_long_name_unknown(tmp_path, monkeypatch):
    _plat(monkeypatch, "darwin")
    assert status(str(tmp_path / ("a" * 5000))) is Status.UNKNOWN


def test_real_evicted_file_stays_cloud():
    p = os.environ.get("TIDYFOLD_DATALESS_IT")
    if not p:
        pytest.skip("TIDYFOLD_DATALESS_IT not set")
    assert status(p) is Status.CLOUD
    assert os.lstat(p).st_flags & SF_DATALESS


def test_no_platform_parameter():
    assert list(inspect.signature(icloud.of_stat).parameters) == ["st"]
    assert list(inspect.signature(icloud.status).parameters) == ["path"]
