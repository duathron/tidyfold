"""Tests for scripts/leak_scan.py (positives are built at runtime to avoid self-match)."""

import importlib.util
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("leak_scan", ROOT / "scripts" / "leak_scan.py")
ls = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ls)

OWN = "owner@" + "example.org"
EVIL = "x@" + "evil.org"


def hits(text, kind="data", own=None, pats=None):
    return ls.find(text, pats if pats is not None else ls.BUILTIN, kind, own)


def test_builtin_email_hit():
    assert hits("mail " + EVIL + " end") == ["email"]


def test_builtin_users_path_hit():
    assert hits("/" + "Users/" + "bob/x") == ["path"]
    assert hits("/" + "home/" + "bob/x") == ["path"]


def test_builtin_private_key_hit():
    assert hits("-----BEGIN " + "RSA PRIVATE KEY-----") == ["privkey"]
    assert hits("-----BEGIN " + "PRIVATE KEY-----") == ["privkey"]


def test_builtin_sk_ant_hit():
    assert hits("sk-" + "ant-abcdefghij12") == ["sk-ant"]


def test_clean_text_no_hit():
    assert hits("nothing to see /usr/bin and Users here") == []


@pytest.mark.parametrize(
    "addr",
    [
        "noreply@anthropic.com",
        "NoReply@Anthropic.COM",
        "12345+bob@users.noreply.github.com",
        "t@example.invalid",
    ],
)
def test_whitelisted_no_hit(addr):
    assert hits("a <" + addr + "> b") == []


@pytest.mark.parametrize(
    "addr",
    [
        "x@" + "users.noreply.github.com.evil.org",
        "evil@" + "example.invalid.com",
        "noreply@" + "anthropic.com.evil.org",
    ],
)
def test_whitelist_bypass_is_hit(addr):
    assert hits("a <" + addr + "> b") == ["email"]


def test_no_partial_hit_of_whitelisted():
    assert hits("noreply@anthropic.com") == []
    assert ls.email_ok("noreply@anthropic.com", "data", None)
    assert not ls.email_ok("oreply@" + "anthropic.com.x", "data", None)


def test_own_address_only_on_identity_kinds():
    for kind in ("author", "committer", "tagger"):
        assert hits("x <" + OWN + "> 1 +0000", kind, OWN) == []
    assert hits("x <" + OWN + ">", "data", OWN) == ["email"]
    assert hits("x <" + OWN + ">", "M", OWN) == ["email"]
    assert hits("x <" + OWN + ">", "author", None) == ["email"]


def test_owner_pattern_case_insensitive(tmp_path):
    f = tmp_path / "p.txt"
    f.write_text("# c\n\nMusterfirma\nallow-email: " + OWN + "\n")
    pats = ls.load_patterns(f)
    assert list(pats) == ["P1"]
    assert hits("musterFIRMA ag", pats=pats) == ["P1"]
    assert ls.read_allow_email(f) == OWN


def test_invalid_regex_raises_without_text(tmp_path):
    f = tmp_path / "p.txt"
    f.write_text("ok\n(unclosed" + "SECRETWORD\n")
    with pytest.raises(ls.PatternError) as ei:
        ls.load_patterns(f)
    assert "SECRETWORD" not in str(ei.value)
    assert "2" in str(ei.value)


def test_find_is_bounded():
    t0 = time.process_time()
    ls.find("a" * 4352, ls.BUILTIN, "data", None)
    assert time.process_time() - t0 < 0.015
