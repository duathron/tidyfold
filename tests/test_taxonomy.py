"""Category lists (A4a) and the shipped example lists (A4b)."""

import dataclasses
import json
import os
from pathlib import Path

import pytest

from tidyfold import cli, config, names, taxonomy
from tidyfold.taxonomy import Category

PACKAGE = Path(taxonomy.__file__).resolve().parent
DESC = "one two three four five"


def eff(**overrides):
    return config.effective(None, overrides)


def item(name="Alpha", description=DESC, **extra):
    return {"name": name, "description": description, **extra}


def cats(*names_):
    return tuple(Category(n, DESC, ()) for n in names_)


def refused(obj, *, effective=None):
    with pytest.raises(taxonomy.TaxonomyError) as info:
        taxonomy.parse(obj, effective or eff())
    return str(info.value)


def test_category_is_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        Category("a", DESC, ()).name = "b"


def test_one_category_alone_is_refused():
    assert refused([item()]) == "a category list needs at least 2 categories"


def test_parse_keeps_order_and_values():
    got = taxonomy.parse([item("Zeta", extensions=[".b", ".a"]), item("Alpha")], eff())
    assert got == (Category("Zeta", DESC, (".b", ".a")), Category("Alpha", DESC, ()))


@pytest.mark.parametrize(
    ("obj", "text"),
    [
        ({"name": "A"}, "the category list must be a non-empty JSON list"),
        ("Alpha", "the category list must be a non-empty JSON list"),
        ([], "the category list must be a non-empty JSON list"),
        ([item(), "x"], "category 2: must be an object"),
        ([item(colour="red")], "category 1: unknown key"),
        ([{"description": DESC}], "category 1: name must be a string"),
        ([item(name=5)], "category 1: name must be a string"),
        ([{"name": "A"}], "category 1: description must be a string"),
        ([item(description=["a"] * 9)], "category 1: description must be a string"),
        ([item(name="a/b")], "category 1: name is not a safe folder name"),
        ([item(name="..")], "category 1: name is not a safe folder name"),
        ([item(name="")], "category 1: name is not a safe folder name"),
        ([item(name="_Unklar")], "category 1: name is reserved for a catch-all folder"),
        ([item(name="_UNKLAR")], "category 1: name is reserved for a catch-all folder"),
        ([item(), item(name="sonstiges")], "category 2: name is reserved for a catch-all folder"),
        ([item("Alpha"), item("ALPHA")], "category 2: name is used twice"),
        (
            [item(description="one two three four")],
            "category 1: description needs at least 5 words",
        ),
        (
            [item(description=DESC + "\n")],
            "category 1: description has characters that are not allowed",
        ),
        (
            [item(description=DESC + " \u202e")],
            "category 1: description has characters that are not allowed",
        ),
        ([item(extensions=".a")], "category 1: extensions must be a list of strings"),
        ([item(extensions=None)], "category 1: extensions must be a list of strings"),
        ([item(extensions=[1])], "category 1: extensions must be a list of strings"),
        ([item(extensions=["a"])], "category 1: bad extension"),
        ([item(extensions=["."])], "category 1: bad extension"),
        ([item(extensions=["ab"])], "category 1: bad extension"),
        (
            [item("A", extensions=[".ß"]), item("B", extensions=[".ss"])],
            "category 2: extension is used twice",
        ),
        ([item(extensions=[".A"])], "category 1: bad extension"),
        ([item(extensions=[".tar.gz"])], "category 1: bad extension"),
        ([item(extensions=[".a b"])], "category 1: bad extension"),
        ([item(extensions=[".a/b"])], "category 1: bad extension"),
        ([item(extensions=[".a\x1b"])], "category 1: bad extension"),
        ([item(extensions=[".a", ".a"])], "category 1: extension is used twice"),
        (
            [item("A", extensions=[".a"]), item("B", extensions=[".a"])],
            "category 2: extension is used twice",
        ),
        (
            [item("A", extensions=[".ss"]), item("B", extensions=[".ß"])],
            "category 2: extension is used twice",
        ),
    ],
)
def test_parse_refuses(obj, text):
    assert refused(obj) == text


def test_min_words_comes_from_the_settings():
    short = [item("A", "one two"), item("B", "one two")]
    assert taxonomy.parse(short, eff(min_description_words=2))
    assert "at least 6" in refused([item()], effective=eff(min_description_words=6))


@pytest.mark.parametrize("limit", [4, 26])
def test_list_size_is_2_to_max_options_minus_1(limit):
    """max_options counts the model's options; one stays free of the list."""
    many = [item(f"N{'x' * i}") for i in range(limit)]
    setting = eff(max_options=limit)
    assert "at least 2" in refused(many[:1], effective=setting)
    assert len(taxonomy.parse(many[:2], setting)) == 2
    assert len(taxonomy.parse(many[: limit - 1], setting)) == limit - 1
    assert refused(many, effective=setting) == (
        f"{limit} categories, but max_options {limit} allows at most {limit - 1}"
    )


def test_error_is_a_user_error_with_fixed_private_text():
    assert taxonomy.TaxonomyError.private_text == "the category list is not valid"
    assert issubclass(taxonomy.TaxonomyError, taxonomy.view.UserError)


def test_catch_all_names_are_safe_folders_so_the_list_rule_is_needed():
    assert names.safe_dir("_Unklar")
    assert names.safe_dir("Sonstiges")


# ---- load


def write_list(root: Path, data: bytes) -> None:
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "categories.json").write_bytes(data)


def test_load_reads_the_list(tmp_path):
    write_list(tmp_path, json.dumps([item("Über uns"), item("B")]).encode())
    assert taxonomy.load(tmp_path, eff()) == cats("Über uns", "B")


@pytest.mark.parametrize("prepare", [False, True], ids=["no-data-dir", "empty-data-dir"])
def test_load_missing_names_the_init_command(tmp_path, prepare):
    root = tmp_path / "root"
    if prepare:
        (root / "data").mkdir(parents=True)
    with pytest.raises(taxonomy.TaxonomyError) as info:
        taxonomy.load(root, eff())
    assert "tidyfold categories --init de" in str(info.value)
    assert "tidyfold categories --init de" in type(info.value).private_text


@pytest.mark.parametrize(
    ("data", "text"),
    [
        (b"[", "categories.json is not valid JSON"),
        (b'[{"name": NaN}]', "categories.json is not valid JSON"),
        (b"\xff", "categories.json is not valid JSON"),
        (b"{}", "the category list must be a non-empty JSON list"),
    ],
)
def test_load_refuses_bad_content(tmp_path, data, text):
    write_list(tmp_path, data)
    with pytest.raises(taxonomy.TaxonomyError) as info:
        taxonomy.load(tmp_path, eff())
    assert str(info.value) == text


def test_load_refuses_a_link(tmp_path):
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "real.json").write_text(json.dumps([item()]))
    os.symlink(tmp_path / "real.json", tmp_path / "data" / "categories.json")
    with pytest.raises(taxonomy.TaxonomyError) as info:
        taxonomy.load(tmp_path, eff())
    assert str(info.value) == "cannot read categories.json"


# ---- base_hash, options, catch_all


def test_base_hash_follows_every_field_and_the_order():
    a, b = Category("A", DESC, (".a",)), Category("B", DESC, ())
    base = taxonomy.base_hash((a, b))
    assert len(base) == 64
    assert base == taxonomy.base_hash((Category("A", DESC, (".a",)), b))
    others = [
        (b, a),
        (dataclasses.replace(a, name="C"), b),
        (dataclasses.replace(a, description=DESC + " six"), b),
        (dataclasses.replace(a, extensions=()), b),
    ]
    assert len({base, *map(taxonomy.base_hash, others)}) == 5


def test_options_maps_labels_in_list_order():
    given = cats("Zeta", "Über uns", "Alpha")
    got = taxonomy.options(given)
    assert list(got) == ["zeta", "uber_uns", "alpha"]
    assert tuple(got.values()) == given


def test_options_keeps_labels_unique():
    assert len(taxonomy.options(cats("A B", "A-B"))) == 2


def test_catch_all():
    assert taxonomy.catch_all("") == "_Unklar"
    assert taxonomy.catch_all("Medien") == "Medien/Sonstiges"
    assert taxonomy.catch_all("Medien/Musik") == "Medien/Musik/Sonstiges"


# ---- valid_target

BASE = cats("Medien", "Bücher")
SUBS = {"Medien": cats("Musik", "Filme"), "Medien/Musik": cats("Live")}


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("Medien", "Medien"),
        ("medien", "Medien"),
        ("Bücher", "Bücher"),
        ("BÜCHER", "Bücher"),
        ("_Unklar", "_Unklar"),
        ("_unklar", "_Unklar"),
        ("Medien/musik", "Medien/Musik"),
        ("medien/MUSIK/live", "Medien/Musik/Live"),
        ("medien/sonstiges", "Medien/Sonstiges"),
        ("Medien/Musik/Sonstiges", "Medien/Musik/Sonstiges"),
        ("Medien/Musik/Live/Sonstiges", "Medien/Musik/Live/Sonstiges"),
        ("Bücher/Sonstiges", "Bücher/Sonstiges"),
        ("", None),
        (".", None),
        ("..", None),
        ("Other", None),
        ("Sonstiges", None),
        ("Musik", None),
        ("Medien/_Unklar", None),
        ("Bücher/Musik", None),
        ("Bücher/Medien", None),
        ("Medien/Live", None),
        ("_Unklar/Sonstiges", None),
        ("Medien/Sonstiges/Sonstiges", None),
        ("Medien/Sonstiges/Musik", None),
        ("Other/Sonstiges", None),
        ("Medien/", None),
        ("/Medien", None),
        ("Medien//Musik", None),
        ("Medien/../Medien", None),
        ("Medien/Musik/..", None),
    ],
)
def test_valid_target(rel, expected):
    assert taxonomy.valid_target(rel, BASE, SUBS) == expected


def test_valid_target_matches_the_parent_key_by_name_key():
    subs = {"medien": cats("Musik")}
    assert taxonomy.valid_target("Medien/Musik", BASE, subs) == "Medien/Musik"


def test_valid_target_ignores_subs_of_an_unknown_parent():
    assert taxonomy.valid_target("Other/Musik", BASE, {"Other": cats("Musik")}) is None


# ---- example lists


@pytest.mark.parametrize("lang", ["de", "en"])
def test_example_list_is_valid_and_distinct(lang):
    got = taxonomy.parse(json.loads((PACKAGE / f"categories_{lang}.json").read_bytes()), eff())
    assert 8 <= len(got) <= 10
    assert all(len(c.description.split()) >= 12 for c in got)
    owned = {e for c in got for e in c.extensions}
    assert {".jpg", ".mp3", ".mp4", ".dmg", ".exe"} <= owned
    assert not owned & {".pdf", ".docx", ".txt", ".zip", ".xlsx"}
    assert sum(bool(c.extensions) for c in got) == 2


def test_example_lists_have_the_same_shape():
    de, en = (json.loads((PACKAGE / f"categories_{x}.json").read_bytes()) for x in ("de", "en"))
    assert [c.get("extensions") for c in de] == [c.get("extensions") for c in en]


# ---- command


def run(capfd, *argv):
    rc = cli.main(list(argv))
    out, err = capfd.readouterr()
    return rc, out, err


def data_file() -> Path:
    return Path(os.environ["TIDYFOLD_DATA_DIR"]) / "data" / "categories.json"


@pytest.mark.parametrize("lang", ["de", "en"])
def test_init_writes_the_example_and_prints_it(capfd, lang):
    rc, out, _err = run(capfd, "categories", "--init", lang)
    assert rc == 0
    assert data_file().read_bytes() == (PACKAGE / f"categories_{lang}.json").read_bytes()
    loaded = taxonomy.load(data_file().parents[1], eff())
    assert json.loads(out) == {
        "base_hash": taxonomy.base_hash(loaded),
        "categories": [
            {"name": c.name, "description": c.description, "extensions": list(c.extensions)}
            for c in loaded
        ],
        "count": len(loaded),
        "file": str(data_file()),
    }
    assert data_file().is_absolute()
    assert run(capfd, "categories")[:2] == (0, out)
    assert json.loads(run(capfd, "--private-names", "categories")[1]) == json.loads(out)


def test_init_never_overwrites(capfd):
    data_file().parent.mkdir(exist_ok=True)
    data_file().write_bytes(b"mine")
    rc, out, err = run(capfd, "categories", "--init", "de")
    assert (rc, out) == (2, "")
    assert err == "tidyfold: categories.json already exists; it is not overwritten\n"
    assert data_file().read_bytes() == b"mine"


def test_init_never_replaces_a_dangling_link(capfd, tmp_path):
    data_file().parent.mkdir(exist_ok=True)
    os.symlink(tmp_path / "nowhere", data_file())
    rc, _out, err = run(capfd, "categories", "--init", "de")
    assert rc == 2
    assert "already exists" in err
    assert data_file().is_symlink()


def test_init_never_replaces_a_file_that_appears_late(capfd, monkeypatch):
    real = os.link

    def appear(src, dst):
        Path(dst).write_bytes(b"mine")
        real(src, dst)

    monkeypatch.setattr(taxonomy.datafs.os, "link", appear)
    rc, out, err = run(capfd, "categories", "--init", "de")
    assert (rc, out) == (2, "")
    assert "already exists" in err
    assert data_file().read_bytes() == b"mine"
    assert os.listdir(data_file().parent) == ["categories.json"]


def test_command_uses_the_settings_file(capfd):
    data_file().parent.mkdir(exist_ok=True)
    (data_file().parent / "config.json").write_text('{"max_options": 5}')
    rc, out, err = run(capfd, "categories", "--init", "de")
    assert (rc, out) == (2, "")
    assert "max_options 5 allows at most 4" in err


def test_command_with_bad_settings_writes_nothing(capfd):
    data_file().parent.mkdir(exist_ok=True)
    (data_file().parent / "config.json").write_text("[")
    rc, _out, err = run(capfd, "categories", "--init", "de")
    assert rc == 2
    assert "data/config.json" in err
    assert not data_file().exists()


def test_command_without_a_list_names_init(capfd):
    for argv in (["categories"], ["--private-names", "categories"]):
        rc, out, err = run(capfd, *argv)
        assert (rc, out) == (2, "")
        assert "tidyfold categories --init de" in err


def test_command_unsafe_data_dir(capfd, monkeypatch):
    monkeypatch.setenv("TIDYFOLD_DATA_DIR", "relative")
    rc, out, err = run(capfd, "categories")
    assert (rc, out, err) == (2, "", "tidyfold: data directory unusable\n")


def test_command_is_registered_as_not_mutating():
    command = next(c for c in cli.iter_commands() if c.name == "categories")
    assert (command.mutating, command.shows_names) == (False, False)


def test_an_invalid_list_is_named_with_its_path(capfd):
    assert run(capfd, "categories", "--init", "de")[0] == 0
    data_file().write_text("[]", encoding="utf-8")
    rc, out, err = run(capfd, "categories")
    assert (rc, out) == (2, "") and str(data_file()) in err
    rc, out, err = run(capfd, "--private-names", "categories")
    assert rc == 2 and str(data_file()) not in err
