"""A short text excerpt of an untrusted file for the local decision model (A9, D32).

`snippet` answers None whenever there is nothing useful or anything goes wrong; it says nothing
and writes nothing. The file is checked by lstat and again on the open fd (regular, the same
entry, not a cloud placeholder). Every read has a deadline: plain and office files are read in a
thread that is given up, PDFs by `pdftotext` in its own process group, which gets the open fd
(never a path or a name).

`pdftotext` parses hostile bytes, so assume it can be taken over. On macOS its sandbox denies
everything but running itself and reading "/", Homebrew's Cellar and opt, and its input.
Elsewhere there is no sandbox.

Limits on the child: CPU time everywhere; memory on Linux only (macOS refuses RLIMIT_AS, DATA
and RSS with EINVAL). The CPU limit is what bounds a child left behind when tidyfold itself is
killed. It does not bound one that sleeps, and macOS lets a child that ignores SIGXCPU run on.
"""

import codecs
import contextlib
import html
import io
import os
import re
import select
import signal
import stat
import subprocess
import sys
import threading
import time
import unicodedata
import zipfile

from tidyfold import icloud, names

_TEXT = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".yml",
    ".yaml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".xml",
    ".html",
    ".htm",
    ".rtf",
    ".eml",
    ".ics",
    ".vcf",
    ".log",
    ".py",
    ".js",
    ".ts",
    ".css",
    ".sh",
    ".bash",
    ".zsh",
    ".tex",
    ".rst",
}
# the one main text part of each office format
_OFFICE = {
    ".docx": "word/document.xml",
    ".xlsx": "xl/sharedStrings.xml",
    ".pptx": "ppt/slides/slide1.xml",
    ".odt": "content.xml",
}

_READ_BYTES = 64 * 1024  # start of a text file
_PART_BYTES = 256 * 1024  # start of an office part, uncompressed
_PART_MAX = 8 * 1024**2  # declared uncompressed size of that part
_PACKED_MAX = 1024**2  # compressed size of that part
_ZIP_BUDGET = 4 * 1024**2  # all bytes zipfile may read, its directory included
_PDF_BYTES = 64 * 1024  # output of pdftotext
_CPU_SECONDS = 20  # RLIMIT_CPU of pdftotext
_MEMORY_KB = 1024**2  # its RLIMIT_AS (Linux)
# set by a shell that then becomes the child: no preexec_fn, which is unsafe with threads
_LIMITS = 'ulimit -t "$1" || exit 1; [ -z "$2" ] || ulimit -v "$2" || exit 1; shift 2; exec "$@"'

_PDFTOTEXT = (
    "/opt/homebrew/bin/pdftotext",
    "/usr/local/bin/pdftotext",
    "/usr/bin/pdftotext",
)
_SANDBOX = "/usr/bin/sandbox-exec"
_PROFILE = (
    "(version 1)(deny default)"
    '(allow process-exec (literal (param "TOOL")))'
    # "/" for the loader; /dev/fd/0 is the file to read, already open
    '(allow file-read* (literal "/") (literal "/dev/fd/0")'
    ' (subpath "/opt/homebrew/Cellar") (subpath "/opt/homebrew/opt")'
    ' (subpath "/usr/local/Cellar") (subpath "/usr/local/opt"))'
)

# No pattern may rescan: `[^<>]` stops at the next tag, `|\Z` consumes an unclosed block.
_HIDDEN = re.compile(r"(?is)<!--.*?(?:-->|\Z)|<(script|style)\b.*?(?:</\1\s*>|\Z)")
_TAG = re.compile(r"<[^<>]*(?:>|\Z)")
_XML_BREAK = re.compile(
    r"</?(?:w:p|w:tab|w:br|a:p|si|text:p|text:h|text:s|text:tab|text:line-break)\b[^<>]*>"
)
_RTF = re.compile(
    r"\\'([0-9a-fA-F]{2})|\\([a-zA-Z]+)(-?\d{1,7})? ?|\\(.)|([{}])|([^\\{}\r\n]+)", re.DOTALL
)
_RTF_SKIP = frozenset({"fonttbl", "colortbl", "stylesheet", "info", "pict", "object"})
_RTF_SPACE = frozenset({"par", "line", "tab", "cell", "row", "sect", "page"})


def snippet(parent_fd: int, name: str, chars: int, *, timeout: float = 10.0) -> str | None:
    """At most `chars` characters of text from the entry `name` in `parent_fd`, or None."""
    ext = os.path.splitext(name)[1].lower()
    if chars <= 0 or "/" in name or not (ext in _TEXT or ext in _OFFICE or ext == ".pdf"):
        return None
    deadline = time.monotonic() + timeout
    try:
        fd = _open(parent_fd, name)
        if fd is None:
            return None
        if ext != ".pdf":
            text = _read_in_thread(fd, ext, deadline)  # the thread owns and closes fd
        else:
            try:
                text = _pdf(fd, deadline)
            finally:
                os.close(fd)
    except (OSError, ValueError, RuntimeError):  # RuntimeError: no thread could be started
        return None
    return None if text is None else _clean(text, chars)


def _readable(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode) and not icloud.of_stat(st).cloud


def _open(parent_fd: int, name: str) -> int | None:
    before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if not _readable(before):
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = os.open(name, flags, dir_fd=parent_fd)
    keep = False
    try:
        after = os.fstat(fd)
        keep = _readable(after) and (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    finally:
        if not keep:
            os.close(fd)
    return fd if keep else None


def _read_in_thread(fd: int, ext: str, deadline: float) -> str | None:
    """Read in a daemon thread: a read that hangs (content gone to the cloud) is left behind."""
    result: list[str | None] = []

    def work() -> None:
        try:
            # a broken or hostile file must not reach the thread's hook, which prints
            with contextlib.suppress(Exception):
                result.append(_office(fd, _OFFICE[ext]) if ext in _OFFICE else _plain(fd, ext))
        finally:
            os.close(fd)

    thread = threading.Thread(target=work, daemon=True)
    try:
        thread.start()
    except RuntimeError:
        os.close(fd)
        raise
    thread.join(max(deadline - time.monotonic(), 0))
    return result[0] if result else None


def _decode(data: bytes, cut: bool) -> str | None:
    """UTF-8, else cp1252; a NUL byte means it is not text. `cut`: the end may be half a char."""
    if b"\0" in data:
        return None
    try:
        return codecs.getincrementaldecoder("utf-8")().decode(data, final=not cut)
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def _plain(fd: int, ext: str) -> str | None:
    data = bytearray()
    while len(data) < _READ_BYTES and (piece := os.read(fd, _READ_BYTES - len(data))):
        data += piece
    text = _decode(bytes(data), len(data) == _READ_BYTES)
    if text is None:
        return None
    if ext in (".html", ".htm"):
        return html.unescape(_TAG.sub(" ", _HIDDEN.sub(" ", text)))
    if ext == ".rtf":
        return _strip_rtf(text)
    return text


def _strip_rtf(text: str) -> str:
    out: list[str] = []
    depth = skip = drop = 0  # skip: depth of the ignored group; drop: stand-in chars after \u
    stand_ins = 1  # set by \ucN
    for hexed, word, number, symbol, brace, plain in (m.groups("") for m in _RTF.finditer(text)):
        if brace:
            depth += 1 if brace == "{" else -1
            if depth < skip:
                skip = 0
        elif skip:
            continue
        elif word in _RTF_SKIP or symbol == "*":
            skip = depth
        elif word in _RTF_SPACE:
            out.append(" ")
        elif word == "uc" and number:
            stand_ins = max(int(number), 0)
        elif word == "u" and number:
            out.append(chr(int(number) % 0x10000))
            drop = stand_ins
        elif hexed or plain:
            piece = plain or bytes.fromhex(hexed).decode("cp1252", "replace")
            out.append(piece[drop:])
            drop = max(drop - len(piece), 0)
        elif symbol in ("\\", "{", "}"):
            out.append(symbol)
    return "".join(out)


class _Budget(io.FileIO):
    """The file as zipfile sees it: a total read budget, so a huge directory is refused."""

    def __init__(self, fd: int) -> None:
        super().__init__(fd, "rb", closefd=False)
        self.left = _ZIP_BUDGET

    def read(self, n: int | None = -1) -> bytes:
        if n is None or n < 0:
            n = max(os.fstat(self.fileno()).st_size - self.tell(), 0)
        if n > self.left:
            raise OSError("over the read budget")
        data = super().read(n)
        self.left -= len(data)
        return data


def _office(fd: int, part: str) -> str | None:
    with _Budget(fd) as raw, zipfile.ZipFile(raw) as archive:
        info = archive.getinfo(part)
        # other methods decompress without a limit in zipfile
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            return None
        if info.file_size > _PART_MAX or info.compress_size > _PACKED_MAX:
            return None
        with archive.open(info) as stream:
            data = stream.read(_PART_BYTES)
    text = _decode(data, len(data) == _PART_BYTES)
    return None if text is None else _strip_xml(text)


def _strip_xml(text: str) -> str:
    """Tags away by pattern, no XML parser: declared entities are never expanded."""
    return html.unescape(_TAG.sub("", _XML_BREAK.sub(" ", text)))


def _pdf(fd: int, deadline: float) -> str | None:
    """First page through pdftotext, which reads the open fd as its stdin."""
    tool = next((p for p in _PDFTOTEXT if os.access(p, os.X_OK)), None)
    if tool is None:
        return None
    tool = os.path.realpath(tool)  # the sandbox sees the real path
    argv = [tool, "-q", "-l", "1", "-enc", "UTF-8", "--", "/dev/fd/0", "-"]
    if os.path.exists(_SANDBOX):  # present but failing to apply gives no output, so None
        argv = [_SANDBOX, "-D", f"TOOL={tool}", "-p", _PROFILE, *argv]
    memory = str(_MEMORY_KB) if sys.platform == "linux" else ""
    proc = subprocess.Popen(
        ["/bin/sh", "-c", _LIMITS, "sh", str(_CPU_SECONDS), memory, *argv],
        stdin=fd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin"},
        process_group=0,
    )
    try:
        out = _drain(proc.stdout.fileno(), deadline)
    finally:
        _kill_group(proc)
        proc.stdout.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1)
    return None if out is None else out.decode("utf-8", "replace")


def _drain(pipe: int, deadline: float) -> bytes | None:
    """Output up to the end or the cap; None when the deadline passes first."""
    poller = select.poll()
    poller.register(pipe, select.POLLIN)
    out = bytearray()
    while len(out) < _PDF_BYTES:
        left = deadline - time.monotonic()
        if left <= 0 or not poller.poll(left * 1000):
            return None
        piece = os.read(pipe, _PDF_BYTES - len(out))
        if not piece:
            break
        out += piece
    return bytes(out)


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill our own child and, while it still leads it, its group.

    Until the child is reaped (`returncode` is None) its pid, and so the group number, cannot
    be given to anyone else; nothing here may call `wait` or `poll` before. The child can move
    into another group, ours included, so it is also killed by pid. The group kill is for what
    it started: nothing under the macOS sandbox, which denies fork, but anything without one.
    """
    pid = proc.pid
    if proc.returncode is not None or pid <= 1:
        return
    if pid != os.getpgrp():  # never our own group
        try:
            group = os.getpgid(pid)
        except ProcessLookupError:  # macOS: dead but not reaped, its children may still run
            group = pid
        if group == pid:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


def _clean(text: str, chars: int) -> str | None:
    """Collapsed, only visible characters, at most `chars`."""
    # cut before NFC, which is slow on long runs of combining marks
    text = unicodedata.normalize("NFC", " ".join(text.split())[: chars * 4])
    text = "".join(c if names.safe_text(c) else " " for c in text)
    return " ".join(text.split())[:chars].rstrip() or None
