import ast
import hashlib
import json
import os
from pathlib import Path

import pytest

from tidyfold import config, view
from tidyfold.config import ConfigError, effective, load

LITERAL = {
    "model": "pplx-decider",
    "keepalive": "30m",
    "min_ollama": "0.40.15",
    "threshold_level1": 70,
    "threshold_sublevel": 75,
    "threshold_clarity": 70,
    "max_depth": 4,
    "fill_threshold": 50,
    "max_options": 26,
    "min_description_words": 5,
    "excerpt_chars": 300,
    "young_seconds": 120,
    "calibration_mode": "advisory",
    "calibration_set_size": 20,
    "calibration_max_wrong": 1,
    "protect_extra": [],
    "ollama_port": 11434,
}

INT_BOUNDS = {
    "threshold_level1": (0, 100),
    "threshold_sublevel": (0, 100),
    "threshold_clarity": (0, 100),
    "max_depth": (1, 4),
    "fill_threshold": (1, 100000),
    "max_options": (2, 26),
    "min_description_words": (1, 100),
    "excerpt_chars": (0, 4000),
    "young_seconds": (0, 86400),
    "calibration_set_size": (5, 1000),
    "calibration_max_wrong": (0, 1000),
    "ollama_port": (1, 65535),
}


def write(tmp_path, obj, name="cfg.json"):
    p = tmp_path / name
    p.write_text(obj if isinstance(obj, str) else json.dumps(obj))
    return p


def err(f, o):
    with pytest.raises(ConfigError) as e:
        f(o)
    return str(e.value)


def test_defaults_literal():
    v = effective(None, {}).values
    assert {k: (list(x) if isinstance(x, tuple) else x) for k, x in v.items()} == LITERAL
    assert isinstance(v["protect_extra"], tuple)


def test_values_read_only():
    with pytest.raises(TypeError):
        effective(None, {}).values["model"] = "x"  # type: ignore[index]


@pytest.mark.parametrize("key,bounds", INT_BOUNDS.items())
def test_int_bounds(key, bounds):
    lo, hi = bounds
    assert effective(None, {key: lo}).values[key] == lo
    assert effective(None, {key: hi}).values[key] == hi
    for bad in (lo - 1, hi + 1):
        assert key in err(lambda o: effective(None, o), {key: bad})


@pytest.mark.parametrize("key", list(INT_BOUNDS))
@pytest.mark.parametrize("bad", [True, 70.0, "70", "11434"])
def test_int_wrong_type(key, bad):
    assert key in err(lambda o: effective(None, o), {key: bad})


def test_unknown_key_override():
    assert "bogus" in err(lambda o: effective(None, o), {"bogus": 1})


def test_unknown_key_file(tmp_path):
    p = write(tmp_path, {"bogus": 1})
    m = err(lambda o: effective(p, o), {})
    assert "bogus" in m


@pytest.mark.parametrize("bad", [[1], "abc", [""], None, ["a", 2]])
def test_protect_extra_bad(bad):
    assert "protect_extra" in err(lambda o: effective(None, o), {"protect_extra": bad})


def test_protect_extra_ok():
    assert effective(None, {"protect_extra": ["x"]}).values["protect_extra"] == ("x",)


@pytest.mark.parametrize(
    "key,good,bads",
    [
        ("model", "m", ["", 5]),
        ("keepalive", "5h", ["30", "30m\n", "٣0m", "0m", "1000000m", "30d"]),
        ("min_ollama", "1.2.3", ["0.40", "0.40.15\n", "v0.40.15", "0.40.15.1"]),
    ],
)
def test_str_keys(key, good, bads):
    assert effective(None, {key: good}).values[key] == good
    for b in bads:
        assert key in err(lambda o: effective(None, o), {key: b})


def test_calibration_mode():
    assert "Release 2" in err(lambda o: effective(None, o), {"calibration_mode": "required"})
    assert "calibration_mode" in err(lambda o: effective(None, o), {"calibration_mode": 1})


def test_file_cases(tmp_path):
    cases = {
        "badjson.json": "{nope",
        "list.json": "[1]",
        "nonutf8.json": b"\xff\xfe{",
        "deep.json": "[" * 100000,
        "bigint.json": '{"a":' + "9" * 5000 + "}",
    }
    for name, content in cases.items():
        p = tmp_path / name
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content)
        assert name in err(lambda o, p=p: effective(p, o), {})
    d = tmp_path / "adir"
    d.mkdir()
    assert "adir" in err(lambda o: effective(d, o), {})


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads anything")
def test_unreadable_file(tmp_path):
    p = write(tmp_path, {})
    os.chmod(p, 0o000)
    try:
        assert "cfg.json" in err(lambda o: effective(p, o), {})
    finally:
        os.chmod(p, 0o600)


def test_missing_file_ok(tmp_path):
    assert effective(tmp_path / "nope.json", {}).values["model"] == "pplx-decider"


def test_precedence(tmp_path):
    p = write(tmp_path, {"max_depth": 3, "model": "f"})
    e = effective(p, {"max_depth": 2})
    assert e.values["max_depth"] == 2
    assert e.values["model"] == "f"
    assert e.values["fill_threshold"] == 50
    assert dict(e.overrides) == {"max_depth": 2}


def test_hash(tmp_path):
    a = write(tmp_path, '{"max_depth": 3, "model": "f"}', "a.json")
    b = write(tmp_path, '{\n "model": "f",\n\n "max_depth": 3 }', "b.json")
    c = write(tmp_path, {"max_depth": 2, "model": "f"}, "c.json")
    assert effective(a, {}).hash == effective(b, {}).hash
    assert effective(a, {}).hash != effective(c, {}).hash
    assert len(effective(None, {}).hash) == 64


def test_hash_formula():
    e = effective(None, {})
    want = hashlib.sha256(
        json.dumps(dict(e.values), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert e.hash == want


def test_config_error_is_user_error():
    assert issubclass(ConfigError, view.UserError)


def test_config_error_private_text():
    assert ConfigError.private_text == "settings are not valid"


# ---- load: the data directory's settings


def settings(root: Path) -> Path:
    (root / "data").mkdir(exist_ok=True)
    return root / "data" / "config.json"


def refused(root: Path, overrides=None) -> str:
    with pytest.raises(ConfigError) as info:
        load(root, overrides or {})
    assert str(root) not in str(info.value)
    return str(info.value)


def test_load_missing_file_means_defaults(tmp_path):
    assert load(tmp_path / "root", {}) == effective(None, {})


def test_load_reads_the_file_and_applies_overrides(tmp_path):
    settings(tmp_path).write_text('{"max_depth": 2, "fill_threshold": 7}')
    got = load(tmp_path, {"fill_threshold": 9})
    assert (got.values["max_depth"], got.values["fill_threshold"]) == (2, 9)


@pytest.mark.parametrize("kind", ["link", "dangling", "dir", "fifo"])
def test_load_refuses_what_is_not_a_regular_file(tmp_path, kind):
    path = settings(tmp_path)
    (tmp_path / "real.json").write_text("{}")
    if kind == "link":
        os.symlink(tmp_path / "real.json", path)
    elif kind == "dangling":
        os.symlink(tmp_path / "nowhere", path)
    elif kind == "dir":
        path.mkdir()
    else:
        os.mkfifo(path)
    assert refused(tmp_path) == "data/config.json: cannot read settings: OSError"


@pytest.mark.parametrize(
    "content", ["[", "[]", '{"nope": 1}', '{"max_depth": 9}'], ids=["json", "root", "key", "value"]
)
def test_load_errors_name_the_relative_file(tmp_path, content):
    settings(tmp_path).write_text(content)
    assert "data/config.json" in refused(tmp_path)


def test_load_override_errors_name_overrides(tmp_path):
    assert refused(tmp_path, {"max_depth": 9}).endswith("(in overrides)")


def effective_users(source: str) -> list[int]:
    """Lines that reach `config.effective`: as an attribute of `config` or by import."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr == "effective":
            base = node.value
            name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", None)
            if name == "config":
                lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").endswith("config"):
            lines += [node.lineno for a in node.names if a.name in ("effective", "*")]
    return lines


@pytest.mark.parametrize(
    "source",
    [
        "config.effective(None, {})",
        "tidyfold.config.effective(None, {})",
        "f = config.effective",
        "from tidyfold.config import effective as e",
        "from .config import *",
    ],
)
def test_effective_scan_finds(source):
    assert effective_users(source) == [1]


def test_only_load_calls_effective():
    package = Path(config.__file__).parent
    modules = [p for p in package.rglob("*.py") if p.name != "config.py"]
    assert modules
    assert {
        p.name: effective_users(p.read_text()) for p in modules if effective_users(p.read_text())
    } == {}
