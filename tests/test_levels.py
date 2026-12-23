"""`levels` (A17): the folders that are full enough for another level."""

import json
import os
from pathlib import Path

import pytest

from tidyfold import cli, folders, lock, plan, taxonomy
from tidyfold import run as runstate

CATS = [
    {"name": "Medien", "description": "pictures and films of every kind here"},
    {"name": "Papiere", "description": "letters and other written papers of mine"},
]
SUBS = (
    taxonomy.Category("Bilder", "photos taken with a camera or phone", ()),
    taxonomy.Category("Filme", "moving pictures recorded or bought by me", ()),
)


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "data"
    for sub in ("data", "runs"):
        (root / sub).mkdir(exist_ok=True)
    (root / "data" / "categories.json").write_text(json.dumps(CATS))
    return root


@pytest.fixture
def target(tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    return folder


def make(root, target, **overrides):
    real, key = lock.resolve(target)
    overrides = {"young_seconds": 0, "fill_threshold": 2, **overrides}
    return runstate.create(root, real, key, overrides=overrides, private=False)


def put(target, folder, count, stem="zqname"):
    (target / folder).mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (target / folder / f"{stem}{i}.txt").write_text("x")


def levels(capfd, run, *before):
    rc = cli.main([*before, "levels", run.id])
    out, err = capfd.readouterr()
    assert (rc, err) == (0, "")
    return json.loads(out)


def full(out):
    return {f["folder"]: f["entries"] for f in out["folders"]}


@pytest.mark.parametrize(("count", "listed"), [(1, False), (2, False), (3, True)])
def test_listed_only_above_the_threshold(root, target, capfd, count, listed):
    put(target, "Medien", count)
    out = levels(capfd, make(root, target))
    assert full(out) == ({"Medien": count} if listed else {})
    assert (out["fill_threshold"], out["not_counted"]) == (2, [])


def test_missing_folders_and_loose_entries_are_not_listed(root, target, capfd):
    put(target, "Sachen", 9)
    put(target, "_Unklar", 9)
    out = levels(capfd, make(root, target))
    assert (out["folders"], out["not_counted"]) == ([], [])


def test_entries_that_tidyfold_just_moved_count(root, target, capfd):
    """The count is `plan.entries`: a move of ours does not make an old file young."""
    put(target, "Medien", 3)
    for path in (target / "Medien").iterdir():
        os.utime(path, (1_600_000_000, 1_600_000_000))  # ctime is now, as after a rename
    run = make(root, target, young_seconds=3600)
    assert levels(capfd, run)["folders"] == []  # control: without a journal they are young
    book = run.open_journal()
    for path in sorted((target / "Medien").iterdir()):
        st = os.lstat(path)
        line = {"op": "move", "state": "done", "src": path.name, "dst": f"Medien/{path.name}"}
        ids = {"dev": st.st_dev, "ino": st.st_ino, "ctime_ns": st.st_ctime_ns}
        book.append(line | ids | {"whole": False})
    assert full(levels(capfd, run)) == {"Medien": 3}


def test_count_is_the_population_of_plan(root, target, capfd):
    put(target, "Medien", 3)
    (target / "Medien" / ".hidden").write_text("x")
    (target / "Medien" / "half.part").write_text("x")
    (target / "Medien" / "Sonstiges").mkdir()
    assert full(levels(capfd, make(root, target))) == {"Medien": 3}


def test_subcategory_folders(root, target, capfd):
    put(target, "Medien/Bilder", 3)
    put(target, "Medien/Filme", 1)
    put(target, "Medien", 3, stem="rest")
    run = make(root, target)
    before = levels(capfd, run)
    # without a list the two folders are just entries of Medien
    assert before["folders"] == [
        {"folder": "Medien", "entries": 5, "subcategories": False, "further_level": True}
    ]
    runstate.record_subcategories(run, "Medien", SUBS)
    after = levels(capfd, run)
    assert after["folders"] == [
        {"folder": "Medien", "entries": 3, "subcategories": True, "further_level": True},
        {"folder": "Medien/Bilder", "entries": 3, "subcategories": False, "further_level": True},
    ]


@pytest.mark.parametrize(("depth", "further"), [(1, False), (2, False), (3, True)])
def test_max_depth(root, target, capfd, depth, further):
    put(target, "Medien/Bilder", 3)
    run = make(root, target, max_depth=depth)
    runstate.record_subcategories(run, "Medien", SUBS)
    out = levels(capfd, run)
    assert [(f["folder"], f["further_level"]) for f in out["folders"]] == [
        ("Medien/Bilder", further)
    ]
    assert out["max_depth"] == depth


def test_refused_and_unreadable_folders_have_a_fixed_reason(root, target, tmp_path, capfd):
    put(tmp_path, "elsewhere", 9)
    os.symlink(tmp_path / "elsewhere", target / "Medien")
    (target / "Papiere").write_text("a file with the name of a category")
    out = levels(capfd, make(root, target))
    assert out["folders"] == []
    assert out["not_counted"] == [
        {"folder": "Medien", "reason": "refused"},
        {"folder": "Papiere", "reason": "not_a_folder"},
    ]


def test_unreadable_folder(root, target, capfd, monkeypatch):
    put(target, "Medien", 9)
    real = plan.entries

    def fail(run, root_fd, folder):
        if folder == "Medien":
            raise PermissionError(13, "zqsecret")
        return real(run, root_fd, folder)

    monkeypatch.setattr(plan, "entries", fail)
    out = levels(capfd, make(root, target))
    assert out["not_counted"] == [{"folder": "Medien", "reason": "unreadable"}]


def test_vault_as_category_folder_is_not_counted(root, target, capfd):
    put(target, "Medien", 9)
    (target / "Medien" / ".obsidian").mkdir()
    out = levels(capfd, make(root, target))
    assert (out["folders"], out["not_counted"]) == (
        [],
        [{"folder": "Medien", "reason": "refused"}],
    )


@pytest.mark.parametrize("before", [[], ["--private-names"]], ids=["plain", "private"])
def test_no_entry_name_in_the_output(root, target, capfd, before):
    put(target, "Medien", 3, stem="zq\x1b\u202ename")
    out = levels(capfd, make(root, target), *before)
    text = json.dumps(out)
    assert "zq" not in text and full(out) == {"Medien": 3}


def test_root_fd_is_closed(root, target, capfd, monkeypatch):
    put(target, "Medien", 3)
    opened = []
    real = folders.open_root

    def spy(path, key):
        opened.append(real(path, key))
        return opened[-1]

    monkeypatch.setattr(folders, "open_root", spy)
    levels(capfd, make(root, target))
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_target_gone_is_refused_with_fixed_text(root, target, capfd):
    run = make(root, target)
    target.rename(Path(f"{target}-away"))
    rc = cli.main(["levels", run.id])
    out, err = capfd.readouterr()
    assert (rc, out) == (2, "") and err.startswith("tidyfold: ")


def test_a_private_run_keeps_its_errors_fixed(root, target, capfd):
    """`levels` takes the view of the run: without it the call would print the full reason."""
    real, key = lock.resolve(target)
    run = runstate.create(root, real, key, overrides={}, private=True)
    (root / run.rel / "private" / "answers.jsonl").write_bytes(b"not json\n")
    assert cli.main(["levels", run.id]) == 2
    assert capfd.readouterr().err == "tidyfold: the run state is not usable\n"
