"""Tests for the state files of a run (A3a)."""

import json
import os
import re
import shutil
import stat
from argparse import Namespace
from pathlib import Path, PurePosixPath

import pytest

from tidyfold import cli, config, datafs, ledger, lock, protect, run, taxonomy

CATS = (
    taxonomy.Category("Medien", "pictures and films of every kind here", (".jpg",)),
    taxonomy.Category("Papiere", "letters and other written papers of mine", ()),
)


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    (root / "runs").mkdir()
    (root / "data").mkdir()
    return root


@pytest.fixture
def target(tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    return folder


def make(root, target, *, private=False, **overrides):
    real, key = lock.resolve(target)
    return run.create(root, real, key, overrides=overrides, private=private)


def private_dir(made):
    return made.root / made.rel / "private"


def test_create_layout_and_modes(root, target):
    old = os.umask(0)
    try:
        made = make(root, target)
    finally:
        os.umask(old)
    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", made.id)
    assert made.rel == PurePosixPath("runs") / made.id
    for folder in (root / made.rel, private_dir(made)):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    files = sorted(p for p in (root / made.rel).rglob("*") if p.is_file())
    assert {p.name for p in files} == {"overrides.json", "target.json", "view-key", "run.json"}
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files)


def test_run_json_holds_no_name_and_no_path(root, target):
    made = make(root, target, private=True, protect_extra=["secret*"])
    text = (root / made.rel / "run.json").read_text()
    assert set(json.loads(text)) == {"format", "id", "created", "private_names"}
    assert "secret" not in text and "folder" not in text
    assert json.loads((private_dir(made) / "overrides.json").read_text()) == {
        "protect_extra": ["secret*"]
    }


def test_load_gives_the_created_run(root, target):
    made = make(root, target, private=True, threshold_level1=60)
    got = run.load(root, made.id)
    assert (got.target, got.key, got.private) == (made.target, made.key, True)
    assert got.effective.values["threshold_level1"] == 60
    assert got.effective.hash == made.effective.hash


@pytest.mark.parametrize(
    "bad",
    ["locks", "", ".", "..", "20260101-000000-ABCD", "20260101-000000-abcd\n", "../x", "x/y"],
)
@pytest.mark.parametrize("loader", [run.load, run.load_for_undo])
def test_bad_id_is_refused_without_a_read(root, bad, loader, monkeypatch):
    monkeypatch.setattr(datafs, "read", lambda *a: pytest.fail("a file was read"))
    with pytest.raises(run.RunError, match="no usable run"):
        loader(root, bad)


def test_unknown_id(root):
    with pytest.raises(run.RunError, match="no usable run"):
        run.load(root, "20260101-000000-abcd")


BROKEN = {
    "empty": b"",
    "not-json": b"{",
    "not-an-object": b"[1]",
    "missing-key": b'{"format": 1}',
}
HEAD_PATCHES = {
    "format-2": {"format": 2},
    "format-true": {"format": True},
    "other-id": {"id": "20260101-000000-abcd"},
    "private-text": {"private_names": "no"},
    "created-number": {"created": 1},
    "extra-key": {"extra": 1},
}
TARGET_PATCHES = {
    "relative": {"path": "folder"},
    "path-number": {"path": 1},
    "dev-text": {"dev": "1"},
    "ino-bool": {"ino": True},
    "extra-key": {"extra": 1},
    "volume-number": {"volume": 1},
    "devs-not-a-list": {"devs": 1},
    "devs-bool": {"devs": [True]},
}


@pytest.mark.parametrize("loader", [run.load, run.load_for_undo])
@pytest.mark.parametrize("name", ["run.json", "private/target.json"])
@pytest.mark.parametrize("kind", sorted(BROKEN))
def test_broken_state_file(root, target, name, kind, loader):
    made = make(root, target)
    (root / made.rel / name).write_bytes(BROKEN[kind])
    with pytest.raises(run.RunError):
        loader(root, made.id)


@pytest.mark.parametrize("loader", [run.load, run.load_for_undo])
@pytest.mark.parametrize(
    ("name", "patch"),
    [("run.json", p) for p in HEAD_PATCHES.values()]
    + [("private/target.json", p) for p in TARGET_PATCHES.values()],
    ids=[*HEAD_PATCHES, *TARGET_PATCHES],
)
def test_foreign_format(root, target, name, patch, loader):
    made = make(root, target)
    path = root / made.rel / name
    path.write_text(json.dumps({**json.loads(path.read_text()), **patch}))
    with pytest.raises(run.RunError):
        loader(root, made.id)


@pytest.mark.parametrize("kind", ["empty", "not-json", "not-an-object"])
def test_broken_overrides(root, target, kind):
    made = make(root, target)
    (private_dir(made) / "overrides.json").write_bytes(BROKEN[kind])
    with pytest.raises(run.RunError):
        run.load(root, made.id)


def test_state_file_that_is_a_link(root, target, tmp_path):
    made = make(root, target)
    path = root / made.rel / "run.json"
    moved = tmp_path / "moved.json"
    shutil.move(path, moved)
    os.symlink(moved, path)
    with pytest.raises(run.RunError):
        run.load(root, made.id)


def test_replaced_target_is_refused(root, target, tmp_path):
    made = make(root, target)
    target.rename(tmp_path / "kept")
    target.mkdir()
    with pytest.raises(run.RunError, match="replaced"):
        run.load(root, made.id)
    assert run.load_for_undo(root, made.id).key == made.key


def test_load_runs_root_ok(root, target):
    made = make(root, target)
    (target / ".git").mkdir()
    with pytest.raises(protect.RootRefused):
        run.load(root, made.id)
    assert run.load_for_undo(root, made.id).target == made.target


@pytest.mark.parametrize("broken", ["config", "categories", "overrides", "target-refused"])
def test_t18_undo_loads_whatever_the_settings_say(root, target, monkeypatch, broken):
    made = make(root, target)
    if broken == "config":
        (root / "data" / "config.json").write_text("{")
    elif broken == "categories":
        (root / "data" / "categories.json").write_text("{")
    elif broken == "overrides":
        (private_dir(made) / "overrides.json").write_text('{"gone_setting": 1}')
    else:
        (target / ".obsidian").mkdir()
    for module, name in (
        (config, "load"),
        (config, "effective"),
        (taxonomy, "load"),
        (protect, "root_ok"),
    ):
        monkeypatch.setattr(module, name, lambda *a, **k: pytest.fail("judged"))
    bare = run.load_for_undo(root, made.id)
    assert (bare.target, bare.key) == (made.target, made.key)
    bare.open_journal().append({"op": "move"})
    assert bare.read_journal() == [{"op": "move"}]


def test_t18_load_refuses_what_undo_accepts(root, target):
    made = make(root, target)
    (root / "data" / "config.json").write_text("{")
    with pytest.raises(config.ConfigError):
        run.load(root, made.id)


# ---------------------------------------------------------------- crash during create


class Crash(Exception):
    pass


def crash_at(monkeypatch, n):
    """Raise at the n-th write of `create`, before it happens; returns the call counter."""
    calls = []

    def counted(real):
        def call(*args, **kwargs):
            calls.append(real.__name__)
            if len(calls) == n:
                raise Crash
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(run.os, "mkdir", counted(os.mkdir))
    monkeypatch.setattr(datafs, "atomic_write", counted(datafs.atomic_write))
    return calls


def count_writes(root, target):
    with pytest.MonkeyPatch.context() as m:
        calls = crash_at(m, 0)
        made = make(root, target)
    shutil.rmtree(root / made.rel)
    return len(calls)


def test_crash_at_each_write_leaves_nothing_loadable(root, target):
    total = count_writes(root, target)
    assert total >= 6  # two folders, four files
    for n in range(1, total + 1):
        with pytest.MonkeyPatch.context() as m:
            crash_at(m, n)
            with pytest.raises(Crash):
                make(root, target)
        for folder in (root / "runs").iterdir():
            for loader in (run.load, run.load_for_undo):
                with pytest.raises(run.RunError):
                    loader(root, folder.name)
    assert make(root, target).id in os.listdir(root / "runs")


def test_full_disk_during_create_is_a_fixed_text(root, target, monkeypatch):
    def full(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(datafs, "atomic_write", full)
    with pytest.raises(run.RunError, match="cannot write"):
        make(root, target)


def test_bad_override_creates_nothing(root, target):
    with pytest.raises(config.ConfigError):
        make(root, target, nonsense=1)
    assert os.listdir(root / "runs") == []


def test_existing_id_is_not_reused(root, target, monkeypatch):
    made = make(root, target)
    stamp = made.id[:-5]
    monkeypatch.setattr(run.time, "strftime", lambda *a: stamp)
    tokens = iter([made.id[-4:], "ffff" if made.id[-4:] != "ffff" else "0000"])
    monkeypatch.setattr(run.secrets, "token_hex", lambda n: next(tokens))
    before = (root / made.rel / "run.json").read_bytes()
    real_write = datafs.atomic_write
    monkeypatch.setattr(run.view, "init_store", lambda *a: None)
    monkeypatch.setattr(datafs, "atomic_write", real_write)
    second = make(root, target)
    assert second.id != made.id
    assert (root / made.rel / "run.json").read_bytes() == before


# ---------------------------------------------------------------- ledgers


def test_bindings(root, target):
    made = make(root, target)
    assert made.open_answers().binding == f"answers:{made.id}"
    assert made.open_journal().binding == f"journal:{made.id}"
    assert made.open_rows().binding == ledger.binding(made.effective, f"rows:{made.id}")


@pytest.mark.parametrize("name", ["journal", "answers", "rows"])
def test_reading_writes_nothing(root, target, name):
    made = make(root, target)
    assert getattr(made, f"read_{name}")() == []
    assert not (private_dir(made) / f"{name}.jsonl").exists()


DAMAGE = {
    "other-binding": b'{"binding":"x","format":1}\n{"a":1}\n',
    "bad-header": b'{"format":1}\n',
    "no-header": b"",
    "damaged-line": None,
}


@pytest.mark.parametrize("name", ["journal", "answers"])
@pytest.mark.parametrize("kind", sorted(DAMAGE))
def test_journal_and_answers_are_never_set_aside(root, target, name, kind):
    made = make(root, target)
    path = private_dir(made) / f"{name}.jsonl"
    getattr(made, f"open_{name}")().append({"a": 1})
    data = DAMAGE[kind]
    if data is None:
        data = path.read_bytes() + b"{\n"
    path.write_bytes(data)
    for verb in ("open", "read"):
        with pytest.raises(run.RunError):
            getattr(made, f"{verb}_{name}")()
    assert path.read_bytes() == data
    assert sorted(p.name for p in private_dir(made).glob(f"{name}*")) == [f"{name}.jsonl"]


def test_torn_last_journal_line(root, target):
    made = make(root, target)
    made.open_journal().append({"a": 1})
    path = private_dir(made) / "journal.jsonl"
    with path.open("ab") as f:
        f.write(b'{"a":')
    assert made.read_journal() == [{"a": 1}]
    made.open_journal().append({"a": 2})
    assert made.read_journal() == [{"a": 1}, {"a": 2}]


def test_stale_rows(root, target, monkeypatch):
    made = make(root, target)
    made.open_rows().append({"n": 1})
    assert made.read_rows() == [{"n": 1}]
    monkeypatch.setattr(ledger, "code_hash", lambda pkg_dir=None: "other")
    with pytest.raises(run.RunError, match="run plan again"):
        made.read_rows()
    book = made.open_rows()
    assert book.entries == [] and book.quarantined is not None


def test_damaged_rows_line(root, target):
    made = make(root, target)
    made.open_rows().append({"n": 1})
    with (private_dir(made) / "rows.jsonl").open("ab") as f:
        f.write(b"{\n")
    with pytest.raises(run.RunError):
        made.open_rows()


# ---------------------------------------------------------------- answers


def test_t16_answers_follow_the_identity_across_a_new_plan(root, target, monkeypatch):
    made = make(root, target)
    made.open_rows().append({"n": 1, "src": "a"})
    run.record_entry(made, "a", 7, 8, "to", "Medien")
    monkeypatch.setattr(ledger, "code_hash", lambda pkg_dir=None: "other")
    assert made.open_rows().quarantined is not None
    answers = run.entry_answers(made)
    assert answers[("a", 7, 8)] == run.EntryAnswer("to", "Medien")
    assert ("a", 7, 9) not in answers  # another file under the same name
    assert ("b", 7, 8) not in answers


def test_last_answer_wins(root, target):
    made = make(root, target)
    run.record_entry(made, "a", 1, 2, "to", "Medien")
    run.record_entry(made, "b", 1, 3, "open")
    run.record_entry(made, "a", 1, 2, "skip")
    run.record_entry(made, "c", 1, 4, "whole", "Papiere")
    assert run.entry_answers(made) == {
        ("a", 1, 2): run.EntryAnswer("skip", None),
        ("b", 1, 3): run.EntryAnswer("open", None),
        ("c", 1, 4): run.EntryAnswer("whole", "Papiere"),
    }


def test_surrogate_name_round_trip(root, target):
    made = make(root, target)
    src = "a\udcff/b\n"
    run.record_entry(made, src, 1, 2, "skip")
    assert list(run.entry_answers(made)) == [(src, 1, 2)]


BAD_ENTRIES = {
    "empty-src": ("", 1, 2, "skip", None),
    "dot-dot": ("a/../b", 1, 2, "skip", None),
    "absolute": ("/a", 1, 2, "skip", None),
    "nul": ("a\0", 1, 2, "skip", None),
    "dev-bool": ("a", True, 2, "skip", None),
    "ino-text": ("a", 1, "2", "skip", None),
    "action": ("a", 1, 2, "move", None),
    "to-without-dst": ("a", 1, 2, "to", None),
    "whole-without-dst": ("a", 1, 2, "whole", None),
    "skip-with-dst": ("a", 1, 2, "skip", "Medien"),
    "dst-escapes": ("a", 1, 2, "to", "../x"),
}


@pytest.mark.parametrize("case", sorted(BAD_ENTRIES))
def test_bad_answer_is_not_written(root, target, case):
    made = make(root, target)
    with pytest.raises(run.RunError, match="not valid"):
        run.record_entry(made, *BAD_ENTRIES[case])
    assert made.read_answers() == []


@pytest.mark.parametrize("case", sorted(BAD_ENTRIES))
def test_bad_stored_answer_stops(root, target, case):
    made = make(root, target)
    fields = dict(zip(("src", "dev", "ino", "action", "dst"), BAD_ENTRIES[case], strict=True))
    made.open_answers().append({"type": "entry", **fields})
    with pytest.raises(run.RunError):
        run.entry_answers(made)


@pytest.mark.parametrize(
    "record",
    [
        {},
        {"type": "other"},
        {"type": "entry", "src": "a"},
        {"type": "subcategories", "folder": "", "categories": []},
    ],
)
def test_foreign_answer_record(root, target, record):
    made = make(root, target)
    made.open_answers().append(record)
    for reader in (run.entry_answers, run.subcategories):
        with pytest.raises(run.RunError):
            reader(made)


def test_subcategories_last_wins_by_name_key(root, target):
    made = make(root, target)
    run.record_subcategories(made, "Medien", CATS)
    run.record_subcategories(made, "medien", CATS[::-1])
    run.record_subcategories(made, "Papiere", CATS)
    assert run.subcategories(made) == {"medien": CATS[::-1], "Papiere": CATS}
    assert run.entry_answers(made) == {}


def test_bad_subcategories_are_not_written(root, target):
    made = make(root, target)
    with pytest.raises(taxonomy.TaxonomyError):
        run.record_subcategories(made, "Medien", CATS[:1])
    for folder in ("", "..", "a//b"):
        with pytest.raises(run.RunError):
            run.record_subcategories(made, folder, CATS)
    assert made.read_answers() == []


def test_subcategories_are_validated_again_when_read(root, target):
    made = make(root, target)
    made.open_answers().append(
        {
            "type": "subcategories",
            "folder": "Medien",
            "categories": [{"name": "..", "description": "x", "extensions": []}],
        }
    )
    with pytest.raises(run.RunError, match="do not fit"):
        run.subcategories(made)


# ---------------------------------------------------------------- view and start


@pytest.mark.parametrize(
    ("stored", "flag", "private"),
    [(False, False, False), (True, False, True), (False, True, True), (True, True, True)],
)
def test_use_view(root, target, stored, flag, private):
    made = make(root, target, private=stored)
    args = Namespace(private_names=flag)
    run.use_view(args, made)
    assert args.view.private is private
    args.view.for_claude("some name")
    args.view.save()
    assert (private_dir(made) / "names.json").exists() is private


def test_use_view_without_key(root, target):
    made = make(root, target)
    (private_dir(made) / "view-key").write_text("short")
    with pytest.raises(run.RunError):
        run.use_view(Namespace(private_names=False), made)


def start(capfd, *argv):
    code = cli.main(list(argv))
    out, err = capfd.readouterr()
    return code, (json.loads(out) if out else None), err


def data_root():
    return Path(os.environ["TIDYFOLD_DATA_DIR"])


@pytest.mark.parametrize("flags", [[], ["--private-names"]], ids=["plain", "private"])
def test_start(target, capfd, flags):
    code, out, _err = start(
        capfd,
        *flags,
        "start",
        str(target),
        "--set",
        "threshold_level1=60",
        "model=other:1b",
        "--set",
        'protect_extra=["a*"]',
    )
    assert code == 0
    made = run.load(data_root(), out["id"])
    assert out == {
        "id": made.id,
        "private_names": bool(flags),
        "overrides": {"threshold_level1": 60, "model": "other:1b", "protect_extra": ["a*"]},
        "settings_hash": made.effective.hash,
    }
    assert made.private is bool(flags)


def test_start_takes_dot_for_the_current_folder(target, monkeypatch, capfd):
    monkeypatch.chdir(target)
    capfd.readouterr()
    assert cli.main(["start", "."]) == 0
    made = run.load(data_root(), json.loads(capfd.readouterr().out)["id"])
    assert made.target == os.path.realpath(target)


@pytest.mark.parametrize(
    ("argv", "text"),
    [
        (["start", ""], "no target folder given"),
        (["start", "FOLDER", "--set", "model"], "KEY=VALUE"),
        (["start", "FOLDER", "--set", "=1"], "KEY=VALUE"),
        (["start", "FOLDER", "--set", "model=a\u202eb"], "invisible"),
        (["start", "FOLDER", "--set", 'protect_extra=["\\u202e"]'], "invisible"),
        (["start", "FOLDER", "--set", "threshold_level1=x"], "must be an integer"),
        (["start", "FOLDER/missing"], "does not exist"),
    ],
)
def test_start_refusals(target, capfd, monkeypatch, argv, text):
    monkeypatch.chdir(target)
    argv = [a.replace("FOLDER", str(target)) for a in argv]
    code, out, err = start(capfd, *argv)
    assert (code, out) == (2, None)
    assert text in err
    assert not (data_root() / "runs").exists() or os.listdir(data_root() / "runs") == []


def test_start_refuses_root(tmp_path, capfd):
    code, out, _err = start(capfd, "start", str(tmp_path / "home"))
    assert (code, out) == (2, None)
    assert os.listdir(data_root() / "runs") == []


def test_start_with_an_unusable_data_folder(target, capfd, monkeypatch):
    monkeypatch.setenv("TIDYFOLD_DATA_DIR", "relative")
    code, _out, err = start(capfd, "start", str(target))
    assert (code, err) == (2, "tidyfold: data directory unusable\n")


def test_start_is_not_mutating():
    command = next(c for c in cli.iter_commands() if c.name == "start")
    assert command.mutating is False


def test_protect_extra_refuses_start_and_load_of_that_folder_but_not_undo(target, capfd):
    code, out, _err = start(capfd, "start", str(target))
    assert code == 0
    code2, _out, err = start(
        capfd, "start", str(target), "--set", f'protect_extra=["{target.name}"]'
    )
    assert code2 == 2 and "protected by protect_extra" in err
    config_file = data_root() / "data" / "config.json"
    config_file.write_text(json.dumps({"protect_extra": [target.name]}))
    with pytest.raises(protect.RootRefused) as e:
        run.load(data_root(), out["id"])
    assert e.value.code == "protected_pattern"
    assert run.load_for_undo(data_root(), out["id"]).target == os.path.realpath(target)


# ---------------------------------------------------------------- another device number

VOLUME = "vol-a"


def inject(monkeypatch, identity):
    monkeypatch.setattr(run.volume, "identity", lambda fd: identity)


def target_json(made):
    return private_dir(made) / "target.json"


def stored(made):
    return json.loads(target_json(made).read_text())


def rewrite(made, **patch):
    target_json(made).write_text(json.dumps({**stored(made), **patch}))


def replugged(root, target, monkeypatch, *, then=VOLUME, now=VOLUME):
    """A run made while the volume had another number: (run, the old number, the number now)."""
    inject(monkeypatch, then)
    made = make(root, target)
    new = made.key[0]
    rewrite(made, dev=new + 1000)
    inject(monkeypatch, now)
    return made, new + 1000, new


def line(dev, ino=5):
    return {"op": "move", "src": "a", "dev": dev, "ino": ino}


def put_records(made, dev, ino=5):
    """One record of each kind with `dev`, written past the translation."""
    for name, binding, record in (
        ("journal", f"journal:{made.id}", line(dev, ino)),
        ("answers", f"answers:{made.id}", {"type": "entry", "src": "a", "dev": dev, "ino": ino,
                                           "action": "skip", "dst": None}),
        ("rows", made._rows_binding(), {"n": dev, "dev": dev, "ino": ino}),
    ):  # fmt: skip
        ledger.open(made.root, made.rel / "private" / f"{name}.jsonl", binding).append(record)


def devs_of(records):
    return [r["dev"] for r in records]


READERS = ("journal", "answers", "rows")


def test_create_stores_the_volume(root, target, monkeypatch):
    inject(monkeypatch, VOLUME)
    made = make(root, target)
    assert (stored(made)["volume"], stored(made)["devs"]) == (VOLUME, [])


def test_create_without_an_identity(root, target, monkeypatch):
    inject(monkeypatch, None)
    assert stored(make(root, target))["volume"] is None


def test_create_takes_no_identity_of_another_object(root, target, monkeypatch):
    inject(monkeypatch, VOLUME)
    real, key = lock.resolve(target)
    made = run.create(root, real, (key[0], key[1] + 1), overrides={}, private=False)
    assert stored(made)["volume"] is None


@pytest.mark.parametrize("loader", [run.load, run.load_for_undo])
def test_same_volume_under_another_number(root, target, monkeypatch, loader):
    made, old, new = replugged(root, target, monkeypatch)
    put_records(made, old)
    files = {n: (private_dir(made) / f"{n}.jsonl").read_bytes() for n in READERS}
    got = loader(root, made.id)
    assert got.key == (new, made.key[1])
    assert (stored(made)["dev"], stored(made)["devs"]) == (old, [new])
    full = run.load(root, made.id)
    for name in READERS:
        assert devs_of(getattr(full, f"read_{name}")()) == [new]
        assert devs_of(getattr(full, f"open_{name}")().entries) == [new]
        assert (private_dir(made) / f"{name}.jsonl").read_bytes() == files[name]
    assert devs_of(got.read_journal()) == [new]
    assert ("a", new, 5) in run.entry_answers(full)


def test_two_replugs(root, target, monkeypatch):
    made, first, now = replugged(root, target, monkeypatch)
    second = first + 1
    rewrite(made, devs=[second])
    put_records(made, first, 5)
    put_records(made, second, 6)
    put_records(made, now, 7)
    got = run.load(root, made.id)
    assert stored(made)["devs"] == [second, now]
    for name in READERS:
        assert devs_of(getattr(got, f"read_{name}")()) == [now, now, now]


def test_back_to_the_first_number(root, target, monkeypatch):
    inject(monkeypatch, VOLUME)
    made = make(root, target)
    other = made.key[0] + 1000
    rewrite(made, devs=[other])
    put_records(made, other)
    before = target_json(made).read_bytes()
    got = run.load(root, made.id)
    assert got.key == made.key
    assert devs_of(got.read_journal()) == [made.key[0]]
    assert target_json(made).read_bytes() == before


def test_a_foreign_number_is_never_translated(root, target, monkeypatch):
    made, old, new = replugged(root, target, monkeypatch)
    foreign = old + 7
    for dev in (old, foreign, None):
        put_records(made, dev)
    got = run.load(root, made.id)
    for name in READERS:
        assert devs_of(getattr(got, f"read_{name}")() if name != "answers" else got.read_answers()) \
            == [new, foreign, None]  # fmt: skip


def test_the_new_number_is_stored_before_it_is_used(root, target, monkeypatch):
    made, _old, _new = replugged(root, target, monkeypatch)

    def full(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(datafs, "atomic_write", full)
    for loader in (run.load, run.load_for_undo):
        with pytest.raises(run.RunError, match="cannot write"):
            loader(root, made.id)


NOT_RECOGNISED = {
    "other-volume": (VOLUME, "vol-b"),
    "unknown-now": (VOLUME, None),
    "unknown-at-start": (None, VOLUME),
    "never-known": (None, None),
}


@pytest.mark.parametrize("case", sorted(NOT_RECOGNISED))
def test_another_number_without_a_recognised_volume(root, target, monkeypatch, case):
    then, now = NOT_RECOGNISED[case]
    made, old, _new = replugged(root, target, monkeypatch, then=then, now=now)
    put_records(made, old)
    before = target_json(made).read_bytes()
    with pytest.raises(run.RunError, match="could not be recognised"):
        run.load(root, made.id)
    with pytest.raises(run.RunError, match="could not be recognised"):
        run.load_for_undo(root, made.id, made.target)
    bare = run.load_for_undo(root, made.id)
    assert bare.key == (old, made.key[1])
    assert devs_of(bare.read_journal()) == [old]
    assert target_json(made).read_bytes() == before


@pytest.mark.parametrize("old_file", [True, False], ids=["without-fields", "with-fields"])
def test_a_run_of_before_loads_as_before(root, target, monkeypatch, old_file):
    inject(monkeypatch, VOLUME)
    made = make(root, target)
    if old_file:
        data = {k: v for k, v in stored(made).items() if k in ("path", "dev", "ino")}
        target_json(made).write_text(json.dumps(data))
    for loader in (run.load, run.load_for_undo):
        assert loader(root, made.id).key == made.key
    if old_file:
        rewrite(made, dev=made.key[0] + 1000)
        with pytest.raises(run.RunError, match="could not be recognised"):
            run.load(root, made.id)


@pytest.mark.parametrize("loader", [run.load, run.load_for_undo])
def test_same_number_on_another_volume(root, target, monkeypatch, loader):
    """Device numbers are reused: another disk can get the old one."""
    inject(monkeypatch, VOLUME)
    made = make(root, target)
    inject(monkeypatch, "vol-b")
    with pytest.raises(run.RunError, match="could not be recognised"):
        loader(root, made.id)
    inject(monkeypatch, None)  # the run knows its volume: no identity is not that volume
    with pytest.raises(run.RunError, match="could not be recognised"):
        loader(root, made.id)
    inject(monkeypatch, VOLUME)
    assert loader(root, made.id).key == made.key


@pytest.mark.parametrize("renumbered", [True, False], ids=["new-number", "same-number"])
def test_undo_finds_the_folder_the_command_names(root, target, tmp_path, monkeypatch, renumbered):
    made, old, new = replugged(root, target, monkeypatch)
    if not renumbered:
        rewrite(made, dev=new)
    target.rename(tmp_path / "renamed")
    (tmp_path / "link").symlink_to("renamed")
    found = run.load_for_undo(root, made.id, tmp_path / "link")
    assert found.key == made.key
    assert found.target == os.path.realpath(tmp_path / "renamed")
    if renumbered:
        rewrite(made, devs=[])
        assert run.load_for_undo(root, made.id).key == (old, made.key[1])


def test_the_named_folder_must_have_the_inode(root, target, tmp_path, monkeypatch):
    made, old, _new = replugged(root, target, monkeypatch)
    target.rename(tmp_path / "renamed")
    other = tmp_path / "other"
    other.mkdir()
    bare = run.load_for_undo(root, made.id, other)
    assert (bare.target, bare.key) == (made.target, (old, made.key[1]))


@pytest.mark.parametrize("loader", [run.load, run.load_for_undo])
def test_a_volume_of_the_wrong_type_is_damage(root, target, loader):
    made = make(root, target)
    rewrite(made, volume=1)
    with pytest.raises(run.RunError, match="damaged"):
        loader(root, made.id)
