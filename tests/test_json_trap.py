"""Proof cells for the runtime JSON trap (run the trap function directly, no second pytest)."""

import importlib
import json
import json.decoder
import os
import sys

import pytest
from jsontrap import make_trap

PLANTED = {
    "json.loads": "import json\nresult = json.loads('[1]')",
    "strictjson._json.loads": (
        "from tidyfold import strictjson\nresult = strictjson._json.loads('[1]')"
    ),
    "dumps.__globals__": "import json\nresult = json.dumps.__globals__['loads']('[1]')",
    "sys.modules": "import sys\nresult = sys.modules['json'].loads('[1]')",
    "import_module": "import importlib\nresult = importlib.import_module('json').loads('[1]')",
}


@pytest.fixture
def pkg(tmp_path):
    d = tmp_path / "src" / "tidyfold"
    d.mkdir(parents=True)
    return d


def run_planted(pkg, monkeypatch, source, filename="bad.py"):
    monkeypatch.setattr(
        json.decoder.JSONDecoder, "raw_decode", make_trap(json.decoder.JSONDecoder.raw_decode, pkg)
    )
    ns: dict = {}
    exec(compile(source, str(pkg / filename), "exec"), ns)  # noqa: S102
    return ns["result"]


@pytest.mark.parametrize("name", PLANTED)
def test_trap_fires_for_each_planted_form(pkg, monkeypatch, name):
    with pytest.raises(pytest.fail.Exception, match="JSON parsed outside strictjson"):
        run_planted(pkg, monkeypatch, PLANTED[name])


def test_trap_forms_are_the_five_planned_ones():
    assert len(PLANTED) == 5


def test_trap_lets_strictjson_itself_through(pkg, monkeypatch):
    src = "import json\nresult = json.loads('[1]')"
    assert run_planted(pkg, monkeypatch, src, "strictjson.py") == [1]


def test_trap_lets_a_strictjson_named_file_in_a_subpackage_not_through(pkg, monkeypatch):
    (pkg / "sub").mkdir()
    with pytest.raises(pytest.fail.Exception):
        run_planted(pkg, monkeypatch, PLANTED["json.loads"], os.path.join("sub", "strictjson.py"))


def test_trap_ignores_test_code(pkg, monkeypatch):
    monkeypatch.setattr(
        json.decoder.JSONDecoder, "raw_decode", make_trap(json.decoder.JSONDecoder.raw_decode, pkg)
    )
    assert json.loads("[1]") == [1]
    assert importlib.import_module("json").loads("[2]") == [2]
    assert sys.modules["json"].loads("[3]") == [3]


def test_session_trap_is_installed_on_the_real_src():
    from tidyfold import strictjson

    assert json.decoder.JSONDecoder.raw_decode.__name__ == "raw_decode"
    assert json.decoder.JSONDecoder.raw_decode.__module__ == "jsontrap"
    assert strictjson.loads(b"[1]") == [1]
