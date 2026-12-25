"""A14: the merge of rows and answers, the review output and the `answer` command."""

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from leakfix import leak_violations, make_fixture

from tidyfold import approve, cli, ledger, lock, plan, review, run
from tidyfold.backend import Answer

CATS = [
    {
        "name": "Dokumente",
        "description": "Texte Briefe und andere Schriften",
        "extensions": [".txt"],
    },
    {
        "name": "Medien",
        "description": "Bilder Filme Musik und Tonaufnahmen",
        "extensions": [".jpg"],
    },
    {
        "name": "Software",
        "description": "Programme und Pakete zum Installieren",
        "extensions": [".dmg"],
    },
]
SUBS = [
    {
        "name": "Briefe",
        "description": "Geschriebene Briefe an andere Leute",
        "extensions": [".txt"],
    },
    {"name": "Notizen", "description": "Kurze eigene Notizen und Listen", "extensions": [".md"]},
]


def model(pct=90, label=None, yes=90):
    """A stand-in for `backend.ask`; `label` None picks the first offered one."""

    def ask(kind, question, text, choices=None):
        if kind == "yesno":
            return Answer("yes", yes, yes)
        return Answer(label or next(iter(choices)), pct, None)

    return ask


class World:
    def __init__(self, tmp_path, capfd):
        self.capfd = capfd
        self.tmp = tmp_path
        self.root = cli.data_dir()
        (self.root / "data" / "categories.json").write_text(json.dumps(CATS))
        self.target = tmp_path / "target"
        self.target.mkdir()

    def put(self, rel, text="x"):
        path = self.target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def start(self, *, private=False, **overrides):
        real, key = lock.resolve(self.target)
        overrides = {"young_seconds": 0, **overrides}
        self.run = run.create(self.root, real, key, overrides=overrides, private=private)
        return self.run

    def plan(self, ask=None):
        if not hasattr(self, "run"):
            self.start()
        with plan.hold(self.run):
            return plan.plan_run(self.run, ask or model())

    def cli(self, *argv, rc=0):
        self.capfd.readouterr()
        got = cli.main(list(argv))
        out, err = self.capfd.readouterr()
        assert got == rc, (got, out, err)
        return json.loads(out) if out else err

    def answer(self, *argv, rc=0):
        return self.cli("answer", self.run.id, *argv, rc=rc)

    def review(self):
        return self.cli("review", self.run.id)

    def rows(self):
        return {r.src: r for r in review.effective_rows(self.run)}

    def n(self, src):
        return str(self.rows()[src].n)

    def private(self, name="review.json"):
        return self.run.root / self.run.rel / "private" / name

    def moved(self, row, op="move", whole=False):
        line = {"op": op, "state": "done", "src": row.src, "dst": f"{row.dst}/x"}
        line |= {"dev": row.dev, "ino": row.ino, "whole": whole}
        self.run.open_journal().append(line)

    def subs(self, cats=SUBS):
        path = self.tmp / "subs.json"
        path.write_text(json.dumps(cats))
        return str(path)


@pytest.fixture(autouse=True)
def no_dialog(monkeypatch):
    """Whatever the code does, no test can put a dialog on the screen."""
    fake = SimpleNamespace(
        run=lambda *a, **k: pytest.fail("a real program would have been started"),
        DEVNULL=subprocess.DEVNULL,
        PIPE=subprocess.PIPE,
        SubprocessError=subprocess.SubprocessError,
    )
    monkeypatch.setattr(approve, "subprocess", fake)


@pytest.fixture
def world(tmp_path, capfd):
    return World(tmp_path, capfd)


def stored(world):
    return run.entry_answers(world.run)


# -- the merge --------------------------------------------------------------------------------


def test_answers_are_merged_by_identity(world):
    for name in ("a.txt", "b.txt", "c.txt"):
        world.put(name)
    world.put("ordner/eins")
    world.plan(model(yes=10))  # the folder is unclear
    assert world.rows()["ordner"].dst is None and not review.movable(world.rows()["ordner"])
    world.answer("--row", world.n("a.txt"), "--to", "medien")
    world.answer("--row", world.n("b.txt"), "--skip")
    world.answer("--row", world.n("ordner"), "--whole", "--to", "Software")
    got = world.rows()
    a, b, c, folder = (got[k] for k in ("a.txt", "b.txt", "c.txt", "ordner"))
    assert (a.dst, a.how, a.sure, review.movable(a)) == ("Medien", "manual", True, True)
    assert (b.how, review.movable(b)) == ("skip", False)
    assert (c.dst, c.how) == ("Dokumente", "rule")
    assert (folder.dst, folder.whole, folder.how) == ("Software", True, "manual")


def test_a_folder_given_a_destination_moves_as_one_piece(world):
    world.put("ordner/eins")
    world.plan(model(yes=10))
    world.answer("--row", "1", "--to", "Software")
    assert world.rows()["ordner"].whole is True


def test_answer_survives_new_numbers_and_new_code(world, monkeypatch):
    """T16: the answer follows the inode, not the row number."""
    kept = world.put("b.txt")
    world.plan()
    old = world.rows()["b.txt"]
    world.answer("--row", str(old.n), "--skip")
    monkeypatch.setattr(ledger, "code_hash", lambda pkg_dir=None: "f" * 64)
    world.put("a.txt")
    world.plan()
    got = world.rows()
    assert got["b.txt"].n != old.n
    assert got["b.txt"].how == "skip" and got["a.txt"].how == "rule"
    # another file under the same name: the answer applies to nothing
    held = world.tmp / "held"
    kept.rename(held)
    world.put("b.txt", "other")
    world.plan()
    assert world.rows()["b.txt"].how == "rule"


def test_newer_row_of_a_path_replaces_the_older(world):
    path = world.put("a.txt")
    world.plan()
    path.rename(world.tmp / "held")
    world.put("a.txt", "new")
    world.plan()
    assert [(r.src, r.n) for r in review.effective_rows(world.run)] == [("a.txt", 2)]
    assert len(review.effective_rows(world.run, include_done=True)) == 2


def test_moved_rows_are_left_out_unless_asked(world):
    world.put("a.txt")
    world.put("b.txt")
    world.plan()
    world.moved(world.rows()["a.txt"])
    assert list(world.rows()) == ["b.txt"]
    assert len(review.effective_rows(world.run, include_done=True)) == 2


def test_an_undone_move_is_offered_again_and_a_second_move_is_not(world):
    """T21, with a journal written by hand: move, undo, move."""
    world.put("a.txt")
    world.plan()
    row = world.rows()["a.txt"]
    world.moved(row)
    assert world.rows() == {}
    world.moved(row, op="undo_move")
    assert world.rows() == {"a.txt": row} and review.movable(row)
    assert world.review()["ready"] == 1
    world.moved(row)
    assert world.rows() == {}


def _as_project(world):
    world.put("ordner/.git/HEAD")


def _as_pattern(world):
    path = world.root / "data" / "config.json"
    path.write_text(json.dumps({"protect_extra": ["ordner"]}))
    world.run = run.load(world.root, world.run.id)
    world.plan(model(yes=10))  # other settings: the old rows are refused until then


@pytest.mark.parametrize("change", [_as_project, _as_pattern])
def test_a_folder_that_became_protected_after_open_stays_visible(world, change):
    world.put("ordner/innen.txt")
    world.plan(model(yes=10))
    world.answer("--row", "1", "--open")
    assert world.rows() == {}  # null control: an openable folder drops out
    change(world)
    for _ in range(2):  # before and after planning again
        row = world.rows()["ordner"]
        assert (row.how, row.dst) == ("ask", None) and not review.movable(row)
        assert [a["name"] for a in world.review()["attention"]] == ["ordner"]
        world.plan(model(yes=10))


def test_open_on_a_row_that_is_whole_keeps_it(world):
    (world.tmp / "away").mkdir()
    world.start()
    (world.target / "verweis").symlink_to(world.tmp / "away")
    world.plan()
    row = world.rows()["verweis"]
    assert row.whole
    run.record_entry(world.run, row.src, row.dev, row.ino, "open")
    got = world.rows()["verweis"]
    assert (got.how, got.dst, got.reason) == ("ask", None, "cannot_open")


def test_open_does_not_drop_a_folder_that_moves_as_a_whole(world):
    """Nothing protects it, but it was moved as one piece before: it is never looked into."""
    world.put("ordner/innen.txt")
    world.plan(model(yes=10))
    row = world.rows()["ordner"]
    world.answer("--row", "1", "--open")
    assert world.rows() == {}  # null control
    world.moved(replace(row, src="elsewhere", dst="Software"), whole=True)
    got = world.rows()["ordner"]
    assert (got.reason, got.whole) == ("cannot_open", True)


def test_a_destination_that_left_the_list_is_asked_again(world):
    world.put("a.txt")
    world.plan()
    assert review.movable(world.rows()["a.txt"])
    changed = [dict(CATS[0], name="Schriften"), *CATS[1:]]
    (world.root / "data" / "categories.json").write_text(json.dumps(changed))
    row = world.rows()["a.txt"]
    assert (row.dst, row.how, row.sure, row.reason) == (None, "ask", False, "invalid_destination")


# -- review -----------------------------------------------------------------------------------


def test_review_output_and_file(world):
    for i in range(7):
        world.put(f"d{i}.txt")
    world.put("unsicher.bin")
    world.put("belegt.txt")
    world.put("Dokumente/belegt.txt")
    world.put("weg.txt")
    world.plan(model(pct=10))
    (world.target / "weg.txt").write_text("changed since planning")
    got = world.review()
    docs = next(d for d in got["destinations"] if d["to"] == "Dokumente")
    assert (docs["count"], docs["sure"], len(docs["examples"])) == (8, 8, 5)  # not the stale one
    attention = {a["name"]: a for a in got["attention"]}
    assert set(attention) == {"unsicher.bin", "belegt.txt", "weg.txt"}
    assert attention["unsicher.bin"]["to"] == "_Unklar"
    assert attention["belegt.txt"]["problem"] == "exists"
    assert attention["weg.txt"] == {
        **attention["weg.txt"],
        "problem": "stale",
        "hint": "run plan again",
    }
    assert got["ready"] == 8  # 7 files and the unsure one; never the taken name or the gone one
    ready = review.ready_rows(review.check(world.run))
    assert got["hash"] == review.list_hash(world.run, ready)
    assert {r.src for r in ready} == {*(f"d{i}.txt" for i in range(7)), "unsicher.bin"}
    path = Path(got["file"])
    assert path.is_absolute() and path == world.private()
    assert path.stat().st_mode & 0o777 == 0o600
    rows = json.loads(path.read_text())["rows"]
    assert [r["n"] for r in rows] == sorted(r["n"] for r in rows) and len(rows) == 10


def test_two_entries_with_one_name_for_one_folder_are_not_movable(world):
    world.put("x/gleich.txt")
    world.put("y/gleich.txt")
    world.put("x/allein.txt")
    world.start()
    world.plan(model(yes=10))
    for folder in ("x", "y"):
        world.answer("--row", world.n(folder), "--open")
    world.plan()
    checked = {row.src: row.problem for row in review.check(world.run)}
    assert checked == {
        "x/gleich.txt": "same_target",
        "y/gleich.txt": "same_target",
        "x/allein.txt": "",
    }
    world.answer("--row", world.n("y/gleich.txt"), "--skip")
    assert {r.problem for r in review.check(world.run)} == {""}


def test_destination_that_is_no_folder_blocks(world):
    world.put("a.txt")
    world.plan()
    assert [r.problem for r in review.check(world.run)] == [""]
    (world.tmp / "elsewhere").mkdir()
    (world.target / "Dokumente").symlink_to(world.tmp / "elsewhere")
    checked = [r.problem for r in review.check(world.run) if r.src == "a.txt"]
    assert checked == ["blocked"]
    assert review.ready_rows(review.check(world.run)) == []


def test_a_vanished_entry_is_gone_and_only_counted(world):
    for name in ("a.txt", "b.txt", "unsicher.bin"):
        world.put(name)
    world.put("ordner/c.txt")
    world.start()
    world.plan(model(pct=10, yes=10))
    world.answer("--row", world.n("ordner"), "--open")
    world.plan(model(pct=10, yes=10))
    world.answer("--row", world.n("b.txt"), "--skip")
    assert world.review()["totals"]["gone"] == 0  # null control
    for name in ("a.txt", "b.txt", "unsicher.bin", "ordner/c.txt"):
        (world.target / name).rename(world.tmp / name.replace("/", "-"))
    (world.target / "ordner").rmdir()
    (world.target / "ordner").write_text("a file where the parent folder was")
    got = world.review()
    totals = got["totals"]
    assert (totals["gone"], totals["skipped"]) == (4, 0)
    # the opened folder's path still exists, as something else: that one stays listed
    assert [(a["name"], a["problem"]) for a in got["attention"]] == [("ordner", "stale")]
    assert got["destinations"] == [] and got["ready"] == 0
    (world.target / "ordner").rename(world.tmp / "file")
    got = world.review()
    assert (got["totals"]["gone"], got["totals"]["stale"], got["attention"]) == (5, 0, [])
    assert {r.problem for r in review.check(world.run)} == {"gone"}


def test_changed_file_is_stale(world):
    path = world.put("a.txt")
    world.plan()
    assert world.review()["totals"]["stale"] == 0
    path.write_text("longer than before")
    got = world.review()
    assert got["totals"]["stale"] == 1 and got["ready"] == 0


def test_private_review_shows_placeholders_only(world):
    world.put("geheimname.txt")
    world.put("geheimordner/x")
    world.start(private=True)
    world.plan(model(yes=10))
    world.capfd.readouterr()
    assert cli.main(["review", world.run.id]) == 0
    out = world.capfd.readouterr().out
    assert "entry-" in out and "geheim" not in out
    assert json.loads(out)["file"] == str(world.private())
    assert "geheimname" in world.private().read_text()


def test_names_that_mislead_stay_escaped_in_the_file(world):
    name = "a\u202etxt.exe"
    world.put(name)
    world.plan()
    world.review()
    text = world.private().read_text()
    assert "\u202e" not in text and "\\u202e" in text
    assert json.loads(text)["rows"][0]["src"] == name


# -- answer --row ----------------------------------------------------------------------------


@pytest.mark.parametrize("dest", ["Medien/Musik", "Musik", "../x", "Dokumente/Sonstiges", ""])
def test_invalid_destination_names_the_valid_ones(world, dest):
    world.put("a.txt")
    world.plan()
    err = world.answer("--row", "1", "--to", dest, rc=2)
    assert "Dokumente, Medien, Software, _Unklar" in err
    assert stored(world) == {}


@pytest.mark.parametrize(
    "argv",
    [
        ["--row", "1"],
        ["--row", "1", "--to", "Medien", "--skip"],
        ["--row", "1", "--skip", "--open"],
        ["--row", "1", "--whole"],
        ["--row", "1", "--whole", "--skip"],
        ["--row", "1", "--open", "--to", "Medien"],
        ["--row", "1", "--skip", "--subcategories", "f"],
        ["--folder", "Medien"],
        ["--folder", "Medien", "--subcategories", "f", "--skip"],
        ["--from-file", "--skip"],
        ["--row", "99", "--skip"],
    ],
)
def test_one_way_of_answering(world, argv):
    world.put("ordner/eins")
    world.plan(model(yes=10))
    world.answer(*argv, rc=2)
    assert stored(world) == {}


@pytest.mark.parametrize("flag", [["--open"], ["--whole", "--to", "Medien"]])
def test_whole_and_open_are_for_folders(world, flag):
    world.put("a.txt")
    world.plan()
    assert "folders only" in world.answer("--row", "1", *flag, rc=2)
    assert stored(world) == {}


def test_open_then_plan_sorts_the_content(world):
    """T20, the answer side of `--open`."""
    world.put("ordner/innen.txt")
    world.plan(model(yes=10))
    world.answer("--row", "1", "--open")
    assert world.rows() == {}
    world.plan()
    row = world.rows()["ordner/innen.txt"]
    assert (row.folder, row.dst) == ("", "Dokumente")


def _project(world):
    world.put("ordner/.git/HEAD")


def _link(world):
    (world.target / "ordner").rename(world.tmp / "away")
    (world.target / "ordner").symlink_to(world.tmp / "away")


def _replaced(world):
    (world.target / "ordner").rename(world.tmp / "away")
    world.put("ordner/neu")


def _moved_whole_before(world):
    row = world.rows()["ordner"]
    world.moved(replace(row, src="elsewhere", dst="Software"), whole=True)


@pytest.mark.parametrize("change", [_project, _link, _replaced, _moved_whole_before])
def test_open_is_judged_on_the_entry_as_it_is_now(world, change):
    world.put("ordner/innen.txt")
    world.plan(model(yes=10))
    change(world)
    err = world.answer("--row", "1", "--open", rc=2)
    assert ("not current" if change in (_link, _replaced) else "cannot be opened") in err
    assert stored(world) == {}


@pytest.mark.parametrize("klass", ["cloud_folder", "protected_pattern"])
def test_open_refuses_a_unit_for_any_reason(world, monkeypatch, klass):
    world.put("ordner/innen.txt")
    world.plan(model(yes=10))
    real = plan.protect.protection

    def judged(fd, name, st, **kw):
        if name == "ordner":
            return plan.protect.Verdict(plan.protect.Klass.UNIT, klass)
        return real(fd, name, st, **kw)

    monkeypatch.setattr(plan.protect, "protection", judged)
    world.answer("--row", "1", "--open", rc=2)
    assert stored(world) == {}


# -- answer --folder -------------------------------------------------------------------------


def test_subcategories_and_level_two(world):
    """T20: level 2 from the answer side."""
    world.put("Dokumente/brief.txt")
    world.put("neu.txt")
    got = world.cli(
        "answer", world.start().id, "--folder", "dokumente", "--subcategories", world.subs()
    )
    assert got["folder"] == "Dokumente" and got["subcategories"] == ["Briefe", "Notizen"]
    world.plan()
    deep = world.rows()["Dokumente/brief.txt"]
    assert (deep.level, deep.dst) == (2, "Dokumente/Briefe")
    n = str(deep.n)
    world.answer("--row", n, "--to", "Dokumente/sonstiges")
    assert world.rows()["Dokumente/brief.txt"].dst == "Dokumente/Sonstiges"
    err = world.answer("--row", n, "--to", "Medien", rc=2)  # a level 1 folder
    assert "Dokumente/Briefe, Dokumente/Notizen, Dokumente/Sonstiges" in err
    world.answer("--row", world.n("neu.txt"), "--to", "Dokumente/Briefe", rc=2)


@pytest.mark.parametrize(
    "folder", ["Nichts", "_Unklar", "Dokumente/Sonstiges", "Dokumente/Briefe", ""]
)
def test_subcategories_need_a_category_folder(world, folder):
    world.start()
    world.answer("--folder", folder, "--subcategories", world.subs(), rc=2)
    assert run.subcategories(world.run) == {}


def test_depth_is_limited(world):
    world.start(max_depth=2)
    world.answer("--folder", "Dokumente", "--subcategories", world.subs())
    err = world.answer("--folder", "Dokumente/Briefe", "--subcategories", world.subs(), rc=2)
    assert "Release 2" in err
    assert list(run.subcategories(world.run)) == ["Dokumente"]


@pytest.mark.parametrize(
    "content",
    [b"not json", b'{"a": 1}', json.dumps(SUBS[:1]).encode(), b"x" * (1 << 20) + b"x", None],
    ids=["text", "object", "one-alone", "huge", "fifo"],
)
def test_bad_subcategory_file_stores_nothing(world, content):
    world.start()
    path = world.tmp / "subs.json"
    if content is None:
        os.mkfifo(path)
    else:
        path.write_bytes(content)
    world.answer("--folder", "Dokumente", "--subcategories", str(path), rc=2)
    assert run.subcategories(world.run) == {}


# -- answer --from-file -----------------------------------------------------------------------


def reviewed(world):
    for name in ("a.txt", "b.txt", "c.txt"):
        world.put(name)
    world.plan()
    world.review()
    return json.loads(world.private().read_text())["rows"]


def save(world, rows):
    """The rows in the file as the user would leave them; the token stays."""
    content = json.loads(world.private().read_text())
    world.private().write_text(json.dumps({**content, "rows": rows}))


def test_from_file_stores_the_changed_rows_only(world):
    rows = reviewed(world)
    rows[0]["to"] = "Medien"
    rows[1]["to"] = "skip"
    save(world, rows)
    assert world.answer("--from-file")["answered"] == 2
    got = world.rows()
    assert (got["a.txt"].dst, got["b.txt"].how, got["c.txt"].how) == ("Medien", "skip", "rule")
    assert len(stored(world)) == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("src", "b.txt"),
        ("n", 7),
        ("sure", 1),
        ("whole", True),
        ("to", "Musik"),
        ("to", None),
        ("to", 3),
        ("to", "Dokumente/Sonstiges"),
        ("extra", 1),
    ],
)
def test_one_bad_row_stores_nothing(world, field, value):
    rows = reviewed(world)
    rows[0]["to"] = "Medien"  # a good change before the bad one
    rows[2][field] = value
    save(world, rows)
    assert "row 3" in world.answer("--from-file", rc=2)
    assert stored(world) == {}
    # null control: without the bad row the good change is stored
    rows = json.loads(world.private("review.sent.json").read_text())["rows"]
    rows[0]["to"] = "Medien"
    save(world, rows)
    assert world.answer("--from-file")["answered"] == 1


@pytest.mark.parametrize("edit", [lambda r: r[:-1], lambda r: [*r, r[0]], lambda r: {"rows": r}])
def test_rows_added_or_removed_stores_nothing(world, edit):
    rows = reviewed(world)
    rows[0]["to"] = "Medien"
    save(world, edit(rows))
    world.answer("--from-file", rc=2)
    assert stored(world) == {}


def test_from_file_needs_a_review(world):
    world.put("a.txt")
    world.plan()
    assert "run `review RUN`" in world.answer("--from-file", rc=2)


def test_from_file_refuses_a_row_whose_entry_changed_since(world):
    rows = reviewed(world)
    rows[0]["to"] = "Medien"
    save(world, rows)
    (world.target / "a.txt").rename(world.tmp / "held")
    world.put("a.txt", "other file")
    world.plan()
    err = world.answer("--from-file", rc=2)
    assert "row 1 is not current" in err and "--discard-edits" in err
    assert stored(world) == {}
    assert world.cli("review", world.run.id, rc=2).count("--discard-edits") == 1


def test_an_unchanged_row_does_not_take_back_a_later_answer(world):
    reviewed(world)
    world.answer("--row", "1", "--skip")
    assert world.answer("--from-file")["answered"] == 0
    assert world.rows()["a.txt"].how == "skip"


# -- the lock and the leak witness -------------------------------------------------------------


@pytest.mark.parametrize("argv", [["review"], ["answer", "--row", "1", "--skip"], ["approve"]])
def test_every_command_holds_the_run(world, argv):
    world.put("a.txt")
    world.plan()
    with plan.hold(world.run):
        assert "in use" in world.cli(argv[0], world.run.id, *argv[1:], rc=2)
    assert stored(world) == {}


@pytest.mark.parametrize("private", [False, True], ids=["plain", "private"])
def test_leak_witness_of_these_commands(tmp_path, monkeypatch, private):
    only = [c for c in cli.iter_commands() if c.name in ("review", "answer", "approve")]
    assert len(only) == 3
    monkeypatch.setattr(cli, "iter_commands", lambda package=None: only)
    fixture = tmp_path / "fixture"
    make_fixture(fixture)
    for folder in ("data", "home"):
        (tmp_path / "w" / folder).mkdir(parents=True)
    w = tmp_path / "w"
    checked, violations = leak_violations(
        None, None, fixture, w / "data", w / "home", private=private
    )
    assert (checked, violations) == (3, [])


# -- rows against the population (gate round 2) ------------------------------------------------


def going(world):
    """What could be approved and then moved."""
    return sorted(r.src for r in review.ready_rows(review.check(world.run)))


def opened_project(world):
    """A folder with two files, asked about, opened and its children planned."""
    for name in ("projekt/a.txt", "projekt/b.txt"):
        world.put(name)
    world.plan(model(yes=10))
    n = world.n("projekt")
    world.answer("--row", n, "--open")
    world.plan(model(yes=10))
    assert going(world) == ["projekt/a.txt", "projekt/b.txt"]  # null control
    return n


def test_open_drops_a_folder_that_has_a_destination(world):
    world.put("projekt/a.txt")
    world.plan()
    assert going(world) == ["projekt"]  # null control
    world.answer("--row", world.n("projekt"), "--open")
    assert world.rows() == {}
    world.plan()
    assert set(world.rows()) == {"projekt/a.txt"} and going(world) == ["projekt/a.txt"]


@pytest.mark.parametrize(
    ("old", "new"),
    [("bericht.txt", "Bericht.txt"), ("U\u0308bersicht.txt", "\u00dcbersicht.txt")],
    ids=["case", "nfd-to-nfc"],
)
def test_one_file_has_one_row_after_a_rename_of_the_spelling(world, old, new):
    world.put(old)
    world.plan()
    (world.target / old).rename(world.target / new)
    stale = world.rows()[old]
    assert stale.problem == "gone" and not review.movable(stale)
    world.plan()
    world.answer("--row", world.n(new), "--skip")
    assert going(world) == []
    # the row of the old spelling stands for the same file, so it is not counted as gone
    assert [r.src for r in review.effective_rows(world.run)] == [new]


@pytest.mark.parametrize("marker", [".git", ".obsidian"])
def test_children_of_a_folder_that_became_protected_do_not_move(world, marker):
    n = opened_project(world)
    (world.target / "projekt" / marker).mkdir()
    for _ in range(2):  # before and after planning again
        rows = world.rows()
        assert {rows[f"projekt/{f}.txt"].problem for f in "ab"} == {"folder_closed"}
        assert going(world) == []
        got = world.review()
        assert got["closed"] == [{"folder": "projekt", "rows": 2}]
        assert got["totals"]["folder_closed"] == 2
        assert [a["name"] for a in got["attention"]] == ["projekt"]
        world.plan(model(yes=10))
    world.answer("--row", n, "--skip")
    assert going(world) == []


def test_a_folder_that_became_a_category_folder_does_not_move(world):
    world.put("Archiv/alt.txt")
    world.plan()
    assert going(world) == ["Archiv"]  # null control
    cats = [*CATS, {"name": "Archiv", "description": "alte Sachen die man nicht mehr braucht"}]
    (world.root / "data" / "categories.json").write_text(json.dumps(cats))
    for _ in range(2):
        row = world.rows()["Archiv"]
        assert row.problem == "category_folder" and not review.movable(row)
        assert going(world) == []
        assert world.review()["totals"]["left_out"] == 1
        world.plan()


def test_an_answer_for_a_row_that_is_not_current_is_refused(world):
    path = world.put("a.txt")
    world.plan()
    n = world.n("a.txt")
    path.write_text("saved again with more text")
    assert "not current (stale)" in world.answer("--row", n, "--skip", rc=2)
    assert stored(world) == {}
    world.plan()
    world.answer("--row", world.n("a.txt"), "--skip")  # null control
    assert len(stored(world)) == 1


def test_done_rows_are_listed_when_the_target_is_gone(world):
    world.put("a.txt")
    world.put("b.txt")
    world.plan()
    world.moved(world.rows()["a.txt"])
    assert review.folder_there(world.run)
    world.target.rename(world.tmp / "away")
    assert not review.folder_there(world.run)
    got = review.effective_rows(world.run, include_done=True)
    assert [(r.src, r.problem) for r in got] == [("a.txt", ""), ("b.txt", "")]
    with pytest.raises(OSError):
        review.effective_rows(world.run)


# -- the review file (gate round 2) ------------------------------------------------------------


def test_a_second_from_file_keeps_a_later_answer(world):
    rows = reviewed(world)
    rows[0]["to"] = "Medien"
    save(world, rows)
    world.answer("--from-file")
    world.answer("--row", "1", "--to", "Software")
    rows = json.loads(world.private().read_text())["rows"]
    rows[1]["to"] = "skip"
    save(world, rows)
    assert world.answer("--from-file")["answered"] == 1
    got = world.rows()
    assert (got["a.txt"].dst, got["b.txt"].how) == ("Software", "skip")


def test_a_value_restored_in_the_file_is_applied(world):
    rows = reviewed(world)
    before = rows[1]["to"]
    rows[1]["to"] = "skip"
    save(world, rows)
    world.answer("--from-file")
    rows = json.loads(world.private().read_text())["rows"]
    assert rows[1]["to"] == "skip"  # the files were written again
    rows[1]["to"] = before
    save(world, rows)
    assert world.answer("--from-file")["answered"] == 1
    assert (world.rows()["b.txt"].dst, world.rows()["b.txt"].how) == (before, "manual")


@pytest.mark.parametrize(
    "argv",
    [["review"], ["answer", "--row", "1", "--skip"], ["approve"]],
    ids=["review", "answer", "approve"],
)
def test_unread_edits_are_not_written_or_passed_over(world, argv):
    rows = reviewed(world)
    rows[0]["to"] = "skip"
    save(world, rows)
    held = world.private().read_bytes()
    err = world.cli(argv[0], world.run.id, *argv[1:], rc=2)
    assert "--from-file" in err and "--discard-edits" in err
    assert world.private().read_bytes() == held and stored(world) == {}


def test_discard_edits_moves_the_file_aside(world):
    rows = reviewed(world)
    rows[0]["to"] = "skip"
    save(world, rows)
    held = world.private().read_bytes()
    world.cli("review", world.run.id, "--discard-edits")
    kept = list(world.private().parent.glob("review.json.discarded.*"))
    assert [p.read_bytes() for p in kept] == [held]
    assert world.answer("--from-file")["answered"] == 0


def test_files_of_two_reviews_do_not_mix(world):
    """What a crash between the two writes leaves."""
    reviewed(world)
    old = world.private().read_bytes()
    world.review()
    world.private().write_bytes(old.replace(b'"to": "Dokumente"', b'"to": "Medien"', 1))
    assert "--discard-edits" in world.answer("--from-file", rc=2)
    assert stored(world) == {}
    world.cli("review", world.run.id, "--discard-edits")
    assert world.answer("--from-file")["answered"] == 0


def test_an_editor_may_add_a_bom_and_crlf(world):
    rows = reviewed(world)
    rows[0]["to"] = "Medien"
    save(world, rows)
    content = json.loads(world.private().read_text())
    text = json.dumps(content, indent=4).replace("\n", "\r\n")
    world.private().write_bytes(text.encode("utf-8-sig"))
    assert world.answer("--from-file")["answered"] == 1


@pytest.mark.parametrize(
    "damage",
    [b"5", b"{", b'{"token": 1, "rows": []}', b'{"token": "T", "rows": [5, 5, 5]}'],
    ids=["number", "broken", "token", "rows"],
)
def test_a_damaged_copy_asks_for_a_new_review(world, damage):
    reviewed(world)
    token = json.loads(world.private().read_text())["token"]
    world.private("review.sent.json").write_bytes(damage.replace(b'"T"', f'"{token}"'.encode()))
    if damage.startswith(b'{"token": "T"'):
        save(world, [5, 5, 6])
    assert "--discard-edits" in world.answer("--from-file", rc=2)
    assert stored(world) == {}
    world.cli("review", world.run.id, "--discard-edits")
    assert world.answer("--from-file")["answered"] == 0


@pytest.mark.parametrize("marker", [".git", ".obsidian"])
def test_nothing_goes_into_a_destination_that_became_protected(world, marker):
    world.put("a.txt")
    world.put("b.jpg")
    (world.target / "Dokumente").mkdir()
    world.plan()
    assert going(world) == ["a.txt", "b.jpg"]  # null control
    (world.target / "Dokumente" / marker).mkdir()
    rows = world.rows()
    assert rows["a.txt"].problem == "destination_protected" and not review.movable(rows["a.txt"])
    assert going(world) == ["b.jpg"]
    got = world.review()
    assert got["totals"]["colliding"] == 1
    assert [a["problem"] for a in got["attention"]] == ["destination_protected"]
    world.answer("--row", str(rows["a.txt"].n), "--to", "Software")  # the way out
    assert going(world) == ["a.txt", "b.jpg"]


def test_an_edit_of_the_file_leads_out_of_a_protected_destination(world):
    world.put("a.txt")
    (world.target / "Dokumente").mkdir()
    world.plan()
    (world.target / "Dokumente" / ".git").mkdir()
    rows = reviewed_now(world)
    rows[0]["to"] = "Medien"
    save(world, rows)
    assert world.answer("--from-file")["answered"] == 1
    assert going(world) == ["a.txt"]


def reviewed_now(world):
    world.review()
    return json.loads(world.private().read_text())["rows"]


def test_a_skip_whose_destination_left_the_list_stays_a_skip(world):
    world.put("a.txt")
    world.plan()
    world.answer("--row", "1", "--skip")
    changed = [dict(CATS[0], name="Schriften"), *CATS[1:]]
    (world.root / "data" / "categories.json").write_text(json.dumps(changed))
    row = world.rows()["a.txt"]
    assert (row.how, row.dst) == ("skip", None)


def test_suspicious_rows_are_counted(world):
    world.put("a.txt")
    world.plan()
    assert world.review()["totals"]["suspicious"] == 0  # null control
    world.put("rech\u202etxt.exe")
    world.plan()
    assert world.review()["totals"]["suspicious"] == 1


@pytest.mark.parametrize("kind", ["large", "fifo", "folder"])
def test_the_subcategory_file_must_be_a_small_regular_file(world, kind):
    world.put("a.txt")
    world.plan()
    path = world.tmp / "subs.json"
    if kind == "large":
        path.write_text(json.dumps(SUBS) + " " * (1 << 20))
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
    err = world.answer("--folder", "Dokumente", "--subcategories", str(path), rc=2)
    assert ("too large" if kind == "large" else "not a regular file") in err
    assert run.subcategories(world.run) == {}


# -- gate round 3 ------------------------------------------------------------------------------


def old_buffer(world, how):
    """The file as an editor holds it, with a skip in it, saved after tidyfold wrote a new one."""
    rows = reviewed(world)
    content = json.loads(world.private().read_text())
    if how == "review-again":
        world.review()
    elif how == "from-file":
        rows[1]["to"] = "Medien"
        save(world, rows)
        world.answer("--from-file")
    else:
        content["token"] = "x"
    content["rows"][0]["to"] = "skip"
    world.private().write_text(json.dumps(content))


@pytest.mark.parametrize("how", ["review-again", "from-file", "token-line"])
def test_a_save_with_another_token_is_unread(world, how):
    old_buffer(world, how)
    held = world.private().read_bytes()
    before = stored(world)
    for argv in (["review"], ["answer", "--row", "1", "--skip"], ["approve"]):
        err = world.cli(argv[0], world.run.id, *argv[1:], rc=2)
        assert "--discard-edits" in err and "--from-file" not in err
    assert "--discard-edits" in world.answer("--from-file", rc=2)
    assert world.private().read_bytes() == held and stored(world) == before
    got = world.cli("review", world.run.id, "--discard-edits")
    assert Path(got["set_aside"]).read_bytes() == held
    assert world.answer("--from-file")["answered"] == 0


@pytest.mark.parametrize("damage", ["no-copy", "broken-copy", "broken", "extra-key", "token-type"])
def test_anything_not_written_last_is_unread(world, damage):
    reviewed(world)
    content = json.loads(world.private().read_text())
    if damage == "no-copy":
        world.private("review.sent.json").rename(world.tmp / "copy")
    elif damage == "broken-copy":
        world.private("review.sent.json").write_text("{")
    elif damage == "broken":
        world.private().write_text("{")
    elif damage == "extra-key":
        world.private().write_text(json.dumps({**content, "note": 1}))
    else:
        for name in ("review.json", "review.sent.json"):
            world.private(name).write_text(json.dumps({**content, "token": 5}))
    held = world.private().read_bytes()
    assert "--discard-edits" in world.cli("review", world.run.id, rc=2)
    assert "--discard-edits" in world.answer("--from-file", rc=2)
    assert world.private().read_bytes() == held
    world.cli("review", world.run.id, "--discard-edits")


def test_a_missing_review_file_is_no_edit(world):
    reviewed(world)
    world.private().rename(world.tmp / "away")
    assert "run `review RUN`" in world.answer("--from-file", rc=2)
    world.answer("--row", "1", "--skip")
    assert "set_aside" not in world.cli("review", world.run.id, "--discard-edits")


def test_a_stale_row_of_the_file_names_both_ways_out(world):
    rows = reviewed(world)
    rows[0]["to"] = "Medien"
    rows[1]["to"] = "Medien"
    save(world, rows)
    (world.target / "a.txt").write_text("saved again with more text")
    err = world.answer("--from-file", rc=2)
    assert "row 1 is not current (stale)" in err and "--from-file" in err
    assert "--discard-edits" in err and "plan RUN" in err
    assert stored(world) == {}
    rows[0]["to"] = json.loads(world.private("review.sent.json").read_text())["rows"][0]["to"]
    save(world, rows)
    assert world.answer("--from-file")["answered"] == 1  # the first way out


@pytest.mark.parametrize("first", [True, False], ids=["first-review", "later-review"])
def test_a_stop_between_the_two_writes(world, monkeypatch, first):
    world.put("a.txt")
    world.plan()
    if not first:
        world.review()
    real = review.datafs.atomic_write
    calls = []

    def stop(*args):
        calls.append(args)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args)

    monkeypatch.setattr(review.datafs, "atomic_write", stop)
    world.cli("review", world.run.id, rc=130)
    monkeypatch.setattr(review.datafs, "atomic_write", real)
    if first:  # the copy is written first: no file of the user's, nothing to refuse
        world.cli("review", world.run.id)
    else:
        assert "--discard-edits" in world.cli("review", world.run.id, rc=2)
        world.cli("review", world.run.id, "--discard-edits")


@pytest.mark.parametrize("command", ["review", "from-file"])
def test_a_save_while_the_folder_is_looked_at_is_not_written_over(world, monkeypatch, command):
    rows = reviewed(world)
    rows[0]["to"] = "Medien"
    if command == "from-file":
        save(world, rows)
    real = review.check
    late = []

    def saved_meanwhile(run_):
        found = real(run_)
        data = world.private().read_bytes()  # raw: json may not be parsed below review
        assert b'"to": "Dokumente"' in data
        world.private().write_bytes(data.replace(b'"to": "Dokumente"', b'"to": "skip"', 1))
        late.append(world.private().read_bytes())
        return found

    monkeypatch.setattr(review, "check", saved_meanwhile)
    if command == "review":
        world.cli("review", world.run.id, rc=2)
    else:
        assert world.answer("--from-file")["answered"] == 1
    assert world.private().read_bytes() == late[0]


def test_an_opened_folder_with_another_identity_is_stale(world):
    world.put("ordner/innen.txt")
    world.plan(model(yes=10))
    world.answer("--row", "1", "--open")
    (world.target / "ordner").rename(world.tmp / "first")
    world.put("ordner/neu.txt")
    world.plan(model(yes=10))
    (world.target / "ordner").rename(world.tmp / "second")
    (world.tmp / "first").rename(world.target / "ordner")
    assert world.rows()["ordner"].problem == "stale"


def test_rows_of_a_level_folder_that_became_protected(world):
    world.put("Dokumente/brief.txt")
    world.start()
    world.answer("--folder", "Dokumente", "--subcategories", world.subs())
    world.plan()
    assert going(world) == ["Dokumente/brief.txt"]  # null control
    (world.target / "Dokumente" / ".git").mkdir()
    assert world.rows()["Dokumente/brief.txt"].problem == "folder_closed"


@pytest.mark.skipif(os.getuid() == 0, reason="root reads everything")
def test_a_folder_that_cannot_be_looked_into_is_not_gone(world):
    opened_project(world)
    (world.target / "projekt").chmod(0)
    try:
        assert {world.rows()[f"projekt/{f}.txt"].problem for f in "ab"} == {"folder_closed"}
    finally:
        (world.target / "projekt").chmod(0o700)


def test_a_value_equal_to_the_current_state_stores_nothing(world):
    reviewed(world)
    world.answer("--row", "1", "--to", "Medien")
    rows = json.loads(world.private().read_text())["rows"]
    rows[0]["to"] = "Medien"
    save(world, rows)
    assert world.answer("--from-file")["answered"] == 0


# -- gate round 4 ------------------------------------------------------------------------------


def file_to(world, src, to):
    """The user sets `to` of one row in the file."""
    rows = json.loads(world.private().read_text())["rows"]
    next(r for r in rows if r["src"] == src)["to"] = to
    save(world, rows)


def meanwhile(world, monkeypatch, data, *, stop=False):
    """While the next command looks at the folder, `data` is saved over the file."""
    real = review.check

    def saved(run_):
        monkeypatch.setattr(review, "check", real)
        found = real(run_)
        world.private().write_bytes(data)
        if stop:
            raise KeyboardInterrupt
        return found

    monkeypatch.setattr(review, "check", saved)


@pytest.mark.parametrize("stop", [False, True], ids=["finishes", "stopped"])
@pytest.mark.parametrize("by", ["file", "chat"])
def test_the_old_value_saved_again_during_from_file_is_not_passed_over(
    world, monkeypatch, by, stop
):
    """R4-1: the file then equals the copy that was there before."""
    reviewed(world)
    if by == "file":  # "skip" is stored and shown, the user changes it
        file_to(world, "a.txt", "skip")
        world.answer("--from-file")
        old = world.private().read_bytes()
        file_to(world, "a.txt", "Medien")
    else:  # the file shows the old value, the change is already stored by chat
        world.answer("--row", "1", "--to", "Medien")
        old = world.private().read_bytes()
        file_to(world, "a.txt", "Medien")
    meanwhile(world, monkeypatch, old, stop=stop)
    world.answer("--from-file", rc=130 if stop else 0)
    assert world.rows()["a.txt"].dst == "Medien"
    assert "--from-file" in world.cli("approve", world.run.id, rc=2)
    assert world.private().read_bytes() == old
    world.answer("--from-file")  # the way out takes what the file says now
    got = world.rows()["a.txt"]
    assert (got.how == "skip") if by == "file" else (got.dst == "Dokumente")
    assert world.answer("--from-file")["answered"] == 0


def test_a_stop_between_two_answers_leaves_the_file_unread(world, monkeypatch):
    reviewed(world)
    file_to(world, "a.txt", "skip")
    file_to(world, "b.txt", "skip")
    real, calls = review.runs.record_entry, []

    def stop(*args):
        calls.append(args)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args)

    monkeypatch.setattr(review.runs, "record_entry", stop)
    world.answer("--from-file", rc=130)
    monkeypatch.setattr(review.runs, "record_entry", real)
    assert "--from-file" in world.cli("review", world.run.id, rc=2)
    world.answer("--from-file")
    assert {r.how for r in world.rows().values() if r.src in ("a.txt", "b.txt")} == {"skip"}


def test_a_file_saved_broken_during_from_file_is_not_written_over(world, monkeypatch):
    reviewed(world)
    file_to(world, "a.txt", "Medien")
    meanwhile(world, monkeypatch, b"{ half saved")
    assert world.answer("--from-file")["answered"] == 1
    assert world.private().read_bytes() == b"{ half saved"


@pytest.mark.parametrize("kind", ["folder", "link", "fifo"])
def test_a_copy_that_is_no_file_is_named_before_anything_is_moved(world, kind):
    reviewed(world)
    file_to(world, "a.txt", "skip")
    held = world.private().read_bytes()
    copy = world.private("review.sent.json")
    copy.rename(world.tmp / "copy")
    if kind == "folder":
        copy.mkdir()
    elif kind == "link":
        copy.symlink_to(world.tmp / "copy")
    else:
        os.mkfifo(copy)
    err = world.cli("review", world.run.id, "--discard-edits", rc=2)
    assert "review.sent.json is not a file; rename it" in err
    assert world.private().read_bytes() == held
    assert not list(world.private().parent.glob("review.json.discarded.*"))
    copy.rename(world.tmp / "moved")  # the way out
    world.cli("review", world.run.id, "--discard-edits")


# -- gate round 5 ------------------------------------------------------------------------------


def stopped_at_the_first_answer(world, monkeypatch):
    real = review.runs.record_entry

    def stop(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(review.runs, "record_entry", stop)
    world.answer("--from-file", rc=130)
    monkeypatch.setattr(review.runs, "record_entry", real)


@pytest.mark.parametrize("value", [False, None], ids=["false", "null"])
@pytest.mark.parametrize("when", ["stopped", "during-check"])
def test_no_typed_value_makes_a_half_read_file_read(world, monkeypatch, value, when):
    """R5-1: the mark of the copy is no value the file could hold."""
    reviewed(world)
    file_to(world, "a.txt", "skip")
    rows = json.loads(world.private().read_text())["rows"]
    rows[0]["to"] = value
    typed = json.dumps({**json.loads(world.private().read_text()), "rows": rows}).encode()
    if when == "stopped":
        stopped_at_the_first_answer(world, monkeypatch)
        world.private().write_bytes(typed)
    else:
        meanwhile(world, monkeypatch, typed)
        world.answer("--from-file")
    assert "--discard-edits" in world.cli("approve", world.run.id, rc=2)
    assert "--discard-edits" in world.answer("--from-file", rc=2)  # no destination, a way out
    assert world.private().read_bytes() == typed
    world.cli("review", world.run.id, "--discard-edits")
    assert world.answer("--from-file")["answered"] == 0


def test_the_mark_alone_makes_the_file_unread(world, monkeypatch):
    """Whatever the file holds: also the copy written over it, or no file at all."""
    reviewed(world)
    file_to(world, "a.txt", "skip")
    held = world.private().read_bytes()
    stopped_at_the_first_answer(world, monkeypatch)
    marked = world.private("review.sent.json").read_bytes()
    for data in (held, marked, None):
        if data is None:
            world.private().rename(world.tmp / "away")
        else:
            world.private().write_bytes(data)
        for argv in (["review"], ["answer", "--row", "1", "--skip"], ["approve"]):
            err = world.cli(argv[0], world.run.id, *argv[1:], rc=2)
            assert "--discard-edits" in err
    assert "review RUN --discard-edits" in world.answer("--from-file", rc=2)
    world.private().write_bytes(b"{ half saved")
    assert "correct the file" in world.answer("--from-file", rc=2)  # not "run it again"
    world.cli("review", world.run.id, "--discard-edits")
    assert world.answer("--from-file")["answered"] == 0


def test_from_file_takes_a_row_changed_back_after_two_stops(world, monkeypatch):
    reviewed(world)
    old = world.private().read_bytes()
    file_to(world, "a.txt", "skip")
    real = review.check

    def stop(run_):
        raise KeyboardInterrupt

    monkeypatch.setattr(review, "check", stop)
    world.answer("--from-file", rc=130)  # "skip" is stored
    monkeypatch.setattr(review, "check", real)
    world.private().write_bytes(old)
    file_to(world, "b.txt", "skip")
    stopped_at_the_first_answer(world, monkeypatch)  # nothing new is stored
    world.private().write_bytes(old)  # both back to what the copy holds
    assert world.answer("--from-file")["answered"] == 1
    got = world.rows()
    assert (got["a.txt"].dst, got["b.txt"].dst) == ("Dokumente", "Dokumente")
    assert world.cli("review", world.run.id)["totals"]["skipped"] == 0


def test_the_second_of_two_changed_rows_saved_back_is_not_passed_over(world, monkeypatch):
    reviewed(world)
    file_to(world, "a.txt", "skip")
    one = world.private().read_bytes()
    file_to(world, "b.txt", "skip")
    meanwhile(world, monkeypatch, one)
    assert world.answer("--from-file")["answered"] == 2
    assert "--from-file" in world.cli("approve", world.run.id, rc=2)
    assert world.answer("--from-file")["answered"] == 1
    got = world.rows()
    assert (got["a.txt"].how, got["b.txt"].dst) == ("skip", "Dokumente")


def test_a_mark_that_cannot_be_written_stores_nothing(world, monkeypatch):
    reviewed(world)
    file_to(world, "a.txt", "skip")

    def full(*args):
        raise OSError("disk full")

    monkeypatch.setattr(review.datafs, "atomic_write", full)
    assert "cannot write the review file" in world.answer("--from-file", rc=2)
    assert stored(world) == {}


def test_a_from_file_without_changes_leaves_no_mark(world, monkeypatch):
    reviewed(world)
    real = review.check

    def stop(run_):
        raise KeyboardInterrupt

    monkeypatch.setattr(review, "check", stop)
    world.answer("--from-file", rc=130)
    monkeypatch.setattr(review, "check", real)
    world.review()


@pytest.mark.parametrize("mark", ["5", "[true]", '["1"]', "[[1]]"])
def test_a_damaged_mark_is_a_damaged_copy(world, mark):
    reviewed(world)
    path = world.private("review.sent.json")
    path.write_bytes(path.read_bytes().replace(b"{", b'{"reading": ' + mark.encode() + b",", 1))
    assert "--discard-edits" in world.cli("review", world.run.id, rc=2)
    assert "--discard-edits" in world.answer("--from-file", rc=2)
    world.cli("review", world.run.id, "--discard-edits")


def test_a_save_during_a_discarding_review_is_not_written_over(world, monkeypatch):
    reviewed(world)
    file_to(world, "a.txt", "skip")
    meanwhile(world, monkeypatch, b"{ half saved")
    world.cli("review", world.run.id, "--discard-edits", rc=2)
    assert world.private().read_bytes() == b"{ half saved"


# -- rows of one object ------------------------------------------------------------------------


def test_after_two_levels_and_an_undo_nothing_is_gone(world):
    world.put("a.txt")
    world.start()
    world.plan()
    top = world.rows()["a.txt"]
    (world.target / "Dokumente").mkdir()
    (world.target / "a.txt").rename(world.target / "Dokumente" / "a.txt")
    world.moved(top)
    world.answer("--folder", "Dokumente", "--subcategories", world.subs())
    world.plan()
    below = world.rows()["Dokumente/a.txt"]
    got = world.review()  # after the move: the old row is not "gone" either
    assert got["totals"]["gone"] == 0
    (world.target / "Dokumente" / "Briefe").mkdir()
    (world.target / "Dokumente" / "a.txt").rename(world.target / "Dokumente" / "Briefe" / "a.txt")
    world.moved(below)
    assert world.review()["totals"]["gone"] == 0
    (world.target / "Dokumente" / "Briefe" / "a.txt").rename(world.target / "a.txt")
    world.moved(below, op="undo_move")
    world.moved(top, op="undo_move")
    got = world.review()
    assert (got["totals"]["gone"], got["totals"]["rows"], got["ready"]) == (0, 1, 1)
    everything = review.effective_rows(world.run, include_done=True)
    assert [(r.src, r.problem) for r in everything] == [("a.txt", "")]


def test_an_old_row_of_a_moved_object_is_not_gone(world):
    world.put("a.txt")
    world.plan()
    (world.target / "a.txt").rename(world.target / "b.txt")
    world.plan()
    (world.target / "Dokumente").mkdir()
    (world.target / "b.txt").rename(world.target / "Dokumente" / "b.txt")
    world.moved(world.rows()["b.txt"])
    assert review.effective_rows(world.run) == []


def test_a_vanished_object_stays_gone_with_all_its_rows(world):
    world.put("a.txt")
    world.plan()
    (world.target / "a.txt").rename(world.target / "b.txt")
    world.plan()
    (world.target / "b.txt").rename(world.tmp / "away")
    assert world.review()["totals"]["gone"] == 2  # no row stands for the object


def test_a_removed_name_of_a_hard_link_never_becomes_ready(world):
    world.put("eins.txt")
    os.link(world.target / "eins.txt", world.target / "zwei.txt")
    world.plan()
    assert going(world) == ["eins.txt", "zwei.txt"]
    (world.target / "zwei.txt").rename(world.tmp / "away")
    assert going(world) == ["eins.txt"]
    assert world.review()["totals"]["gone"] == 0  # the object is there, under its other name


@pytest.mark.parametrize("private", [False, True], ids=["plain", "private"])
@pytest.mark.parametrize("change", ["stale", "replanned"])
def test_an_outdated_row_of_a_stopped_from_file_names_only_discarding(
    world, monkeypatch, change, private
):
    """Putting `to` back does not help for a row the copy lists as being read."""
    world.start(private=private)
    reviewed(world)
    old = world.private().read_bytes()
    file_to(world, "a.txt", "skip")
    real = review.check

    def stop(run_):
        raise KeyboardInterrupt

    monkeypatch.setattr(review, "check", stop)
    world.answer("--from-file", rc=130)  # "skip" is stored
    monkeypatch.setattr(review, "check", real)
    (world.target / "a.txt").write_text("changed since", encoding="utf-8")
    if change == "replanned":
        world.plan()
    world.private().write_bytes(old)  # `to` is the original one again
    err = world.answer("--from-file", rc=2)
    assert "review RUN --discard-edits` and then `plan RUN" in err
    assert "--from-file` again" not in err and "put back" not in err
    world.cli("review", world.run.id, "--discard-edits")
    world.plan()
    world.review()
    assert world.answer("--from-file")["answered"] == 0


def test_an_old_row_of_a_changed_entry_is_not_gone(world):
    world.put("a.txt")
    world.plan()
    (world.target / "a.txt").rename(world.target / "b.txt")
    world.plan()
    (world.target / "b.txt").write_text("changed since", encoding="utf-8")
    got = [(r.src, r.problem) for r in review.effective_rows(world.run)]
    assert got == [("b.txt", "stale")]


def test_discard_edits_without_a_review_file_leads_out_of_a_stopped_from_file(world, monkeypatch):
    """The copy carries the mark and there is nothing to set aside."""
    reviewed(world)
    file_to(world, "a.txt", "skip")
    real = review.check

    def stop(run_):
        raise KeyboardInterrupt

    monkeypatch.setattr(review, "check", stop)
    world.answer("--from-file", rc=130)  # "skip" is stored
    monkeypatch.setattr(review, "check", real)
    world.private().rename(world.tmp / "away")
    before = stored(world)
    names = sorted(p.name for p in world.private().parent.iterdir())
    got = world.cli("review", world.run.id, "--discard-edits")
    assert "set_aside" not in got
    assert stored(world) == before != {}
    assert sorted(p.name for p in world.private().parent.iterdir()) == sorted(
        [*names, "review.json"]
    )
    assert world.answer("--from-file")["answered"] == 0  # a fresh file that is read again
