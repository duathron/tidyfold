"""Fixture builder and the subprocess leak witness for every registered command."""

import contextlib
import importlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from uuid import uuid4

from subproc import SRC, child_env, run_group

from tidyfold import cli, names

NAME = "zq" + "kanarie" + "name"
CONTENT = "zq" + "inhalt" + "schnipsel"

NAME_TOKENS = ("kanarie", "zqxext", b"kanarie".hex())
CONTENT_TOKENS = ("inhaltschnipsel", b"inhaltschnipsel".hex())

# A second entry whose name carries a raw escape sequence and a bidi override.
RAW_NAME = NAME + "\x1b[31m\u202e" + ".txt"

# The one source of hostile characters: class id -> character. The fixture and the cells that
# check the detector are both derived from it. Every character here is refused by
# `names.safe_text`; newline and tab are exempt from `_raw_controls` as output layout.
HOSTILE: dict[str, str] = {
    "esc": "\x1b",
    "bidi": chr(0x202E),
    "bell": "\x07",
    "cr": "\r",
    "line-separator": chr(0x2028),
    "paragraph-separator": chr(0x2029),
    "no-break-space": chr(0x00A0),
    "private-use": chr(0xE000),
    "unassigned": chr(0x0378),
    "lone-surrogate": b"\xff".decode("utf-8", "surrogateescape"),
    "combining-only": chr(0x0301),
    "newline": "\n",
    "tab": "\t",
    "lri": chr(0x2066),
    "zwj": chr(0x200D),
    "filler": chr(0x3164),
}
# A file system may refuse a name of these two classes: errno 92 on macOS, errno 1 in the sandbox.
REFUSABLE = frozenset({"unassigned", "lone-surrogate"})
MARKER_VAR = "TIDYFOLD_WITNESS"
# Newline and tab are exempt from `_raw_controls`; a raw one in plain output is found by the class
# marker that follows it in the fixture name, so a changed name still carries the mark.
LAYOUT_RE = re.compile(r"kanarie\w*[\n\t]|[\n\t][^a-z0-9]*zqlayout", re.IGNORECASE)


def class_name(class_id: str) -> str:
    char = HOSTILE[class_id]
    mid = "zqlayout" if char in "\n\t" else "-"
    return NAME + char + mid + class_id + ".txt"


def _batch() -> tuple[str, ...]:
    cats = {"Cc", "Cf", "Zs", "Zl", "Zp"}
    skip = {0x00, 0x09, 0x0A, 0x20, 0x2F}
    pts = [
        c
        for c in range(0x110000)
        if not 0xD800 <= c <= 0xDFFF
        and c not in skip
        and (unicodedata.category(chr(c)) in cats or c in names._INVISIBLE)
    ]
    out, chunk, i = [], "", 0
    for c in pts:
        trial = chunk + chr(c)
        if len((NAME + "-batch" + str(i) + "-" + trial + ".txt").encode("utf-8")) > 200:
            out.append(NAME + "-batch" + str(i) + "-" + chunk + ".txt")
            i += 1
            trial = chr(c)
        chunk = trial
    out.append(NAME + "-batch" + str(i) + "-" + chunk + ".txt")
    return tuple(out)


BATCH = _batch()

RUN_TOKEN = "{run}"
HASH_TOKEN = "{hash}"

# The test driver: the child starts the CLI through this code. The model and the approval dialog
# are replaced here, in the child's memory; the product reads no switch for that. argv[1:3] name
# the fake package (empty for the real one), the rest goes to the CLI.
BOOT = r"""
import importlib, importlib.util, os, subprocess, sys, tempfile

if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
pkg = importlib.import_module(sys.argv[2]) if sys.argv[2] else None
from tidyfold import backend, cli, lock

lock._home = lambda: os.environ["HOME"]
# the work folder counts as the user's temp folder, so the target in it may be sorted (macOS
# refuses system folders, and pytest's folders lie in one)
tempfile.tempdir = os.path.dirname(os.environ["HOME"])


def probe(spec, path, timeout):
    if path == "/api/version":
        return ("ok", {"version": "99.0.0"})
    model = {"name": spec.model, "size": 1, "capabilities": ["decision"]}
    return ("ok", {"models": [model]})


def model_runner(argv, **kwargs):
    labels = [a.split("=")[1] for a in argv if a.startswith("--choice=")]
    out = (labels[0] if labels else "yes") + " 90%\n"
    return subprocess.CompletedProcess(argv, 0, stdout=out.encode("ascii"))


backend._get = probe
backend.find_program = lambda: "/usr/bin/ollama"
backend.ask.__kwdefaults__["runner"] = model_runner

# `approve.dialog` is looked up at call time; it answers "approved".
if importlib.util.find_spec("tidyfold.approve"):
    approve = importlib.import_module("tidyfold.approve")
    if not callable(getattr(approve, "dialog", None)):
        raise SystemExit("test driver: approve.dialog is missing")
    approve.dialog = lambda *args, **kwargs: True

# whatever the product does, no real model and no real dialog is started
real_popen = subprocess.Popen.__init__


def guarded_popen(self, args, *rest, **kwargs):
    first = args if isinstance(args, (str, bytes, os.PathLike)) else args[0]
    if os.path.basename(os.fsdecode(first)) in ("ollama", "osascript"):
        raise RuntimeError("test driver: the real program must not be started")
    real_popen(self, args, *rest, **kwargs)


subprocess.Popen.__init__ = guarded_popen
cli.run(sys.argv[3:], pkg)
"""


def _pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n" % (len(objs) + 1) + b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


def _docx(path: Path, text: str) -> None:
    types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
        'officedocument.wordprocessingml.document.main+xml"/></Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/officeDocument" Target="word/document.xml"/></Relationships>'
    )
    doc = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", doc)


def make_fixture(folder: Path) -> set[str]:
    """Create the fixture; return the ids of the `HOSTILE` classes whose file was created.

    `folder` must not exist yet.
    """
    folder.mkdir()
    (folder / (NAME + ".txt")).write_text(CONTENT, encoding="utf-8")
    (folder / RAW_NAME).write_text(CONTENT, encoding="utf-8")
    (folder / (NAME + ".pdf")).write_bytes(_pdf(CONTENT))
    _docx(folder / (NAME + ".docx"), CONTENT)
    (folder / (NAME + ".zqxext")).write_bytes(b"x")
    inner = folder / (NAME + "-dir")
    inner.mkdir()
    (inner / (NAME + "-inner.txt")).write_text(CONTENT, encoding="utf-8")
    created: set[str] = set()
    for class_id in HOSTILE:
        try:
            (folder / class_name(class_id)).write_text(CONTENT, encoding="utf-8")
        except OSError:
            if class_id not in REFUSABLE:
                raise
        else:
            created.add(class_id)
    for batch_name in BATCH:
        (folder / batch_name).write_text(CONTENT, encoding="utf-8")
    return created


def _low(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape").lower()


def _hit(text: str, tokens: tuple[str, ...]) -> bool:
    return any(t in text for t in tokens)


def _wide(tokens: tuple[str, ...]) -> tuple[str, ...]:
    """The tokens plus their utf-16-le and utf-16-be byte forms (ASCII, so latin-1 maps 1:1)."""
    forms = []
    for t in tokens:
        forms += [
            t,
            t.encode("utf-16-le").decode("latin-1"),
            t.encode("utf-16-be").decode("latin-1"),
        ]
    return tuple(forms)


def _raw_controls(text: str) -> bool:
    """True for any character the product rule (`names.safe_text`) refuses, except newline, tab."""
    return any(c not in "\n\t" and not names.safe_text(c) for c in text)


def _env_pids(marker: str, proc: Path = Path("/proc")) -> list[int]:
    """Pids whose environment holds the marker: /proc where it exists, else BSD `ps`."""
    needle = f"{MARKER_VAR}={marker}"
    hits: list[int] = []
    if (proc / "self" / "environ").exists():
        for entry in os.scandir(proc):
            if not entry.name.isdigit():
                continue
            try:
                raw = Path(entry.path, "environ").read_bytes()
            except OSError:
                continue
            if needle.encode() in raw:
                hits.append(int(entry.name))
        return hits
    out = subprocess.run(
        ["ps", "ewwaxo", "pid=,command="], capture_output=True, timeout=60, check=True
    ).stdout.decode("utf-8", "replace")
    for line in out.splitlines():
        if needle in line:
            hits.append(int(line.split(None, 1)[0]))
    return hits


def _lingering(marker: str) -> list[int]:
    """Processes still alive after the run (a short grace for the killed group); killed here.

    Limit: pids come from a snapshot. If the system reuses a pid before the kill, a foreign
    process can be hit.
    """
    pids = _env_pids(marker)
    deadline = time.monotonic() + 1.0
    while pids and time.monotonic() < deadline:
        time.sleep(0.1)
        pids = _env_pids(marker)
    # neither the test process nor its parent carries the marker, and no pid <= 1 is ours to kill:
    # any of them in the list proves a broken filter
    if any(pid <= 1 or pid in (os.getpid(), os.getppid()) for pid in pids):
        raise RuntimeError("process filter matched the test process itself")
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    return pids


def _entries(root: Path, skip: Path | None = None) -> Iterator[tuple[str, bytes | None]]:
    """Yield (POSIX relative path, content) for everything below `root` except `skip`.

    Content: the bytes of a regular file, the target text of a symlink (never followed), `b""`
    for a folder, `None` for anything else and for every `OSError`. A folder that cannot be listed
    also yields its own path with `None`; an unlistable or missing `root` yields `(".", None)`.
    FIFOs and sockets are never opened. The order is not defined.
    """
    todo = [root]
    while todo:
        folder = todo.pop()
        try:
            with os.scandir(folder) as listing:
                found = list(listing)
        except OSError:
            yield folder.relative_to(root).as_posix(), None
            continue
        for entry in found:
            path = Path(entry.path)
            if skip is not None and path == skip:
                continue
            content: bytes | None = None
            with contextlib.suppress(OSError):
                if entry.is_symlink():
                    content = os.fsencode(os.readlink(path))
                elif entry.is_dir(follow_symlinks=False):
                    content = b""
                    todo.append(path)
                elif entry.is_file(follow_symlinks=False):
                    content = path.read_bytes()
            yield path.relative_to(root).as_posix(), content


def _exempt(rel: str) -> bool:
    """Strictly inside `runs/<run>/private/`; the folder entry itself is not exempt."""
    parts = PurePosixPath(rel).parts
    return len(parts) >= 4 and parts[0] == "runs" and parts[2] == "private"


def _scan(
    label: str,
    root: Path,
    *,
    private: bool,
    data_root: bool = False,
    skip: Path | None = None,
    originals: Counter[bytes] | None = None,
) -> list[tuple[str, str]]:
    """The one set of rules for a folder tree; the shown path is `label` + the relative path.

    `originals` is given only for the target: names in paths are fine there, and so are as many
    entries with a known original content as there were originals with it. A content of `None`
    (unreadable) is a finding in every folder; only the content rules are skipped for it.
    """
    left = None if originals is None else Counter(originals)
    found: list[tuple[str, str]] = []
    for rel, content in _entries(root, skip):
        low_rel = rel.lower()
        shown = label + rel
        names = private and not (data_root and _exempt(rel))
        if names and originals is None and _hit(low_rel, NAME_TOKENS):
            found.append(("name-in-path", shown))
        if _hit(low_rel, CONTENT_TOKENS):
            found.append(("content-in-path", shown))
        if content is None:
            found.append(("unreadable-path", shown))
            continue
        if left is not None and left[content] > 0:
            left[content] -= 1
            continue
        text = _low(content)
        if names and _hit(text, _wide(NAME_TOKENS)):
            found.append(("name-in-file", shown))
        if _hit(text, _wide(CONTENT_TOKENS)):
            found.append(("content-in-file", shown))
    return found


def _import_package(package_dir: Path | None, package_name: str | None):
    if package_name is None:
        return None
    added = package_dir is not None and str(package_dir) not in sys.path
    if added:
        sys.path.insert(0, str(package_dir))
    try:
        importlib.invalidate_caches()
        return importlib.import_module(package_name)
    finally:
        if added:
            sys.path.remove(str(package_dir))


def _shape_problems(command, argvs) -> list[str]:
    if not argvs:
        return ["sample is empty"]
    problems = []
    if any(not a for a in argvs):
        problems.append("argv is empty")
    own = [a for a in argvs if a and a[0] == command.name]
    if not own:
        problems.append("sample must run the command itself")
    if command.mutating and not any("--confirm" in a for a in own):
        problems.append("mutating command needs one argv with --confirm")
    return problems


WITNESS_LIMITS = (
    (
        "only the stdout and stderr of the samples are checked, plus the files that exist after them "
        "in the command's data folder and in the folder that holds its HOME, TMPDIR, working "
        "directory and target"
    ),
    "error exits that no sample reaches are not run",
    (
        "one character per class and the batch categories Cc, Cf, Zs, Zl, Zp and the "
        "visible-blank set are planted; other refused characters only through those"
    ),
    "names in target paths are not checked, because real names belong there",
    (
        "as many target files with the content of an original as there were originals with it "
        "are not checked for names or content"
    ),
    (
        "other encodings than utf-8, utf-16 and hex, compressed data, and split, wrapped, cut "
        "or altered tokens are not found"
    ),
    (
        "process arguments, exit codes, extended attributes, system services and processes "
        "that hide the marker or do not show it yet (while starting a program) are not checked"
    ),
    "the model and the approval dialog are stand-ins: what the real ones get or show is not checked",
)


def _printed(out: str, key: str) -> str | None:
    """The string field `key` of what a step printed."""
    try:
        value = json.loads(out)[key]
    except (ValueError, KeyError, TypeError):
        return None
    return value if isinstance(value, str) else None


def leak_violations(
    package_dir: Path | None,
    package_name: str | None,
    fixture: Path,
    data: Path,
    home: Path,
    *,
    private: bool,
) -> tuple[int, list[str]]:
    """Run every command's sample in a real subprocess; return (commands checked, violations).

    `fixture` is a template folder; `data` and `home` are scratch parents under which each
    command gets its own fresh data dir and work folder (HOME, TMPDIR, cwd, target; all scanned).
    A sample may run other commands first; `{run}` in an argv stands for the `id` printed by the
    latest `start` step of the same sample, `{hash}` for the `hash` that the latest step printed.

    Limits (a witness samples; it cannot prove absence):
    - only the stdout and stderr of the samples are checked, plus the files that exist after them in the command's data folder and in the folder that holds its HOME, TMPDIR, working directory and target
    - error exits that no sample reaches are not run
    - one character per class and the batch categories Cc, Cf, Zs, Zl, Zp and the visible-blank set are planted; other refused characters only through those
    - names in target paths are not checked, because real names belong there
    - as many target files with the content of an original as there were originals with it are not checked for names or content
    - other encodings than utf-8, utf-16 and hex, compressed data, and split, wrapped, cut or altered tokens are not found
    - process arguments, exit codes, extended attributes, system services and processes that hide the marker or do not show it yet (while starting a program) are not checked
    - the model and the approval dialog are stand-ins: what the real ones get or show is not checked
    anything else is not checked
    """
    package = _import_package(package_dir, package_name)
    commands = cli.iter_commands(package)
    violations: list[str] = []
    mode = "private" if private else "plain"
    originals = Counter(c for _r, c in _entries(fixture) if c is not None)
    for command in commands:
        work = home / command.name
        dirs = {n: work / n for n in ("home", "tmp", "cwd", "target")}
        for d in dirs.values():
            d.mkdir(parents=True)
        shutil.copytree(fixture, dirs["target"], dirs_exist_ok=True)
        data_dir = data / command.name
        data_dir.mkdir(parents=True)
        argvs = command.sample(dirs["target"]) if command.sample is not None else []
        problems = _shape_problems(command, argvs)
        for p in problems:
            violations.append(f"sample-shape: {command.name} ({mode}) {p}")
        if problems:
            continue
        base_env = child_env(
            SRC,
            HOME=str(dirs["home"]),
            TMPDIR=str(dirs["tmp"]),
            TIDYFOLD_DATA_DIR=str(data_dir),
            PYTHONDONTWRITEBYTECODE="1",
        )
        output = ""
        run_id = listed = None
        for argv in argvs:
            if any(RUN_TOKEN in a for a in argv):
                if run_id is None:
                    violations.append(f"sample-failed: {command.name} ({mode}) no run id")
                    break
                argv = [a.replace(RUN_TOKEN, run_id) for a in argv]
            if any(HASH_TOKEN in a for a in argv):
                if listed is None:
                    violations.append(f"sample-failed: {command.name} ({mode}) no hash")
                    break
                argv = [a.replace(HASH_TOKEN, listed) for a in argv]
            marker = uuid4().hex
            env = {**base_env, MARKER_VAR: marker}
            full = [sys.executable, "-c", BOOT, str(package_dir or ""), package_name or ""]
            full += (["--private-names"] if private else []) + argv
            rc, out, err = run_group(full, env=env, cwd=dirs["cwd"])
            output += out + "\n" + err + "\n"
            if argv[0] == "start":
                run_id = _printed(out, "id")
            listed = _printed(out, "hash") or listed
            if rc != 0:
                violations.append(f"sample-failed: {command.name} ({mode}) rc={rc}")
            if _lingering(marker):
                violations.append(f"lingering-process: {command.name} ({mode})")
        low_out = output.lower()
        if private and _hit(low_out, _wide(NAME_TOKENS)):
            violations.append(f"name-in-output: {command.name} ({mode})")
        if _hit(low_out, _wide(CONTENT_TOKENS)):
            violations.append(f"content-in-output: {command.name} ({mode})")
        if not private and _raw_controls(output):
            violations.append(f"raw-control-in-output: {command.name} ({mode})")
        if not private and LAYOUT_RE.search(output):
            violations.append(f"raw-name-in-output: {command.name} ({mode})")
        found = _scan("data/", data_dir, private=private, data_root=True)
        found += _scan("", work, private=private, skip=dirs["target"])
        found += _scan("target/", dirs["target"], private=private, originals=originals)
        for kind, where in found:
            violations.append(f"{kind}: {command.name} ({mode}) {where}")
        if command.shows_names and not private:
            seen = _hit(low_out, NAME_TOKENS[:1]) or any(
                _hit(rel.lower(), NAME_TOKENS[:1])
                or (content is not None and _hit(_low(content), NAME_TOKENS[:1]))
                for rel, content in _entries(data_dir)
            )
            if not seen:
                violations.append(f"sample-blind: {command.name} ({mode})")
    return len(commands), violations
