"""Tests for scripts/leak_scan.py (positives are built at runtime to avoid self-match)."""

import importlib.util
import subprocess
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


# ---------------------------------------------------------------- Task 2: stream + main

LEAK = "leak@" + "evil.org"
KEY = "sk-" + "ant-abcdefghij12"


@pytest.fixture(autouse=True)
def _git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.delenv("TIDYFOLD_DATA_DIR", raising=False)


def git(repo, *args, email="t@example.invalid", check=True):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", f"user.email={email}", "-C", str(repo), *args],
        check=check,
        capture_output=True,
        timeout=30,
    )


def init(tmp_path, name="r"):
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    return repo


def commit(repo, files, msg="m", email="t@example.invalid"):
    for name, content in files.items():
        data = content if isinstance(content, bytes) else content.encode()
        (repo / name).write_bytes(data)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg, email=email)


def scan(capsys, repo, *args):
    rc = ls.main(["--repo", str(repo), *args])
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def empty_patterns(tmp_path):
    p = tmp_path / "empty-patterns.txt"
    p.write_text("")
    return str(p)


def test_clean_repo_exit_0_with_counts(tmp_path, capsys):
    repo = init(tmp_path)
    commit(repo, {"a.txt": "hello"})
    git(repo, "tag", "-a", "v1", "-m", "release")
    rc, out, _ = scan(capsys, repo)
    assert rc == 0
    assert out.strip().splitlines()[-1] == "leak-scan: 0 hit(s), 1 blob(s), 1 commit(s), 1 tag(s)"
    assert "owner patterns: none" in out


def _old_version(repo):
    commit(repo, {"a.txt": "x " + LEAK})
    commit(repo, {"a.txt": "clean"})


def _binary(repo):
    commit(repo, {"b.bin": b"\x00\x01" + LEAK.encode() + b"\x00"})


def _merge(repo):
    commit(repo, {"a.txt": "base"})
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, {"a.txt": "side"})
    git(repo, "checkout", "-q", "main")
    commit(repo, {"a.txt": "main"})
    git(repo, "merge", "side", check=False)
    commit(repo, {"a.txt": "res " + LEAK}, msg="merge")


def _filename(repo):
    commit(repo, {LEAK + ".txt": "clean"})


def _branch(repo):
    commit(repo, {"a.txt": "clean"})
    git(repo, "branch", "leak-" + LEAK)


def _tag_message(repo):
    commit(repo, {"a.txt": "clean"})
    git(repo, "tag", "-a", "v1", "-m", "see " + LEAK)


def _tagger(repo):
    commit(repo, {"a.txt": "clean"})
    git(repo, "tag", "-a", "v1", "-m", "r", email=LEAK)


def _mailmap(repo):
    commit(repo, {"a.txt": "clean"}, email=LEAK)
    (repo / ".mailmap").write_text("Clean <t@example.invalid> <" + LEAK + ">\n")


def _invalid_utf8(repo):
    commit(repo, {"a.txt": b"\xff" + LEAK.encode() + b"\n"})


def _stash(repo):
    commit(repo, {"a.txt": "clean"})
    (repo / "a.txt").write_text("dirty " + LEAK)
    git(repo, "stash", "-q")


BUILDERS = [
    _old_version,
    _binary,
    _merge,
    _filename,
    _branch,
    _tag_message,
    _tagger,
    _mailmap,
    _invalid_utf8,
    _stash,
]


@pytest.mark.parametrize("build", BUILDERS, ids=lambda f: f.__name__)
def test_leak_found(build, tmp_path, capsys):
    repo = init(tmp_path)
    build(repo)
    rc, out, err = scan(capsys, repo)
    assert rc == 1, out + err
    assert LEAK not in out + err


def test_owner_address_rules(tmp_path, capsys):
    own = "owner@" + "example.org"
    repo = init(tmp_path)
    git(repo, "config", "user.email", own)
    commit(repo, {"a.txt": "clean"}, email=own)
    assert scan(capsys, repo)[0] == 0
    commit(repo, {"a.txt": "x " + own})
    assert scan(capsys, repo)[0] == 1
    commit(repo, {"a.txt": "author " + own})
    assert scan(capsys, repo)[0] == 1
    commit(repo, {"a.txt": "clean"}, msg="committer " + own)
    assert scan(capsys, repo)[0] == 1


def test_allow_email_from_patterns_file(tmp_path, capsys):
    own = "owner@" + "example.org"
    repo = init(tmp_path)
    commit(repo, {"a.txt": "clean"}, email=own)
    pat = tmp_path / "p.txt"
    pat.write_text("allow-email: " + own + "\n")
    assert scan(capsys, repo, "--patterns", str(pat))[0] == 0
    # null control: no file line, no git config
    assert scan(capsys, repo, "--patterns", empty_patterns(tmp_path))[0] == 1


@pytest.mark.timeout(20)
def test_one_mb_line_does_not_stall(tmp_path, capsys):
    repo = init(tmp_path)
    commit(repo, {"a.txt": "a" * 1_000_000})
    assert scan(capsys, repo)[0] == 0


def test_output_redaction(tmp_path, capsys):
    repo = init(tmp_path)
    commit(repo, {"a.txt": "mail " + LEAK + " key " + KEY + " Musterfirma"})
    pat = tmp_path / "p.txt"
    pat.write_text("Musterfirma\n")
    rc, out, err = scan(capsys, repo, "--patterns", str(pat))
    assert rc == 1
    assert "P1" in out
    for secret in (LEAK, KEY, "Musterfirma"):
        assert secret.lower() not in (out + err).lower()
    assert "email" in out and "sk-ant" in out


def test_branch_name_leak_not_printed(tmp_path, capsys):
    repo = init(tmp_path)
    commit(repo, {"a.txt": "clean"})
    git(repo, "branch", "leak-" + LEAK)
    rc, out, err = scan(capsys, repo)
    assert rc == 1 and LEAK not in out + err


def test_non_ascii_names(tmp_path, capsys):
    pat = tmp_path / "p.txt"
    pat.write_text("müller\n", encoding="utf-8")
    r1 = init(tmp_path, "r1")
    commit(r1, {"Müller.txt": "x"})
    assert scan(capsys, r1, "--patterns", str(pat))[0] == 1
    r2 = init(tmp_path, "r2")
    commit(r2, {"a.txt": "x"})
    git(r2, "branch", "müller-notes")
    assert scan(capsys, r2, "--patterns", str(pat))[0] == 1


def test_resolve_patterns(tmp_path):
    repo = tmp_path / "r"
    assert ls.resolve_patterns("x.txt", {}, repo) == Path("x.txt")
    env = {"TIDYFOLD_DATA_DIR": str(tmp_path / "d")}
    assert ls.resolve_patterns(None, env, repo) == tmp_path / "d" / "leak-patterns.txt"
    assert ls.resolve_patterns(None, {}, repo) == repo / "data" / "leak-patterns.txt"


def test_patterns_path_cells(tmp_path, capsys, monkeypatch):
    repo = init(tmp_path)
    commit(repo, {"a.txt": "Musterfirma"})
    # missing default -> none, exit by hits
    rc, out, _ = scan(capsys, repo)
    assert rc == 0 and "owner patterns: none" in out
    # env set -> env file used
    d = tmp_path / "d"
    d.mkdir()
    (d / "leak-patterns.txt").write_text("Musterfirma\n")
    monkeypatch.setenv("TIDYFOLD_DATA_DIR", str(d))
    rc, out, _ = scan(capsys, repo)
    assert rc == 1 and "P1" in out
    monkeypatch.delenv("TIDYFOLD_DATA_DIR")
    # repo data/ file used when env unset
    (repo / "data").mkdir()
    (repo / "data" / "leak-patterns.txt").write_text("Musterfirma\n")
    rc, out, _ = scan(capsys, repo)
    assert rc == 1 and "P1" in out


def test_exit_2_cases(tmp_path, capsys, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert scan(capsys, plain)[0] == 2
    empty = init(tmp_path, "empty")
    assert scan(capsys, empty)[0] == 2
    repo = init(tmp_path, "ok")
    commit(repo, {"a.txt": "clean"})
    assert scan(capsys, repo, "--patterns", str(tmp_path / "missing.txt"))[0] == 2
    bad = tmp_path / "bad.txt"
    bad.write_text("(unclosed" + "SECRETWORD\n")
    rc, out, err = scan(capsys, repo, "--patterns", str(bad))
    assert rc == 2 and "SECRETWORD" not in out + err
    assert scan(capsys, repo, "--require-owner-patterns")[0] == 2
    monkeypatch.setenv("PATH", "")
    assert scan(capsys, repo)[0] == 2


def test_default_patterns_ignored():
    def ignored(rel):
        return subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", rel], check=False, cwd=ROOT, timeout=30
        ).returncode

    assert ignored("data/leak-patterns.txt") == 0
    assert ignored("src/leak-patterns.txt") == 1  # null control


def test_kinds_data_only(tmp_path, capsys):
    pdata = tmp_path / "pd"
    pdata.mkdir()
    blob = init(pdata)
    commit(blob, {"a.txt": LEAK})
    assert scan(capsys, blob, "--kinds", "data")[0] == 1
    other = tmp_path / "po"
    other.mkdir()
    for name, build in (
        ("author", lambda r: commit(r, {"a.txt": "c"}, email=LEAK)),
        ("path", lambda r: commit(r, {LEAK + ".txt": "c"})),
        (
            "branch",
            lambda r: (commit(r, {"a.txt": "c"}), git(r, "branch", "leak-" + LEAK)),
        ),
    ):
        repo = init(other, name)
        build(repo)
        assert scan(capsys, repo, "--kinds", "data")[0] == 0, name
        assert scan(capsys, repo, "--kinds", "all")[0] == 1, name


def test_real_repo_clean(tmp_path, capsys):
    if not (ROOT / ".git").exists():
        pytest.skip("no .git in ROOT")
    shallow = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--is-shallow-repository"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    ).stdout.strip()
    if shallow == "true":
        pytest.skip("shallow clone")
    rc, out, err = scan(capsys, ROOT, "--kinds", "data", "--patterns", empty_patterns(tmp_path))
    assert rc == 0, out + err


# ---------------------------------------------------------------- FIX round 1 cells


def test_shallow_repo_exit_2(tmp_path, capsys):
    src = init(tmp_path, "src")
    commit(src, {"a.txt": "one"})
    commit(src, {"a.txt": "two"})
    dst = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", "file://" + str(src), str(dst)],
        check=True,
        capture_output=True,
        timeout=30,
    )
    rc, _, err = scan(capsys, dst)
    assert rc == 2 and "shallow" in err


def test_replace_refs_do_not_hide_leak(tmp_path, capsys):
    repo = init(tmp_path)
    commit(repo, {"a.txt": "base"})
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, {"a.txt": "x " + LEAK})
    leaky = git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    commit(repo, {"a.txt": "clean"})
    commit(repo, {"a.txt": "clean2"})
    clean = git(repo, "rev-parse", "main").stdout.decode().strip()
    git(repo, "replace", leaky, clean)
    rc, out, err = scan(capsys, repo)
    assert rc == 1, out + err


@pytest.mark.parametrize(
    "text",
    [
        "dir=/" + "Users/someone",
        "dir=/" + "home/someone",
        "C:\\" + "Users\\someone",
        "c:\\" + "Users\\someone\\x",
        "/" + "Users/someone.",
    ],
)
def test_home_path_variants(text):
    assert hits(text) == ["path"]


BREW = "/" + "home/" + "linuxbrew"


@pytest.mark.parametrize("rest", ["", "/.linuxbrew/bin", " x", '"', "\\x", "'"])
def test_linuxbrew_folder_is_no_user(rest):
    assert hits("PATH=" + BREW + rest) == []


@pytest.mark.parametrize(
    "text",
    [
        BREW + "er/x",
        BREW + "er",
        BREW + ".",
        BREW + "-2/x",
        "/" + "home/" + "linuxbre/x",
        "/" + "home/" + "alinuxbrew/x",
        "/" + "Users/" + "linuxbrew/x",
        "C:\\" + "Users\\" + "linuxbrew",
        BREW + " and " + "/" + "home/" + "bob/x",
    ],
)
def test_only_that_one_name_is_skipped(text):
    assert hits(text) == ["path"]


def test_home_path_overlong_and_plain_no_hit():
    assert hits("/" + "Users/" + "a" * 70) == []
    assert hits("/Users and /home only") == []


def test_utf16le_email_found(tmp_path, capsys):
    repo = init(tmp_path)
    commit(repo, {"a.txt": ("see " + LEAK + " end").encode("utf-16-le")})
    rc, out, err = scan(capsys, repo)
    assert rc == 1, out + err


def test_idn_email_domain():
    assert hits("bob@" + "müller.de") == ["email"]
    assert hits("bob@" + "users.noreply.github.com") == []


@pytest.mark.parametrize(
    "text",
    [
        "C:\\\\" + "Users\\\\" + "bob\\\\x",
        "/" + "users/" + "bob/x",
        "c:\\\\" + "users\\\\" + "bob",
        "bob@" + "россия.рф",
        "user@" + "bücher.中国",
        "b" + "ö@" + "gmail.com",
        "C:" + "\\" * 3 + "Users" + "\\" * 3 + "bob",
        "C:" + "\\" * 4 + "Users" + "\\" * 4 + "bob",
        '"bo' + 'b"@' + "gmail.com",
        "<bo" + "b>@" + "gmail.com",
    ],
)
def test_generic_leak_cells(text):
    assert len(hits(text)) == 1


def test_lone_quote_local_part_no_hit():
    assert hits('"@' + "AGENTS.md") == []


def test_find_is_bounded_unicode():
    t0 = time.process_time()
    ls.find("ö" * 4352, ls.BUILTIN, "data", None)
    ls.find("a@" * 2176, ls.BUILTIN, "data", None)
    assert time.process_time() - t0 < 0.05


def _straddle_repo(tmp_path):
    repo = init(tmp_path)
    commit(repo, {"a.txt": "a" * 4090 + " " + LEAK + " " + "b" * 3000})
    return repo


def test_leak_straddles_window_boundary(tmp_path, capsys):
    rc, out, err = scan(capsys, _straddle_repo(tmp_path))
    assert rc == 1, out + err


def test_overlap_zero_mutant_is_red(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "OVERLAP", 0)
    line = b"a" * 4090 + (" " + LEAK + " ").encode() + b"b" * 10
    assert not any(ls.find(w, ls.BUILTIN, "data", None) for w in ls.windows(line))
    monkeypatch.setattr(ls, "OVERLAP", 320)
    assert any(ls.find(w, ls.BUILTIN, "data", None) for w in ls.windows(line))


def test_timeout_exit_2(tmp_path, capsys, monkeypatch):
    repo = init(tmp_path)
    commit(repo, {"a.txt": "clean"})

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("git", 30)

    monkeypatch.setattr(ls.subprocess, "run", boom)
    assert scan(capsys, repo)[0] == 2


# --- S2 row T10: the Dependabot sign-off address ----------------------------------------------

DEPENDABOT_LINE = "Signed-off-by: dependabot[bot] <support@" + "github.com>"


@pytest.mark.parametrize("addr", ["support@github.com", "Support@GitHub.com"])
def test_t10_support_address_is_allowed(addr):
    assert hits("a <" + addr + "> b") == []


@pytest.mark.parametrize(
    "addr",
    ["other@" + "github.com", "usupport@" + "github.com", "support@" + "github.com.evil"],
)
def test_t10_other_github_addresses_are_hits(addr):
    assert hits("a <" + addr + "> b") == ["email"]


def test_t10_dependabot_commit_message_is_clean(tmp_path, capsys):
    repo = init(tmp_path)
    commit(repo, {"a.txt": "clean"}, msg="bump x\n\n" + DEPENDABOT_LINE)
    assert scan(capsys, repo)[0] == 0
