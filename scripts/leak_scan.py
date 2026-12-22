"""Scan everything a public push of this repo would publish for personal data (dev tool).

The built-in patterns are a heuristic (generic delimiter deny-lists, not allow-lists).
Other encodings (UTF-16BE, base64, compressed blobs) are not decoded. The authoritative
check is owner patterns with ``--require-owner-patterns`` (A22d).
Known-open: ``user@localhost`` (no dot), fullwidth ``＠`` and URL-encoded ``%40`` are not
detected by the built-ins; owner patterns are authoritative.
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path

IDENTITY_KINDS = frozenset({"author", "committer", "tagger"})

_D = r"\s@<>\"'(),;:\[\]"  # e-mail delimiters; everything else (incl. Unicode) is name text
_L = r"\s@(),;:\[\]"  # local-part delimiters: quotes and angle brackets are allowed
_SEP = r"(?:/|\\+)"
_NAME = r"[^/\\\s\"']"
BUILTIN: dict[str, re.Pattern[str]] = {
    "email": re.compile(rf"(?![\"'<>]+@)[^{_L}]{{1,64}}@[^{_D}]{{1,253}}\.[^{_D}.]{{2,63}}"),
    "path": re.compile(
        # Homebrew has one fixed folder below home on Linux: public, not a user
        rf"(?:/(?:users/|home/(?!linuxbrew(?!{_NAME})))|[a-z]:{_SEP}users{_SEP})"
        rf"{_NAME}{{1,64}}(?!{_NAME})",
        re.IGNORECASE,
    ),
    "privkey": re.compile(r"-----BEGIN [A-Z ]{0,20}PRIVATE KEY-----"),
    "sk-ant": re.compile(r"sk-ant-[A-Za-z0-9_-]{10,200}"),
}

_WHITELIST_ADDRS = frozenset(
    {
        "noreply@anthropic.com",
        "support@github.com",
    }
)
_WHITELIST_DOMAINS = frozenset({"users.noreply.github.com", "example.invalid"})


class PatternError(Exception):
    def __init__(self, line_no: int) -> None:
        super().__init__(f"invalid owner pattern at line {line_no}")
        self.line_no = line_no


def _lines(path: Path) -> list[tuple[int, str]]:
    out = []
    for no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if line and not line.startswith("#"):
            out.append((no, line))
    return out


def load_patterns(path: Path) -> dict[str, re.Pattern[str]]:
    pats: dict[str, re.Pattern[str]] = {}
    for no, line in _lines(path):
        if line.startswith("allow-email:"):
            continue
        try:
            pats[f"P{len(pats) + 1}"] = re.compile(line, re.IGNORECASE)
        except re.error:
            raise PatternError(no) from None
    return pats


def read_allow_email(path: Path) -> str | None:
    for _, line in _lines(path):
        if line.startswith("allow-email:"):
            return line.split(":", 1)[1].strip() or None
    return None


def email_ok(addr: str, header_kind: str, own: str | None) -> bool:
    low = addr.lstrip("<\"'").lower()  # wrapper left of the address is not part of it
    if low in _WHITELIST_ADDRS or low.rpartition("@")[2] in _WHITELIST_DOMAINS:
        return True
    return bool(own) and header_kind in IDENTITY_KINDS and low == own.lower()


def find(
    window: str, patterns: Mapping[str, re.Pattern[str]], header_kind: str, own: str | None
) -> list[str]:
    ids: list[str] = []
    for pid, pat in patterns.items():
        if pid == "email":
            if any(not email_ok(m.group(0), header_kind, own) for m in pat.finditer(window)):
                ids.append(pid)
        elif pat.search(window):
            ids.append(pid)
    return ids


WINDOW = 4096
OVERLAP = 320
_PATH_KINDS = frozenset({"M", "D", "C", "R"})
_REF_KINDS = frozenset({"commit", "reset", "tag"})
_ESCAPES = {ord("n"): 10, ord("t"): 9, ord("\\"): 92, ord('"'): 34}


class ScanError(Exception):
    """The scan could not be completed."""


def unquote_c(raw: bytes) -> bytes:
    """Resolve git C-quoting (``"..."`` with octal and simple escapes)."""
    if len(raw) < 2 or raw[:1] != b'"' or raw[-1:] != b'"':
        return raw
    body, out, i = raw[1:-1], bytearray(), 0
    while i < len(body):
        c = body[i]
        if c != 92 or i + 1 >= len(body):
            out.append(c)
            i += 1
        elif 48 <= body[i + 1] <= 55:
            j = i + 1
            while j < len(body) and j < i + 4 and 48 <= body[j] <= 55:
                j += 1
            out.append(int(body[i + 1 : j], 8) & 0xFF)
            i = j
        else:
            out.append(_ESCAPES.get(body[i + 1], body[i + 1]))
            i += 2
    return bytes(out)


def _split_quoted(rest: bytes) -> list[bytes]:
    """Split ``C``/``R`` operands: each is a quoted string or runs to the next space."""
    parts, i = [], 0
    while i < len(rest):
        if rest[i : i + 1] == b'"':
            j = i + 1
            while j < len(rest) and rest[j : j + 1] != b'"':
                j += 2 if rest[j : j + 1] == b"\\" else 1
            parts.append(rest[i : j + 1])
            i = j + 2
        else:
            j = rest.find(b" ", i)
            j = len(rest) if j < 0 else j
            parts.append(rest[i:j])
            i = j + 1
    return parts


def header_text(line: bytes) -> tuple[str, str]:
    """Return (kind, text) for a header line; C-quoted operands are unquoted first."""
    kind_b, _, rest = line.partition(b" ")
    kind = kind_b.decode("utf-8", "replace")
    if kind == "M":
        parts = rest.split(b" ", 2)
        rest = b" ".join(parts[:2] + [unquote_c(parts[2])]) if len(parts) == 3 else rest
    elif kind == "D":
        rest = unquote_c(rest)
    elif kind in ("C", "R"):
        rest = b" ".join(unquote_c(p) for p in _split_quoted(rest))
    elif kind in _REF_KINDS:
        rest = unquote_c(rest)
    return kind, (kind_b + b" " + rest).rstrip(b" ").decode("utf-8", "replace")


def windows(line: bytes) -> Iterator[str]:
    if len(line) <= WINDOW:
        yield line.decode("utf-8", "replace")
        return
    step = WINDOW - OVERLAP
    i = 0
    while True:
        yield line[i : i + WINDOW].decode("utf-8", "replace")
        if i + WINDOW >= len(line):
            return
        i += step


def stream(repo: Path) -> Iterator[tuple[int, str, str, str]]:
    """Yield (line_no, context, header_kind, window) over ``git fast-export --all``."""
    argv = ["git", "-C", str(repo), "fast-export", "--all", "--signed-tags=strip"]
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=err, env=_git_env())
        try:
            assert proc.stdout is not None
            line_no, context = 0, ""
            while True:
                raw = proc.stdout.readline()
                if not raw:
                    break
                line = raw.rstrip(b"\n")
                line_no += 1
                head, _, num = line.partition(b" ")
                if head == b"data" and num.isdigit():
                    for piece in proc.stdout.read(int(num)).split(b"\n"):
                        variants = [piece]
                        if b"\x00" in piece:
                            variants.append(piece.replace(b"\x00", b""))
                        for v in variants:
                            for w in windows(v):
                                yield line_no, context, "data", w
                        line_no += 1
                    line_no -= 1
                    continue
                kind, text = header_text(line)
                if kind in ("blob", "commit", "tag", "reset"):
                    context = text
                elif kind == "mark" and context == "blob":
                    context = "blob " + text.partition(" ")[2]
                for w in windows(text.encode("utf-8", "replace")):
                    yield line_no, context, kind, w
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        if proc.returncode != 0:
            raise ScanError(f"git fast-export failed (rc {proc.returncode})")


def resolve_patterns(argv_path: str | None, env: Mapping[str, str], repo: Path) -> Path:
    if argv_path:
        return Path(argv_path)
    data_dir = env.get("TIDYFOLD_DATA_DIR")
    return (Path(data_dir) if data_dir else repo / "data") / "leak-patterns.txt"


def _git_env() -> dict[str, str]:
    return {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}


def _is_shallow(repo: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--is-shallow-repository"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env=_git_env(),
    )
    return proc.stdout.strip() == "true"


def _git_user_email(repo: Path) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "config", "user.email"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env=_git_env(),
    )
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _safe_context(ctx: str, patterns: Mapping[str, re.Pattern[str]], own: str | None) -> str:
    """Refs/paths in a label may themselves be the leak: never print those."""
    if find(ctx, patterns, "data", own):
        return ctx.partition(" ")[0] + " <redacted>"
    return ctx


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="leak_scan")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--patterns")
    ap.add_argument("--require-owner-patterns", action="store_true")
    ap.add_argument("--kinds", choices=("all", "data"), default="all")
    args = ap.parse_args(argv)
    repo = Path(args.repo)
    try:
        pfile = resolve_patterns(args.patterns, os.environ, repo)
        owner: dict[str, re.Pattern[str]] = {}
        own = None
        if pfile.is_file():
            owner = load_patterns(pfile)
            own = read_allow_email(pfile)
        elif args.patterns:
            print("leak-scan: patterns file missing", file=sys.stderr)
            return 2
        if args.require_owner_patterns and not owner:
            print("leak-scan: owner patterns required but none loaded", file=sys.stderr)
            return 2
        if own is None:
            own = _git_user_email(repo)
        if _is_shallow(repo):
            print("leak-scan: shallow repository, history incomplete", file=sys.stderr)
            return 2
        print(f"owner patterns: {len(owner) or 'none'}")
        patterns = {**BUILTIN, **owner}
        seen: set[tuple[int, str]] = set()
        counts = {"blob": 0, "commit": 0, "tag": 0}
        hit_lines = 0
        for line_no, context, kind, window in stream(repo):
            if kind in counts:
                counts[kind] += 1
            if args.kinds == "data" and kind != "data":
                continue
            for pid in find(window, patterns, kind, own):
                if (line_no, pid) in seen:
                    continue
                seen.add((line_no, pid))
                label = _safe_context(context, patterns, own)
                print(f"HIT stream:{line_no} {label} {pid}")
                hit_lines += 1
        if counts["commit"] == 0:
            print("leak-scan: no commits scanned", file=sys.stderr)
            return 2
    except (OSError, subprocess.TimeoutExpired, ScanError, PatternError, UnicodeDecodeError) as exc:
        print(f"leak-scan: incomplete: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(
        f"leak-scan: {hit_lines} hit(s), {counts['blob']} blob(s), "
        f"{counts['commit']} commit(s), {counts['tag']} tag(s)"
    )
    return 1 if hit_lines else 0


if __name__ == "__main__":
    sys.exit(main())
