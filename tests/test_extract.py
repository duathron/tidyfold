"""extract.snippet (A9): a short excerpt of an untrusted file, in memory only."""

import contextlib
import ctypes
import hashlib
import os
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from tidyfold import extract, icloud, names

CANARY = "Zitronenfalter"
REAL_TOOL = next((p for p in extract._PDFTOTEXT if os.access(p, os.X_OK)), None)
needs_tool = pytest.mark.skipif(REAL_TOOL is None, reason="pdftotext not installed")


def _can_sandbox() -> bool:
    """False on Linux, and inside another sandbox (profiles do not nest)."""
    if not os.access(extract._SANDBOX, os.X_OK):
        return False
    probe = [extract._SANDBOX, "-p", "(version 1)(allow default)", "/usr/bin/true"]
    return subprocess.run(probe, capture_output=True, timeout=20, check=False).returncode == 0


CAN_SANDBOX = _can_sandbox()
needs_sandbox = pytest.mark.skipif(not CAN_SANDBOX, reason="sandbox-exec cannot be applied")


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "in"
    path.mkdir()
    return path


@pytest.fixture
def dir_fd(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    yield fd
    os.close(fd)


@pytest.fixture
def take(folder, dir_fd):
    def _take(name, content=None, chars=200, **kw):
        if content is not None:
            data = content.encode() if isinstance(content, str) else content
            (folder / name).write_bytes(data)
        return extract.snippet(dir_fd, name, chars, **kw)

    return _take


@pytest.fixture
def opened(monkeypatch):
    """Names passed to os.open."""
    seen = []
    real = os.open

    def spy(path, *args, **kw):
        seen.append(path)
        return real(path, *args, **kw)

    monkeypatch.setattr(os, "open", spy)
    return seen


@pytest.fixture
def reads(monkeypatch):
    """Sizes of every os.read."""
    seen = []
    real = os.read

    def spy(fd, n):
        data = real(fd, n)
        seen.append(len(data))
        return data

    monkeypatch.setattr(os, "read", spy)
    return seen


def _assemble(objs: list[str]) -> bytes:
    out, offsets = "%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n"
    start = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n"
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<</Size {len(objs) + 1}/Root 1 0 R>>\nstartxref\n{start}\n%%EOF\n"
    return out.encode("ascii")


def pdf(*pages: str) -> bytes:
    n = len(pages)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n))
    objs = [
        "<</Type/Catalog/Pages 2 0 R>>",
        f"<</Type/Pages/Kids[{kids}]/Count {n}>>",
        "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 20 200 Td ({text}) Tj ET"
        objs.append(
            f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Contents {5 + 2 * i} 0 R"
            "/Resources<</Font<</F1 3 0 R>>>>>>"
        )
        objs.append(f"<</Length {len(stream)}>>stream\n{stream}\nendstream")
    return _assemble(objs)


def office(path: Path, parts: dict, method=zipfile.ZIP_DEFLATED) -> None:
    with zipfile.ZipFile(path, "w", method) as zf:
        for name, data in parts.items():
            zf.writestr(name, data)


# --- text ---


def test_text_is_collapsed_and_cut(take):
    assert take("a.txt", "  one\n\n two\tthree  four ") == "one two three four"
    assert take("a.txt", chars=7) == "one two"
    assert take("a.txt", chars=4) == "one"
    assert take("b.txt", " " * 5000 + "late", chars=10) == "late"
    assert take("c.txt", "a \u202e \x1b b") == "a b"


@pytest.mark.parametrize(
    "ext",
    [
        ".txt",
        ".md",
        ".csv",
        ".tsv",
        ".json",
        ".yml",
        ".yaml",
        ".xml",
        ".eml",
        ".ics",
        ".vcf",
        ".log",
        ".py",
        ".js",
        ".css",
        ".sh",
        ".tex",
        ".TXT",
    ],
)
def test_text_extensions(take, ext):
    assert take(f"a{ext}", CANARY) == CANARY


@pytest.mark.parametrize("name", ["a.bin", "a", ".txt", "a.jpg"])
def test_other_names_are_not_opened(take, opened, name):
    assert take(name, CANARY) is None
    assert opened == []


@pytest.mark.parametrize("chars", [0, -1])
def test_no_chars_no_open(take, opened, chars):
    assert take("a.txt", CANARY, chars=chars) is None
    assert opened == []


@pytest.mark.parametrize("content", ["", "  \n ", "\x00", "abc\x00def", "\u202e\x1b"])
def test_nothing_useful(take, content):
    assert take("a.txt", content) is None


def test_cp1252_fallback(take):
    assert take("a.txt", "Büro – Straße".encode("cp1252")) == "Büro – Straße"


def test_utf8_bom(take):
    assert take("a.txt", b"\xef\xbb\xbfhello") == "hello"


def test_utf8_cut_inside_a_character_stays_utf8(take):
    data = "ü ".encode() + b" " * (extract._READ_BYTES - 4) + "ü".encode()
    assert take("a.txt", data) == "ü"


def test_refused_characters_become_spaces(take):
    out = take("a.txt", "a\u202eb\x1bc\u200bd cafe\u0301")
    assert out == "a b c d café"
    assert names.safe_text(out)


def test_short_reads_are_continued(take, monkeypatch):
    real = os.read
    monkeypatch.setattr(os, "read", lambda fd, n: real(fd, min(n, 3)))
    assert take("a.txt", "one two three") == "one two three"


def test_huge_sparse_file_is_read_only_at_the_start(take, folder, reads):
    with open(folder / "a.txt", "wb") as f:
        f.write(b"head " * 20000)
        f.truncate(10 * 1024**3)
    assert take("a.txt", chars=9) == "head head"
    assert sum(reads) == extract._READ_BYTES


def test_html(take):
    html = (
        "<html><head><style>p {color: red}</style><script>var x = '<p>';</script></head>"
        "<!-- hidden --><body><p>Fish &amp; Chips</p><br>done</body></html>"
    )
    assert take("a.html", html) == "Fish & Chips done"
    assert take("b.htm", "ok <script>never closed") == "ok"


@pytest.mark.parametrize("piece", ["<", "<script ", "<!--", "<style>"])
def test_hostile_markup_is_linear(take, piece):
    start = time.monotonic()
    take("a.html", piece * (extract._READ_BYTES // len(piece)))
    assert time.monotonic() - start < 5


def test_rtf(take):
    rtf = (
        r"{\rtf1\ansi{\fonttbl\f0\fswiss Helvetica;}{\colortbl;\red255;}{\*\expandedcolortbl;;}"
        "\n"
        r"\f0\fs24 Gr\'fc\'dfe\par aus K\uc0\u246 ln \{x\}{\pict 0123456789}}"
    )
    assert take("a.rtf", rtf) == "Grüße aus Köln {x}"
    assert take("b.rtf", r"{\rtf1 K\u246?ln K\u246\'f6ln}") == "Köln Köln"


# --- what is never read ---


def test_symlink(take, folder, opened):
    (folder / "target").write_text(CANARY)
    (folder / "a.txt").symlink_to("target")
    assert take("a.txt") is None
    assert opened == []


@pytest.mark.parametrize("kind", ["fifo", "dir", "missing"])
def test_not_a_regular_file(take, folder, opened, kind):
    if kind == "fifo":
        os.mkfifo(folder / "a.txt")
    elif kind == "dir":
        (folder / "a.txt").mkdir()
    assert take("a.txt") is None
    assert opened == []


def test_device_is_not_opened(monkeypatch, opened):
    monkeypatch.setattr(extract, "_TEXT", {""})
    fd = os.open("/dev", os.O_RDONLY | os.O_DIRECTORY)
    opened.clear()
    try:
        assert extract.snippet(fd, "zero", 10) is None
    finally:
        os.close(fd)
    assert opened == []


@pytest.mark.parametrize("name", ["sub/a.txt", "a\x00.txt"])
def test_only_a_direct_entry(take, folder, name):
    (folder / "sub").mkdir()
    (folder / "sub" / "a.txt").write_text(CANARY)
    assert take(name) is None


def test_bad_parent_fd():
    assert extract.snippet(-1, "a.txt", 10) is None


def _swap_before_open(monkeypatch, swap):
    real = os.open

    def swapping(path, *args, **kw):
        if path == "a.txt":
            swap()
        return real(path, *args, **kw)

    monkeypatch.setattr(os, "open", swapping)


@pytest.mark.parametrize("kind", ["fifo", "other", "symlink"])
def test_swapped_between_check_and_open(take, folder, monkeypatch, reads, kind):
    def swap():
        os.rename(folder / "a.txt", folder / "old")
        if kind == "fifo":
            os.mkfifo(folder / "a.txt")
        elif kind == "other":
            (folder / "a.txt").write_text(CANARY)
        else:
            (folder / "a.txt").symlink_to("old")

    (folder / "a.txt").write_text(CANARY)
    _swap_before_open(monkeypatch, swap)
    assert take("a.txt") is None
    assert reads == []


@pytest.mark.parametrize("status", [icloud.Status.CLOUD, icloud.Status.UNKNOWN])
def test_cloud_before_open(take, monkeypatch, opened, status):
    monkeypatch.setattr(icloud, "of_stat", lambda st: status)
    assert take("a.txt", CANARY) is None
    assert opened == []


@pytest.mark.parametrize("status", [icloud.Status.CLOUD, icloud.Status.UNKNOWN])
def test_cloud_after_open(take, monkeypatch, opened, reads, status):
    answers = iter([icloud.Status.LOCAL, status])
    monkeypatch.setattr(icloud, "of_stat", lambda st: next(answers))
    assert take("a.txt", CANARY) is None
    assert opened == ["a.txt"]
    assert reads == []


def test_open_flags(take, monkeypatch):
    seen = {}
    real = os.open

    def spy(path, flags, *args, **kw):
        seen[path] = flags
        return real(path, flags, *args, **kw)

    monkeypatch.setattr(os, "open", spy)
    assert take("a.txt", CANARY) == CANARY
    want = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    assert seen["a.txt"] & want == want
    assert seen["a.txt"] & os.O_ACCMODE == os.O_RDONLY


# --- deadline ---


def test_a_read_that_hangs_is_given_up(folder, dir_fd, monkeypatch):
    (folder / "a.txt").write_text(CANARY)
    release = threading.Event()
    used = []
    real = os.read

    def hanging(fd, n):
        used.append(fd)
        release.wait(20)
        return real(fd, n)

    monkeypatch.setattr(os, "read", hanging)
    threads = threading.active_count()
    start = time.monotonic()
    try:
        assert extract.snippet(dir_fd, "a.txt", 100, timeout=0.3) is None
        assert time.monotonic() - start < 5
        assert used
        os.fstat(used[0])  # still owned by the abandoned reader: not closed under its feet
    finally:
        release.set()
    while threading.active_count() > threads and time.monotonic() - start < 10:
        time.sleep(0.01)
    with pytest.raises(OSError):
        os.fstat(used[0])


def test_no_fd_left_open(take, folder):
    office(folder / "a.docx", {"word/document.xml": "<w:t>x</w:t>"})
    (folder / "bad.docx").write_bytes(b"not a zip")
    os.mkfifo(folder / "f.txt")

    def free_fd():
        fd = os.open("/dev/null", os.O_RDONLY)
        os.close(fd)
        return fd

    before = free_fd()
    for name in ["a.docx", "bad.docx", "f.txt", "a.docx"]:
        take(name)
    take("b.txt", CANARY)
    take("c.pdf", b"broken")
    assert free_fd() == before


def test_no_thread_no_leak(take, monkeypatch):
    def refuse(thread):
        raise RuntimeError("can't start new thread")

    closed = []
    real = os.close
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd) or real(fd))
    monkeypatch.setattr(threading.Thread, "start", refuse)
    assert take("a.txt", CANARY) is None
    assert len(closed) == 1


@pytest.mark.parametrize("status", [icloud.Status.CLOUD, icloud.Status.UNKNOWN])
def test_a_refused_fd_is_closed(take, monkeypatch, opened, status):
    answers = iter([icloud.Status.LOCAL, status])
    monkeypatch.setattr(icloud, "of_stat", lambda st: next(answers))
    closed = []
    real = os.close
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd) or real(fd))
    assert take("a.txt", CANARY) is None
    assert opened == ["a.txt"] and len(closed) == 1


def test_a_broken_file_says_nothing_through_the_thread(take, monkeypatch):
    hooked = []
    monkeypatch.setattr(threading, "excepthook", hooked.append)
    assert take("a.docx", b"not a zip") is None
    assert hooked == []


# --- office ---


@pytest.mark.parametrize(
    "name,part,xml,want",
    [
        (
            "a.docx",
            "word/document.xml",
            (
                "<w:p><w:r><w:t>Rech</w:t></w:r><w:r><w:t>nung</w:t></w:r></w:p>"
                "<w:p><w:t>A &amp; B</w:t><w:tab/><w:t>end</w:t></w:p>"
            ),
            "Rechnung A & B end",
        ),
        (
            "a.xlsx",
            "xl/sharedStrings.xml",
            "<sst><si><t>one</t></si><si><t>two</t></si></sst>",
            None,
        ),
        (
            "a.pptx",
            "ppt/slides/slide1.xml",
            "<a:p><a:t>one</a:t></a:p><a:p><a:t>two</a:t></a:p>",
            None,
        ),
        ("a.odt", "content.xml", "<text:h>one</text:h><text:p>two</text:p>", None),
    ],
)
def test_office(take, folder, name, part, xml, want):
    office(folder / name, {part: '<?xml version="1.0"?>' + xml, "other.xml": "<a>no</a>"})
    assert take(name) == (want or "one two")


def test_office_entities_are_not_expanded(take, folder):
    xml = '<!DOCTYPE d [<!ENTITY boom "Zitronenfalter">]><w:p><w:t>x &boom; y</w:t></w:p>'
    office(folder / "a.docx", {"word/document.xml": xml})
    assert "x &boom; y" in take("a.docx")


def test_office_long_part_is_read_only_at_the_start(take, folder, monkeypatch):
    seen = []
    real = extract._strip_xml
    monkeypatch.setattr(extract, "_strip_xml", lambda s: seen.append(len(s)) or real(s))
    office(folder / "a.docx", {"word/document.xml": "word " * 200_000}, zipfile.ZIP_STORED)
    assert take("a.docx", chars=9) == "word word"
    assert seen == [extract._PART_BYTES]


@pytest.mark.parametrize(
    "size,method",
    [
        (extract._PART_MAX + 1, zipfile.ZIP_DEFLATED),  # bomb: uncompressed size
        (extract._PACKED_MAX + 1, zipfile.ZIP_STORED),  # compressed size
        (100, zipfile.ZIP_BZIP2),  # zipfile cannot bound these two
        (100, zipfile.ZIP_LZMA),
    ],
)
def test_office_part_refused(take, folder, size, method):
    office(folder / "a.docx", {"word/document.xml": "a" * size}, method)
    assert take("a.docx") is None


def test_office_huge_directory_is_refused(take, folder, monkeypatch):
    monkeypatch.setattr(extract, "_ZIP_BUDGET", 2000)
    parts = {f"x/{i:040d}": "" for i in range(100)}
    office(folder / "a.docx", {"word/document.xml": "<w:t>x</w:t>", **parts})
    assert take("a.docx") is None


def test_budget_counts_all_reads(folder, monkeypatch):
    monkeypatch.setattr(extract, "_ZIP_BUDGET", 10)
    (folder / "f").write_bytes(b"x" * 100)
    fd = os.open(folder / "f", os.O_RDONLY)
    try:
        with extract._Budget(fd) as raw:
            assert raw.read(6) == b"x" * 6
            with pytest.raises(OSError):
                raw.read(6)
            with pytest.raises(OSError):
                raw.read()
    finally:
        os.close(fd)


@pytest.mark.parametrize("piece", ["<", "<a ", "&", "<w:p "])
def test_office_hostile_markup_is_linear(take, folder, piece):
    xml = piece * (extract._PART_BYTES // len(piece))
    office(folder / "a.docx", {"word/document.xml": xml}, zipfile.ZIP_STORED)
    start = time.monotonic()
    take("a.docx")
    assert time.monotonic() - start < 3


def test_office_read_budget():
    assert extract._PACKED_MAX < extract._ZIP_BUDGET <= 8 * 1024**2


@pytest.mark.parametrize("content", [b"not a zip", b"PK\x05\x06" + b"\xff" * 18, b""])
def test_office_broken(take, content):
    assert take("a.docx", content) is None


def test_office_without_the_part(take, folder):
    office(folder / "a.docx", {"other.xml": "<a>no</a>"})
    assert take("a.docx") is None


def test_office_huge_sparse_file(take, folder):
    with open(folder / "a.docx", "wb") as f:
        f.truncate(10 * 1024**3)
    assert take("a.docx") is None


# --- PDF with the real tool ---


@pytest.fixture
def real_pdf(monkeypatch):
    if REAL_TOOL is None:
        pytest.skip("pdftotext not installed")
    if not CAN_SANDBOX:
        monkeypatch.setattr(extract, "_SANDBOX", "/nonexistent")


@pytest.mark.parametrize("name", ["a.pdf", "-l.pdf", "--help.pdf", "-.pdf"])
def test_pdf(take, real_pdf, monkeypatch, name):
    argvs = []
    real = subprocess.Popen

    def spy(argv, **kw):
        argvs.append(argv)
        return real(argv, **kw)

    monkeypatch.setattr(subprocess, "Popen", spy)
    assert take(name, pdf(CANARY)) == CANARY
    assert argvs and name not in " ".join(argvs[0]).split()
    assert str(Path("in") / name) not in " ".join(argvs[0])


def test_pdf_first_page_only(take, real_pdf):
    assert take("a.pdf", pdf("first", "second")) == "first"


@pytest.mark.parametrize("content", [b"", b"%PDF-1.4\ngarbage", b"plain text", pdf("x")[:40]])
def test_broken_pdf(take, real_pdf, content):
    assert take("a.pdf", content) is None


@needs_sandbox
@needs_tool
def test_pdf_runs_in_the_sandbox(take, monkeypatch):
    argvs = []
    real = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda a, **kw: argvs.append(a) or real(a, **kw))
    assert take("a.pdf", pdf(CANARY)) == CANARY
    real_tool = os.path.realpath(REAL_TOOL)
    assert argvs[0][6:11] == [
        extract._SANDBOX,
        "-D",
        f"TOOL={real_tool}",
        "-p",
        extract._PROFILE,
    ]


def cid_pdf(codes: str) -> bytes:
    """Chinese text in a font that is not embedded: needs poppler's CMap files."""
    stream = f"BT /F1 12 Tf 20 200 Td <{codes}> Tj ET"
    return _assemble(
        [
            "<</Type/Catalog/Pages 2 0 R>>",
            "<</Type/Pages/Kids[3 0 R]/Count 1>>",
            (
                "<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Contents 4 0 R"
                "/Resources<</Font<</F1 5 0 R>>>>>>"
            ),
            f"<</Length {len(stream)}>>stream\n{stream}\nendstream",
            (
                "<</Type/Font/Subtype/Type0/BaseFont/STSong-Light/Encoding/GBK-EUC-H"
                "/DescendantFonts[6 0 R]>>"
            ),
            (
                "<</Type/Font/Subtype/CIDFontType0/BaseFont/STSong-Light/CIDSystemInfo"
                "<</Registry(Adobe)/Ordering(GB1)/Supplement 2>>/FontDescriptor 7 0 R>>"
            ),
            (
                "<</Type/FontDescriptor/FontName/STSong-Light/Flags 4/FontBBox[0 0 1000 1000]"
                "/ItalicAngle 0/Ascent 880/Descent -120/CapHeight 880/StemV 80>>"
            ),
        ]
    )


@needs_sandbox
@needs_tool
@pytest.mark.parametrize(
    "content,want",
    [
        (pdf("Hello"), "Hello"),  # Helvetica, not embedded
        (pdf("Hello").replace(b"/Helvetica", b"/NoSuchFon"), "Hello"),
        (cid_pdf("D6D0CEC4"), "\u4e2d\u6587"),
    ],
    ids=["latin", "unknown font", "cid"],
)
def test_real_tool_gives_text_under_the_sandbox(take, content, want):
    assert take("a.pdf", content) == want


# What a taken-over tool could try. System binaries stand in for it: each is "the tool" of
# the real profile, and each attempt must succeed once the one rule is loosened.


def sandboxed(tool, *args, profile=None, **kw):
    argv = [extract._SANDBOX, "-D", f"TOOL={tool}", "-p", profile or extract._PROFILE]
    return subprocess.run([*argv, tool, *args], capture_output=True, timeout=20, check=False, **kw)


LOOSE_READ = "(allow file-read*)"


@needs_sandbox
def test_sandbox_refuses_to_read_a_user_file(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text(CANARY)
    out = sandboxed("/bin/cat", str(secret))
    assert out.returncode == 1 and b"not permitted" in out.stderr and out.stdout == b""
    loose = sandboxed("/bin/cat", str(secret), profile=extract._PROFILE + LOOSE_READ)
    assert loose.stdout == CANARY.encode()


@needs_sandbox
@pytest.mark.parametrize("root", ["/Users", "/Volumes", "/private/tmp", "/private/var/folders"])
def test_sandbox_refuses_the_places_with_user_data(root):
    assert sandboxed("/bin/ls", root).returncode != 0
    assert sandboxed("/bin/ls", root, profile=extract._PROFILE + LOOSE_READ).returncode == 0


@needs_sandbox
def test_sandbox_refuses_to_write(tmp_path):
    target = tmp_path / "blocked"
    assert sandboxed("/usr/bin/touch", str(target)).returncode != 0
    assert not target.exists()
    sandboxed("/usr/bin/touch", str(target), profile=extract._PROFILE + "(allow file-write*)")
    assert target.exists()


@needs_sandbox
def test_sandbox_refuses_to_signal_another_process():
    victim = subprocess.Popen(["/bin/sleep", "30"])  # this test's own child
    # KILL, not TERM: a caller that blocks TERM (a push hook) hands that down to the child
    try:
        out = sandboxed("/bin/kill", "-KILL", str(victim.pid))
        assert out.returncode != 0 and b"not permitted" in out.stderr
        assert victim.poll() is None
        loose = extract._PROFILE + "(allow signal)"
        assert sandboxed("/bin/kill", "-KILL", str(victim.pid), profile=loose).returncode == 0
        assert victim.wait(5) == -9
    finally:
        victim.kill()
        victim.wait(5)


@needs_sandbox
def test_sandbox_refuses_to_fork():
    script = "(echo forked); echo end"
    assert b"forked" not in sandboxed("/bin/bash", "-c", script).stdout
    loose = extract._PROFILE + "(allow process-fork)"
    assert sandboxed("/bin/bash", "-c", script, profile=loose).stdout == b"forked\nend\n"


@needs_sandbox
def test_sandbox_runs_no_other_program():
    out = sandboxed("/bin/bash", "-c", "exec /bin/echo other")
    assert out.returncode != 0 and out.stdout == b""
    loose = extract._PROFILE + '(allow process-exec)(allow file-read* (literal "/bin/echo"))'
    assert sandboxed("/bin/bash", "-c", "exec /bin/echo other", profile=loose).stdout == b"other\n"


@needs_sandbox
def test_sandbox_refuses_the_network():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = str(server.getsockname()[1])
        assert sandboxed("/usr/bin/nc", "-z", "127.0.0.1", port).returncode != 0
        loose = extract._PROFILE + "(allow network*)"
        assert sandboxed("/usr/bin/nc", "-z", "127.0.0.1", port, profile=loose).returncode == 0


def may(profile: str, operation: str) -> bool:
    """Ask the kernel about a sandboxed, waiting child of this test; nothing is attempted."""
    lib = ctypes.CDLL("/usr/lib/system/libsystem_sandbox.dylib")
    quiet = ctypes.c_int.in_dll(lib, "SANDBOX_CHECK_NO_REPORT").value
    argv = [extract._SANDBOX, "-D", "TOOL=/bin/cat", "-p", profile, "/bin/cat"]
    child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        child.stdin.write(b"x")
        child.stdin.flush()
        assert child.stdout.read(1) == b"x"  # the profile is in force
        return lib.sandbox_check(child.pid, operation.encode(), quiet) == 0
    finally:
        child.stdin.close()
        child.wait(5)
        child.stdout.close()


@needs_sandbox
@pytest.mark.parametrize(
    "operation",
    ["lsopen", "appleevent-send", "mach-lookup", "user-preference-write", "job-creation"],
)
def test_sandbox_refuses_to_reach_other_programs(operation):
    assert not may(extract._PROFILE, operation)
    assert may(extract._PROFILE + f"(allow {operation})", operation)


# --- PDF: limits on the child ---


def test_cpu_limit_stops_a_spinning_tool(take, tool, monkeypatch):
    monkeypatch.setattr(extract, "_CPU_SECONDS", 1)
    tool("while :; do :; done")
    start = time.monotonic()
    assert take("a.pdf", "x", timeout=30) is None
    assert time.monotonic() - start < 15


def test_tool_gets_the_limits(take, tool):
    assert (extract._CPU_SECONDS, extract._MEMORY_KB) == (20, 1024**2)
    tool("echo $(ulimit -t) $(ulimit -v)")
    memory = str(extract._MEMORY_KB) if sys.platform == "linux" else "unlimited"
    assert take("a.pdf", "x") == f"{extract._CPU_SECONDS} {memory}"


@pytest.mark.skipif(sys.platform != "linux", reason="macOS honours no memory limit")
def test_memory_limit_stops_a_greedy_tool(take, tool):
    code = f"bytearray({2 * extract._MEMORY_KB * 1024}); print(1)"
    tool(f"exec '{sys.executable}' -I -c '{code}'")
    assert take("a.pdf", "x") is None


# --- PDF: the child process (a stand-in tool, no sandbox) ---


@pytest.fixture
def tool(tmp_path, monkeypatch):
    def _tool(script):
        path = tmp_path / "fake-pdftotext"
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o700)
        monkeypatch.setattr(extract, "_PDFTOTEXT", ("/nonexistent/pdftotext", str(path)))
        monkeypatch.setattr(extract, "_SANDBOX", "/nonexistent")

    return _tool


def _gone(pid: int) -> bool:
    end = time.monotonic() + 5
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        with contextlib.suppress(OSError):  # Linux: dead, but its new parent has not reaped it
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        time.sleep(0.02)
    return False


def test_tool_gets_the_open_file_and_a_bare_environment(take, tool, monkeypatch):
    monkeypatch.setenv("SECRET", "no")
    tool('echo "env=$(/usr/bin/env | /usr/bin/grep -c -e SECRET -e HOME=) path=$PATH"; cat')
    assert take("a.pdf", "from stdin") == "env=0 path=/usr/bin:/bin from stdin"


def test_tool_has_its_own_process_group(take, tool):
    tool(f"exec '{sys.executable}' -I -c 'import os; print(os.getpgrp(), os.getpid())'")
    pgid, pid = take("a.pdf", "x").split()
    assert pgid == pid != str(os.getpgrp())


def test_tool_arguments(take, tool):
    tool('echo "$@"')
    assert take("a.pdf", "x") == "-q -l 1 -enc UTF-8 -- /dev/fd/0 -"


def test_tool_stderr_is_not_passed_on(take, tool, capfd):
    tool("echo noise >&2; echo ok")
    assert take("a.pdf", "x") == "ok"
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize(
    "tail", ["wait", "exit 0"], ids=["tool hangs", "tool exits, its child holds the pipe"]
)
def test_timeout_kills_the_group(take, tool, tmp_path, tail):
    pidfile = tmp_path / "pid"
    tool(f"sleep 30 &\necho $! > '{pidfile}'\necho partial\n{tail}")
    start = time.monotonic()
    try:
        assert take("a.pdf", "x", timeout=1.0) is None
        assert time.monotonic() - start < 8
        assert _gone(int(pidfile.read_text()))
    finally:
        _reap_leftover(pidfile)


def _reap_leftover(pidfile):
    """Only for a failing run: the sleep this test started itself."""
    with contextlib.suppress(OSError, ValueError):
        pid = int(pidfile.read_text())
        ps = subprocess.run(
            ["/bin/ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if ps.stdout.strip() == b"sleep 30":
            os.kill(pid, 9)


def test_output_cap_kills_the_group(take, tool, tmp_path, monkeypatch):
    pidfile = tmp_path / "pid"
    tool(
        f"sleep 30 &\necho $! > '{pidfile}'\nprintf 'word %.0s' $(seq 120)\nsleep 0.3\nexec yes word"
    )
    monkeypatch.setattr(extract, "_PDF_BYTES", 1001)  # not a multiple of what one read gives
    sizes = []
    real = extract._drain

    def measured(*args):
        out = real(*args)
        sizes.append(len(out))
        return out

    monkeypatch.setattr(extract, "_drain", measured)
    start = time.monotonic()
    try:
        assert take("a.pdf", "x", chars=9, timeout=20) == "word word"
        assert time.monotonic() - start < 8
        assert sizes == [extract._PDF_BYTES]
        assert _gone(int(pidfile.read_text()))
    finally:
        _reap_leftover(pidfile)


def test_interrupt_kills_the_group(take, tool, monkeypatch):
    tool("sleep 30")
    procs = []
    real = subprocess.Popen
    monkeypatch.setattr(
        subprocess, "Popen", lambda a, **kw: procs.append(real(a, **kw)) or procs[0]
    )

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(extract, "_drain", interrupted)
    start = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        take("a.pdf", "x")
    assert time.monotonic() - start < 8
    assert procs[0].returncode == -9


class _Child:
    def __init__(self, pid, returncode=None):
        self.pid, self.returncode = pid, returncode


@pytest.mark.parametrize(
    "child,group,groups,pids",
    [
        (_Child(4242), 4242, [4242], [4242]),
        (_Child(4242), ProcessLookupError, [4242], [4242]),  # dead and not yet reaped
        (_Child(4242), 17, [], [4242]),  # left its group
        (_Child(4242), os.getpgrp(), [], [4242]),  # joined ours
        (_Child(4242, 0), 4242, [], []),  # reaped: the number may belong to someone else
        (_Child(4242, -9), 4242, [], []),
        (_Child(1), 1, [], []),
        (_Child(0), 0, [], []),
        (_Child(os.getpgrp()), os.getpgrp(), [], [os.getpgrp()]),  # never our own group
    ],
)
def test_who_is_signalled(monkeypatch, child, group, groups, pids):
    """Recorders only: no signal is sent."""
    killed_groups, killed_pids = [], []

    def getpgid(pid):
        if group is ProcessLookupError:
            raise ProcessLookupError
        return group

    monkeypatch.setattr(os, "getpgid", getpgid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killed_groups.append(pgid))
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed_pids.append(pid))
    extract._kill_group(child)
    assert (killed_groups, killed_pids) == (groups, pids)


def test_a_tool_that_changes_its_group_is_killed(take, tool, tmp_path):
    pidfile = tmp_path / "pid"
    code = (
        "import os, time; os.setpgid(0, os.getpgid(os.getppid())); "
        f'open("{pidfile}", "w").write(f"{{os.getpid()}} {{os.getpgrp()}}"); time.sleep(20)'
    )
    tool(f"exec '{sys.executable}' -I -c '{code}'")
    assert take("a.pdf", "x", timeout=3.0) is None
    pid, group = map(int, pidfile.read_text().split())
    assert group == os.getpgrp()  # it did leave its own group for ours
    assert _gone(pid)  # it ends by itself only after 20 s


def test_pdftotext_missing(take, monkeypatch):
    monkeypatch.setattr(extract, "_PDFTOTEXT", ("/nonexistent/pdftotext",))
    assert take("a.pdf", pdf(CANARY)) is None


def test_pdftotext_and_sandbox_only_at_fixed_places():
    assert extract._SANDBOX == "/usr/bin/sandbox-exec"
    assert extract._PDFTOTEXT == (
        "/opt/homebrew/bin/pdftotext",
        "/usr/local/bin/pdftotext",
        "/usr/bin/pdftotext",
    )


def test_tool_cannot_start(take, tool, tmp_path):
    tool("echo no")
    (tmp_path / "fake-pdftotext").write_bytes(b"\x00\x01")
    assert take("a.pdf", "x") is None


# --- nothing is written ---


def _tree(root: Path) -> dict:
    out = {}
    for base, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(base) / name
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if name in files else None
            out[str(path)] = (path.lstat().st_mtime_ns, path.lstat().st_mode, digest)
    return out


def test_nothing_is_written(take, folder, tmp_path, monkeypatch, capfd):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    monkeypatch.chdir(scratch)
    if not CAN_SANDBOX:
        monkeypatch.setattr(extract, "_SANDBOX", "/nonexistent")
    (folder / "a.txt").write_text(CANARY)
    (folder / "a.html").write_text(f"<p>{CANARY}</p>")
    office(folder / "a.docx", {"word/document.xml": f"<w:t>{CANARY}</w:t>"})
    (folder / "a.pdf").write_bytes(pdf(CANARY))
    before = _tree(tmp_path)
    got = [take(n) for n in ["a.txt", "a.html", "a.docx", "a.pdf"]]
    assert got[:3] == [CANARY] * 3
    assert got[3] == (CANARY if REAL_TOOL else None)
    # same entries, same bytes: the excerpt went into no new or old file
    assert _tree(tmp_path) == before
    assert capfd.readouterr() == ("", "")
