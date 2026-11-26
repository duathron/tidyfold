"""Scan everything a public push of this repo would publish for personal data (dev tool)."""

import re
from collections.abc import Mapping
from pathlib import Path

IDENTITY_KINDS = frozenset({"author", "committer", "tagger"})

BUILTIN: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"[A-Za-z0-9._%+-]{1,64}@([A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24})"),
    "path": re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]{1,64}/"),
    "privkey": re.compile(r"-----BEGIN [A-Z ]{0,20}PRIVATE KEY-----"),
    "sk-ant": re.compile(r"sk-ant-[A-Za-z0-9_-]{10,200}"),
}

_WHITELIST_ADDR = "noreply@anthropic.com"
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
    low = addr.lower()
    if low == _WHITELIST_ADDR or low.rpartition("@")[2] in _WHITELIST_DOMAINS:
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
