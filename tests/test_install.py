"""`install.sh`: the plugin through two `claude plugin` commands and one line in the profile.

Every run has its own HOME and a stand-in `claude`. Most tests use a stand-in `bin/tidyfold` too;
the last ones start the real one, with an Ollama port that nothing listens on.
"""

import os
import re
import shlex
import shutil
import stat
import sys
from pathlib import Path

import pytest
from subproc import run_group

REPO = Path(__file__).resolve().parents[1]
INSTALL = REPO / "install.sh"
BASE_PYTHON = os.path.realpath(sys.executable)
LINE = 'export TIDYFOLD_DATA_DIR="$HOME/tidyfold-data"'
COMMENT = "# added by tidyfold install.sh: one data folder for tidyfold"
ADDED = f"{COMMENT}\n{LINE}\n"

CLAUDE = """#!/bin/sh
printf '%s\\n' claude "$@" >>"$STUB_LOG"
[ "$3" != add ] || [ "$STUB_FAIL" != add ] || exit 1
[ "$2" != install ] || [ "$STUB_FAIL" != install ] || exit 1
"""

PROGRAM = """#!/bin/sh
if [ "$1" = --version ]; then
    [ -z "$STUB_NO_PYTHON" ] || { echo "tidyfold: Python 3.12 or newer is required" >&2; exit 2; }
    echo "tidyfold 0.0.0"
    exit 0
fi
printf '%s\\n' program "$@" "data=$TIDYFOLD_DATA_DIR" >>"$STUB_LOG"
printf '%s\\n' "$STUB_DOCTOR"
exit "${STUB_RC:-0}"
"""

OK = '{"checks": [{"id": "platform", "ok": true, "text": "fine"}], "ok": true}'
NOT_OK = (
    '{"checks": [{"id": "platform", "ok": true, "text": "fine"}, '
    '{"id": "categories", "ok": false, "text": "there is no category list; run it"}, '
    '{"id": "calibration", "ok": null, "text": "a note"}, '
    '{"id": "model", "ok": false, "text": "the model is absent"}], "ok": false}'
)


def executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


class Box:
    """A clone, a HOME, a current folder and a PATH folder with the stand-in `claude`."""

    def __init__(self, tmp: Path, clone: str = "clone", home: str = "home"):
        self.tmp = tmp
        self.clone = tmp / clone
        self.home = tmp / home
        self.cwd = tmp / "cwd"
        self.tools = tmp / "tools"
        self.log = tmp / "calls.log"
        self.home.mkdir(exist_ok=True)
        self.cwd.mkdir()
        executable(self.tools / "claude", CLAUDE)
        executable(self.clone / "bin" / "tidyfold", PROGRAM)
        (self.clone / ".claude-plugin").mkdir()
        (self.clone / ".claude-plugin" / "marketplace.json").write_text("{}")
        self.script = self.clone / "install.sh"
        shutil.copyfile(INSTALL, self.script)
        self.path = f"{self.tools}:/usr/bin:/bin"

    def edit(self, old: str, new: str) -> None:
        """For what a test cannot fake from outside: the user id and the system name."""
        text = self.script.read_text(encoding="utf-8")
        assert text.count(old) == 1, old
        self.script.write_text(text.replace(old, new), encoding="utf-8")

    def system(self, name: str) -> None:
        self.edit('"$(command -p uname -s)"', f'"{name}"')

    def run(self, *args, script=None, cwd=None, shell="/bin/zsh", **env):
        full = {
            "PATH": self.path,
            "HOME": str(self.home),
            "SHELL": shell,
            "STUB_LOG": str(self.log),
            "STUB_FAIL": "",
            "STUB_NO_PYTHON": "",
            "STUB_DOCTOR": OK,
            **env,
        }
        argv = ["/bin/sh", "--", str(script or self.script), *args]
        return run_group(argv, env=full, cwd=cwd or self.cwd, timeout=30)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def plugin_calls(self) -> list[str]:
        real = str(self.clone.resolve())
        return ["claude", "plugin", "marketplace", "add", real] + [
            "claude",
            "plugin",
            "install",
            "tidyfold@tidyfold",
        ]

    def state(self) -> dict:
        """Every entry of the HOME, the clone and the current folder."""
        out = {}
        for top in (self.home, self.clone, self.cwd):
            for path in [top, *sorted(top.rglob("*"))]:
                st = os.lstat(path)
                if stat.S_ISLNK(st.st_mode):
                    content = os.readlink(path)
                elif stat.S_ISREG(st.st_mode):
                    content = path.read_bytes()
                else:
                    content = None
                out[str(path)] = (st.st_mode, content)
        return out


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def test_mode_and_syntax():
    assert stat.S_IMODE(INSTALL.stat().st_mode) == 0o755
    rc, _out, err = run_group(["/bin/sh", "-n", str(INSTALL)], env={"PATH": "/usr/bin:/bin"})
    assert (rc, err) == (0, "")


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
def test_shellcheck():
    env = {"PATH": os.environ["PATH"]}
    rc, out, _err = run_group([shutil.which("shellcheck"), "-s", "sh", str(INSTALL)], env=env)
    assert rc == 0, out


def test_first_run(box):
    rc, out, err = box.run()
    assert (rc, err) == (0, ""), out
    data = f"data={box.home}/tidyfold-data"
    assert box.calls() == [*box.plugin_calls(), "program", "doctor", data]
    assert (box.home / ".zshrc").read_text() == ADDED
    assert "Added the TIDYFOLD_DATA_DIR line" in out
    assert "The check found no problem.\n" in out
    assert out.endswith("Next: open a new terminal, run claude, then type /tidyfold:tidyfold\n")
    assert not (box.home / "tidyfold-data").exists()


def test_second_run_changes_nothing(box):
    box.run()
    before = box.state()
    rc, out, _err = box.run()
    assert rc == 0
    assert box.state() == before
    assert "already names TIDYFOLD_DATA_DIR" in out
    # the line is this script's, so the check still knows the folder
    assert box.calls()[-3:] == ["program", "doctor", f"data={box.home}/tidyfold-data"]


@pytest.mark.parametrize("args", [["--nope"], ["--dry-run", "x"], ["--help", "-x"], [""]])
def test_unknown_argument(box, args):
    before = box.state()
    rc, out, err = box.run(*args)
    assert (rc, out) == (2, "")
    assert "Unknown argument" in err
    assert box.state() == before
    assert box.calls() == []


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help(box, flag):
    before = box.state()
    assert box.run(flag) == (0, "usage: sh install.sh [--dry-run] [--help]\n", "")
    assert box.state() == before
    assert box.calls() == []


def test_root_is_refused(box):
    box.edit('"$(command -p id -u)"', '"0"')
    before = box.state()
    rc, out, err = box.run()
    assert (rc, out, err) == (2, "", "install.sh: Do not run this as root.\n")
    assert box.state() == before
    assert box.calls() == []


def refused(box, message: str, *args, **env) -> None:
    before = box.state()
    rc, _out, err = box.run(*args, **env)
    assert rc == 1, err
    assert message in err
    assert box.state() == before
    assert box.calls() == []


@pytest.mark.parametrize("kind", ["folder", "file"])
def test_no_claude(box, kind):
    """What is there cannot be run."""
    claude = box.tools / "claude"
    if kind == "folder":
        claude.rename(box.tmp / "gone")
        claude.mkdir()
    else:
        claude.chmod(0o644)
    refused(box, "The command claude was not found.")


@pytest.mark.parametrize("kind", ["folder", "file"])
def test_claude_that_cannot_be_run_is_passed_over(box, kind):
    other = box.tmp / "other"
    if kind == "folder":
        (other / "claude").mkdir(parents=True)
    else:
        executable(other / "claude", "#!/bin/sh\nexit 9\n").chmod(0o644)
    assert box.run(PATH=f"{other}:{box.path}")[0] == 0
    assert box.calls()[:9] == box.plugin_calls()


def test_no_python(box):
    refused(box, "tidyfold does not start", STUB_NO_PYTHON="1")


@pytest.mark.parametrize("missing", ["bin/tidyfold", ".claude-plugin/marketplace.json"])
def test_not_a_clone(box, missing):
    (box.clone / missing).rename(box.tmp / "gone")
    refused(box, "must stay in the tidyfold clone")


def test_home_not_a_full_path(box):
    refused(box, "HOME is not set", HOME="home")


@pytest.mark.parametrize("step", ["add", "install"])
def test_failed_plugin_command_leaves_the_profile(box, step):
    (box.home / ".zshrc").write_text("alias a=b\n")
    before = box.state()
    rc, _out, err = box.run(STUB_FAIL=step)
    assert rc == 1
    assert "failed." in err
    assert box.state() == before
    assert "program" not in box.calls()
    assert ("install" in box.calls()) == (step == "install")


def test_variable_in_the_environment(box):
    other = str(box.tmp / "other data")
    before = box.state()
    rc, out, _err = box.run(TIDYFOLD_DATA_DIR=other)
    assert rc == 0
    assert box.state() == before
    assert f"already set to {other};" in out
    assert box.calls()[-1] == f"data={other}"


def test_empty_variable_counts_as_not_set(box):
    box.run(TIDYFOLD_DATA_DIR="")
    assert (box.home / ".zshrc").read_text() == ADDED


@pytest.mark.parametrize(
    "text",
    [
        "TIDYFOLD_DATA_DIR=/x; export TIDYFOLD_DATA_DIR\n",
        "  export TIDYFOLD_DATA_DIR=/x\n",
        "\xff\0\nexport TIDYFOLD_DATA_DIR=/x",
        # a commented copy of the script's line is not the script's line
        f"# {LINE}\nexport TIDYFOLD_DATA_DIR=/x\n",
    ],
)
def test_profile_already_names_it(box, text):
    profile = box.home / ".zshrc"
    profile.write_bytes(text.encode("latin-1"))
    before = box.state()
    rc, out, _err = box.run()
    assert rc == 0
    assert box.state() == before
    assert "already names TIDYFOLD_DATA_DIR" in out
    # another value: the check would look at the wrong folder, so it is not run
    assert "The check was skipped" in out
    assert "program" not in box.calls()


def test_read_only_profile_that_names_it(box):
    profile = box.home / ".zshrc"
    profile.write_text(f"{LINE}\n")
    profile.chmod(0o400)
    before = box.state()
    rc, out, err = box.run()
    assert (rc, err) == (0, "")
    assert "already names TIDYFOLD_DATA_DIR" in out
    assert box.state() == before


# data that is already in the clone


def fill(box, what: str) -> None:
    if what == "list":
        (box.clone / "data").mkdir()
        (box.clone / "data" / ".gitkeep").touch()
        (box.clone / "data" / "categories.json").write_text("{}")
    elif what == "run":
        (box.clone / "runs" / "20260101-000000-abcd").mkdir(parents=True)
    elif what == "hidden":
        (box.clone / "runs").mkdir()
        (box.clone / "runs" / ".lock").touch()
    elif what == "near a marker":
        (box.clone / "data").mkdir()
        (box.clone / "data" / "old.gitkeep").touch()
    elif what == "a file":
        (box.clone / "data").write_text("x")
    else:
        (box.clone / "data").symlink_to("nowhere")


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
@pytest.mark.parametrize("shell", ["/bin/zsh", "/usr/bin/fish"])
@pytest.mark.parametrize("what", ["list", "run", "hidden", "near a marker", "a file", "dangling"])
def test_data_in_the_clone_stays_in_use(box, what, shell, args):
    fill(box, what)
    before = box.state()
    rc, out, err = box.run(*args, shell=shell)
    assert (rc, err) == (0, "")
    assert box.state() == before
    real = box.clone.resolve()
    assert f"tidyfold already has data in the clone ({real}); it stays in use" in out
    assert "no profile was changed.\nDeleting the clone deletes that data.\n" in out
    assert "export " not in out
    if args:
        assert f"Would run: {real}/bin/tidyfold doctor\n" in out
    else:
        assert box.calls()[-1] == f"data={real}"


@pytest.mark.parametrize("folder", ["data", "runs"])
def test_clone_folder_that_cannot_be_listed(box, folder):
    (box.clone / folder).mkdir()
    (box.clone / folder).chmod(0o300)
    try:
        rc, out, _err = box.run()
    finally:
        (box.clone / folder).chmod(0o700)
    assert rc == 0
    assert "already has data in the clone" in out
    assert not (box.home / ".zshrc").exists()


@pytest.mark.parametrize("names", [[], [".gitkeep"], [".DS_Store"], [".DS_Store", ".gitkeep"]])
def test_only_gitkeep_is_not_data(box, names):
    for folder in ("data", "runs"):
        (box.clone / folder).mkdir()
        for name in names:
            (box.clone / folder / name).touch()
    rc, out, _err = box.run()
    assert rc == 0
    assert "data in the clone" not in out
    assert (box.home / ".zshrc").read_text() == ADDED


@pytest.mark.parametrize("env", [{}, {"TIDYFOLD_DATA_DIR": "/elsewhere"}])
def test_a_named_folder_comes_before_data_in_the_clone(box, env):
    fill(box, "list")
    (box.home / ".zshrc").write_text(f"{LINE}\n")
    out = box.run(**env)[1]
    assert "data in the clone" not in out
    assert box.calls()[-1] == f"data={env.get('TIDYFOLD_DATA_DIR', f'{box.home}/tidyfold-data')}"


ALSO = "The clone also holds data in data/ or runs/; with this profile line it "


@pytest.mark.parametrize(
    ("text", "data", "said"),
    [
        (f"{LINE}\n", True, ALSO + "is not used.\n"),
        ("export TIDYFOLD_DATA_DIR=/x\n", True, ALSO + "may not be used.\n"),
        (f"{LINE}\n", False, None),
    ],
)
def test_named_profile_and_data_in_the_clone(box, text, data, said):
    if data:
        fill(box, "list")
    (box.home / ".zshrc").write_text(text)
    rc, out, err = box.run()
    assert (rc, err) == (0, "")
    if said:
        assert said in out
    else:
        assert "also holds data" not in out


@pytest.mark.parametrize("linked", [False, True])
def test_the_clone_that_is_the_data_folder(tmp_path, linked):
    """Its data is what the line of this script names: nothing to warn about."""
    box = Box(tmp_path, clone="clone" if linked else "home/tidyfold-data")
    if linked:
        (box.home / "tidyfold-data").symlink_to(box.clone)
    fill(box, "list")
    (box.home / ".zshrc").write_text(f"{LINE}\n")
    rc, out, _err = box.run()
    assert rc == 0
    assert "also holds data" not in out


# a variable that only this terminal may have

NEW_TERMINAL = "A new terminal may not have it; add it to your shell profile to keep this folder.\n"


@pytest.mark.parametrize(
    ("shell", "profile", "warned"),
    [
        ("/bin/zsh", None, True),
        ("/bin/zsh", "# TIDYFOLD_DATA_DIR=/x\n", True),
        ("/bin/zsh", "export TIDYFOLD_DATA_DIR=/x\n", False),
        ("/usr/bin/fish", "export TIDYFOLD_DATA_DIR=/x\n", True),
    ],
)
def test_variable_set_only_here(box, shell, profile, warned):
    fill(box, "list")
    if profile:
        (box.home / ".zshrc").write_text(profile)
    value = str(box.tmp / "a 'b' \"c\" $d")
    before = box.state()
    rc, out, err = box.run(shell=shell, TIDYFOLD_DATA_DIR=value)
    assert (rc, err) == (0, "")
    assert box.state() == before
    assert f"already set to {value};" in out
    assert (NEW_TERMINAL in out) == warned


# zsh may keep its profile in a folder that only ~/.zshenv knows


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
@pytest.mark.parametrize("text", ["ZDOTDIR=$HOME/zd\n", "  export ZDOTDIR=~/zd"])
def test_zdotdir_only_in_zshenv(box, text, args):
    (box.home / ".zshenv").write_text(text)
    before = box.state()
    rc, out, err = box.run(*args)
    assert (rc, err) == (0, "")
    assert box.state() == before
    assert f"{box.home}/.zshenv names ZDOTDIR" in out
    assert f"Add this line to your shell profile yourself:\n  {LINE}\n" in out


@pytest.mark.parametrize(
    ("text", "shell", "zdotdir", "used"),
    [
        ("# ZDOTDIR=/x\n", "/bin/zsh", "", ".zshrc"),
        ("ZDOTDIR=/x\n", "/bin/zsh", "zd", "zd/.zshrc"),
        ("ZDOTDIR=/x\n", "/bin/bash", "", ".bashrc"),
    ],
)
def test_zshenv_that_does_not_matter(box, text, shell, zdotdir, used):
    box.system("Linux")
    (box.home / ".zshenv").write_text(text)
    (box.home / "zd").mkdir()
    env = {"ZDOTDIR": str(box.home / zdotdir)} if zdotdir else {}
    assert box.run(shell=shell, **env)[0] == 0
    assert (box.home / used).read_text() == ADDED


@pytest.mark.parametrize("text", [f"# {LINE}\n", "   \t#TIDYFOLD_DATA_DIR=/x\n"])
def test_commented_line_does_not_count(box, text):
    profile = box.home / ".zshrc"
    profile.write_text(text)
    assert box.run()[0] == 0
    assert profile.read_text() == text + ADDED


@pytest.mark.parametrize(
    ("text", "want"),
    [("alias a=b", "alias a=b\n"), ("alias a=b\n", "alias a=b\n"), ("", "")],
)
def test_line_end(box, text, want):
    profile = box.home / ".zshrc"
    profile.write_text(text)
    profile.chmod(0o640)
    assert box.run()[0] == 0
    assert profile.read_text() == want + ADDED
    assert stat.S_IMODE(profile.stat().st_mode) == 0o640


def test_profile_that_is_a_link(box):
    target = box.home / "dotfiles"
    target.write_text("alias a=b\n")
    (box.home / ".zshrc").symlink_to("dotfiles")
    assert box.run()[0] == 0
    assert os.readlink(box.home / ".zshrc") == "dotfiles"
    assert target.read_text() == "alias a=b\n" + ADDED


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
@pytest.mark.parametrize("kind", ["read only", "write only", "folder", "dangling", "no folder"])
def test_profile_that_cannot_be_changed(box, kind, args):
    profile = box.home / ".zshrc"
    env = {}
    if kind in ("read only", "write only"):
        profile.write_text("alias a=b\n")
        profile.chmod(0o400 if kind == "read only" else 0o200)
    elif kind == "folder":
        profile.mkdir()
    elif kind == "dangling":
        profile.symlink_to("nowhere")
    else:
        env["ZDOTDIR"] = str(box.home / "none")
        profile = box.home / "none" / ".zshrc"
    before = box.state() if kind != "write only" else None
    rc, out, err = box.run(*args, **env)
    assert rc == 1
    assert f"The file {profile} cannot be changed." in err
    assert LINE in err
    assert "denied" not in err  # nothing was tried that could only fail
    assert "Next:" not in out
    if before is not None:
        assert box.state() == before
    else:
        profile.chmod(0o600)
        assert profile.read_text() == "alias a=b\n"


def test_relative_zdotdir(box):
    (box.cwd / "zd").mkdir()
    before = box.state()
    rc, _out, err = box.run(ZDOTDIR="zd")
    assert rc == 1
    assert LINE in err
    assert box.state() == before


def test_relative_zdotdir_that_names_it_is_not_read(box):
    (box.cwd / "zd").mkdir()
    (box.cwd / "zd" / ".zshrc").write_text(f"{LINE}\n")
    before = box.state()
    rc, out, err = box.run(ZDOTDIR="zd")
    assert rc == 1
    assert "The file zd/.zshrc cannot be changed." in err
    assert "already names" not in out
    assert box.state() == before


def test_new_profile_in_a_folder_without_write_permission(box):
    box.home.chmod(0o500)
    try:
        rc, _out, err = box.run()
    finally:
        box.home.chmod(0o700)
    assert rc == 1
    assert "cannot be changed" in err
    assert list(box.home.iterdir()) == []


def test_zdotdir(box):
    (box.home / "zd").mkdir()
    assert box.run(ZDOTDIR=str(box.home / "zd"))[0] == 0
    assert (box.home / "zd" / ".zshrc").read_text() == ADDED
    assert not (box.home / ".zshrc").exists()


def profiles(box) -> dict[str, str]:
    return {p.name: p.read_text() for p in box.home.iterdir()}


@pytest.mark.parametrize(
    ("system", "there", "used"),
    [
        ("Linux", [], ".bashrc"),
        ("Linux", [".profile", ".bash_profile"], ".bashrc"),
        ("Darwin", [], ".bash_profile"),
        ("Darwin", [".bash_profile", ".bash_login", ".profile"], ".bash_profile"),
        ("Darwin", [".bash_login", ".profile"], ".bash_login"),
        ("Darwin", [".profile"], ".profile"),
        ("Darwin", [".bashrc"], ".bash_profile"),
    ],
)
def test_bash_profile(box, system, there, used):
    box.system(system)
    for name in there:
        (box.home / name).write_text(f"# {name}\n")
    assert box.run(shell="/usr/local/bin/bash")[0] == 0
    want = {name: f"# {name}\n" for name in there}
    want[used] = want.get(used, "") + ADDED
    assert profiles(box) == want


def test_dangling_bash_profile_is_not_passed_over(box):
    box.system("Darwin")
    (box.home / ".profile").write_text("x=1\n")
    (box.home / ".bash_profile").symlink_to("nowhere")
    assert box.run(shell="/bin/bash")[0] == 1
    assert (box.home / ".profile").read_text() == "x=1\n"
    assert not (box.home / "nowhere").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="the real system name of this machine")
def test_real_system_name(box):
    assert box.run(shell="/bin/bash")[0] == 0
    assert list(profiles(box)) == [".bash_profile"]


@pytest.mark.parametrize("shell", ["/usr/bin/fish", "/bin/sh", ""])
def test_other_shell(box, shell):
    before = box.state()
    rc, out, _err = box.run(shell=shell)
    assert rc == 0
    assert box.state() == before
    assert "not zsh or bash" in out
    assert f"  {LINE}\n" in out
    assert box.calls()[-1] == f"data={box.home}/tidyfold-data"


@pytest.mark.parametrize(
    "shell",
    [
        "/bin/sh",
        pytest.param(
            "/bin/zsh", marks=pytest.mark.skipif(not Path("/bin/zsh").exists(), reason="no zsh")
        ),
    ],
)
def test_the_added_line_gives_the_right_value(tmp_path, shell):
    box = Box(tmp_path, home="my home")
    assert box.run()[0] == 0
    code = '. "$1"; printf %s "$TIDYFOLD_DATA_DIR"'
    argv = [shell, "-c", code, "x", str(box.home / ".zshrc")]
    rc, out, _err = run_group(argv, env={"HOME": str(box.home)}, cwd=box.cwd)
    assert (rc, out) == (0, f"{box.home}/tidyfold-data")


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
def test_dry_run(box, args):
    """The second case is the null control: without the option the same box changes."""
    (box.home / ".zshrc").write_text("alias a=b")
    before = box.state()
    rc, out, err = box.run(*args)
    assert (rc, err) == (0, "")
    if not args:
        assert box.state() != before
        assert box.calls() != []
        return
    assert box.state() == before
    assert box.calls() == []
    real = box.clone.resolve()
    for said in (
        "Dry run: nothing is changed.",
        f"Would run: claude plugin marketplace add {real}",
        "Would run: claude plugin install tidyfold@tidyfold",
        f"Would add this line to {box.home}/.zshrc:",
        f"  {LINE}",
        f"Would run: {real}/bin/tidyfold doctor",
    ):
        assert f"{said}\n" in out
    assert "Next:" not in out


@pytest.mark.parametrize("name", ["with space", "a'b", 'a"b', "a$(touch x)b", "-dash", "ü *"])
def test_odd_clone_folder(tmp_path, name):
    box = Box(tmp_path, clone=name)
    rc, _out, err = box.run()
    assert (rc, err) == (0, "")
    assert box.calls()[:9] == box.plugin_calls()
    assert list(box.cwd.iterdir()) == []


def test_bare_name_inside_the_clone(tmp_path):
    box = Box(tmp_path, clone="-dash")
    assert box.run(script="install.sh", cwd=box.clone)[0] == 0
    assert box.calls()[:9] == box.plugin_calls()


def test_through_links(box):
    """Absolute link, relative link to it with a leading dash, neither in the current folder."""
    links = box.tmp / "links"
    links.mkdir()
    (links / "first").symlink_to(box.script)
    (links / "-second").symlink_to("first")
    for name in ("first", "-second"):
        box.log.unlink(missing_ok=True)
        assert box.run(script=links / name)[0] == 0
        assert box.calls()[:9] == box.plugin_calls()


PLANTED = (
    "claude",
    "python3",
    "python3.12",
    "id",
    "readlink",
    "uname",
    "grep",
    "tail",
    "tr",
    "sed",
)


def plant(box) -> Path:
    mark = box.tmp / "planted"
    for name in PLANTED:
        executable(box.cwd / name, f'#!/bin/sh\necho {name} >>"{mark}"\n')
    return mark


@pytest.mark.parametrize("shell", ["/bin/zsh", "/bin/bash"])
def test_nothing_from_the_current_folder_is_started(box, shell):
    mark = plant(box)
    (box.home / ".zshrc").write_text("x=1")
    (box.cwd / "link").symlink_to(box.script)
    rc, _out, err = box.run(script="link", shell=shell, PATH=f".::{box.path}")
    assert rc == 0, err
    assert not mark.exists(), mark.read_text()
    assert box.calls()[:9] == box.plugin_calls()


@pytest.mark.parametrize("path", [".", "", "relative:."])
def test_claude_only_in_the_current_folder(box, path):
    mark = plant(box)
    refused(box, "The command claude was not found.", PATH=path)
    assert not mark.exists(), mark.read_text()


def test_what_is_not_ok(box):
    rc, out, _err = box.run(STUB_DOCTOR=NOT_OK, STUB_RC="1")
    assert rc == 0
    assert (
        "Not ready yet:\n- there is no category list; run it\n- the model is absent\n"
        "In a new terminal, in the clone, run: ./bin/tidyfold categories --init en\n"
    ) in out
    assert "a note" not in out and "fine" not in out


def test_no_category_hint_without_that_problem(box):
    doctor = NOT_OK.replace("there is no category list", "other")
    out = box.run(STUB_DOCTOR=doctor, STUB_RC="1")[1]
    assert "- the model is absent\n" in out
    assert "categories --init" not in out


def test_check_that_does_not_run(box):
    rc, out, _err = box.run(STUB_DOCTOR="broken", STUB_RC="3")
    assert rc == 0
    assert "The check did not run" in out


# the README


def install_section(text: str) -> str:
    return text.partition("\n## Install\n")[2].partition("\n## ")[0]


def test_the_readme_says_what_the_script_does():
    said = " ".join(install_section((REPO / "README.md").read_text(encoding="utf-8")).split())
    for claim in (
        "sh install.sh --dry-run",
        "sh install.sh",
        "claude plugin marketplace add",
        "claude plugin install tidyfold@tidyfold",
        "claude plugin uninstall tidyfold@tidyfold",
        "claude plugin marketplace remove tidyfold",
        LINE,
        "`~/.zshrc`",
        "`$ZDOTDIR`",
        "`~/.bashrc`",
        "`~/.bash_profile`",
        "`~/.bash_login`",
        "`~/.profile`",
        "It only appends",
        "uses no `sudo`, downloads nothing itself and deletes nothing",
        "If nothing names `TIDYFOLD_DATA_DIR` yet",
        "already holds data in `data/` or `runs/`",
        "`~/.zshenv` names `ZDOTDIR`",
        "the data can end up inside the clone, and deleting the clone deletes it",
        "`~/.claude/plugins/cache/tidyfold`",
    ):
        assert claim in said, claim
    for false in ("two separate stores", "runs from the plugin cache"):
        assert false not in said, false


def test_the_script_has_no_other_writers():
    """Backs "no sudo, downloads nothing, deletes nothing": the words are not in the script."""
    words = set(shlex.split(INSTALL.read_text(encoding="utf-8"), comments=True))
    banned = {"sudo", "curl", "wget", "git", "rm", "rmdir", "mv", "cp", "chmod", "ln", "mkdir"}
    assert words & banned == set()
    redirects = re.findall(r'[^2&\s<>]?>>?\s*"?\$?\w+', INSTALL.read_text(encoding="utf-8"))
    assert [r for r in redirects if "profile" in r] == ['>>"$profile']


# the real launcher and the real `doctor`


def real_clone(box) -> None:
    for part in ("bin", "src"):
        shutil.copytree(
            REPO / part,
            box.clone / part,
            ignore=shutil.ignore_patterns("__pycache__"),
            dirs_exist_ok=True,
        )
    (box.tools / "python3.12").symlink_to(BASE_PYTHON)
    config = box.home / "tidyfold-data" / "data" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"ollama_port": 1}')


def test_real_launcher_and_doctor(box):
    real_clone(box)
    data = box.home / "tidyfold-data"
    before = [(p, p.stat().st_mode) for p in sorted(data.rglob("*"))]
    rc, out, err = box.run()
    assert (rc, err) == (0, ""), out
    assert "Not ready yet:\n" in out
    assert "- there is no category list; run `tidyfold categories --init de` (or en)\n" in out
    assert "- Ollama is not reachable; start Ollama, then run doctor again\n" in out
    assert "categories --init en\n" in out
    assert [(p, p.stat().st_mode) for p in sorted(data.rglob("*"))] == before
    assert not list(box.clone.rglob("__pycache__"))


def test_planted_python_with_the_real_launcher(box):
    real_clone(box)
    mark = plant(box)
    rc, _out, err = box.run(PATH=f".:{box.path}")
    assert rc == 0, err
    assert not mark.exists(), mark.read_text()
