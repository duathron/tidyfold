"""Proof cells for the runtime JSON trap (run the trap function directly, no second pytest)."""

import importlib
import json
import json.decoder
import os
import re
import sys
import threading
from pathlib import Path

import jsontrap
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


def run_planted(pkg, monkeypatch, source, filename="bad.py", extra=None, file_dir=None):
    monkeypatch.setattr(
        json.decoder.JSONDecoder, "raw_decode", make_trap(json.decoder.JSONDecoder.raw_decode, pkg)
    )
    ns: dict = dict(extra or {})
    exec(compile(source, str((file_dir or pkg) / filename), "exec"), ns)  # noqa: S102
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


def test_session_trap_watches_the_checkout_src_the_guard_scans():
    """(a) the imported package IS the checkout's src/tidyfold, and the trap watches it.

    Red under a non-editable install (the imported code is then a copy in site-packages that
    the static guard never scans).
    """
    import tidyfold

    checkout_src = Path(__file__).resolve().parents[1] / "src" / "tidyfold"
    assert Path(tidyfold.__file__).resolve().parent == checkout_src
    assert jsontrap.SESSION_SRC_DIR == checkout_src


@pytest.mark.parametrize("trap_dir_via_link", [True, False])
def test_trap_normalises_symlinked_paths(tmp_path, monkeypatch, trap_dir_via_link):
    """Trap dir and module file may name the same folder through different symlinked paths."""
    real = tmp_path / "real"
    (real / "tidyfold").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    trap_dir = (link if trap_dir_via_link else real) / "tidyfold"
    file_dir = (real if trap_dir_via_link else link) / "tidyfold"
    assert trap_dir != file_dir
    with pytest.raises(pytest.fail.Exception, match="JSON parsed outside strictjson"):
        run_planted(trap_dir, monkeypatch, PLANTED["json.loads"], extra=None, file_dir=file_dir)


def _route_config_past_strictjson(monkeypatch, tmp_path):
    from tidyfold import config

    class Bypass:
        @staticmethod
        def loads(raw):
            return json.loads(raw.decode("utf-8"))

    monkeypatch.setattr(config, "strictjson", Bypass)
    f = tmp_path / "settings.json"
    f.write_text('{"model": "f"}')
    return config, f


def test_real_src_module_past_strictjson_fails_under_the_session_trap(monkeypatch, tmp_path):
    """(b) config.py parses JSON itself (via a bypass object): the SESSION trap fails it."""
    config, f = _route_config_past_strictjson(monkeypatch, tmp_path)
    with pytest.raises(pytest.fail.Exception, match=r"config\.py"):
        config.effective(f, {})


def test_null_control_wrong_dir_trap_does_not_fire(monkeypatch, tmp_path):
    config, f = _route_config_past_strictjson(monkeypatch, tmp_path)
    wrong = tmp_path / "elsewhere"
    wrong.mkdir()
    monkeypatch.setattr(
        json.decoder.JSONDecoder, "raw_decode", make_trap(jsontrap.ORIGINAL_RAW_DECODE, wrong)
    )
    assert config.effective(f, {}).values["model"] == "f"


def test_session_trap_is_installed_on_the_real_src():
    from tidyfold import strictjson

    assert json.decoder.JSONDecoder.raw_decode.__name__ == "raw_decode"
    assert json.decoder.JSONDecoder.raw_decode.__module__ == "jsontrap"
    assert strictjson.loads(b"[1]") == [1]


# ---- what the runtime trap does NOT see: each example is pinned as still MISSED ----------------


class _T(threading.Thread):
    """Test-side thread (no src frame) that records the outcome of its target."""

    def __init__(self, *, target, args):
        super().__init__()
        self._target_, self._args_ = target, args
        self.out = self.err = None

    def run(self):
        try:
            self.out = self._target_(*self._args_)
        except BaseException as e:  # noqa: BLE001
            self.err = e


def _thread_case(pkg, monkeypatch):
    src = "t = T(target=json.loads, args=('[1]',))\nt.start()\nt.join()\nresult = t"
    t = run_planted(pkg, monkeypatch, "import json\n" + src, extra={"T": _T})
    assert t.err is None
    return t.out


def _partial_case(pkg, monkeypatch):
    src = "import json, functools\nresult = functools.partial(json.loads, '[1]')"
    return run_planted(pkg, monkeypatch, src)()


def _map_case(pkg, monkeypatch):
    return list(run_planted(pkg, monkeypatch, "import json\nresult = map(json.loads, ['[1]'])"))


def _scan_once_case(pkg, monkeypatch):
    src = "import json\nresult = json.JSONDecoder().scan_once('[1]', 0)"
    return run_planted(pkg, monkeypatch, src)


def _c_scanner_case(pkg, monkeypatch):
    src = "import json, json.scanner\nresult = json.scanner.c_make_scanner(json.JSONDecoder())('[1]', 0)"
    return run_planted(pkg, monkeypatch, src)


def _py_scanner_case(pkg, monkeypatch):
    src = "import json, json.scanner\nresult = json.scanner.py_make_scanner(json.JSONDecoder())('[1]', 0)"
    return run_planted(pkg, monkeypatch, src)


def _spoof_case(pkg, monkeypatch):
    src = (
        "import os\n"
        "inner = compile('import json\\nr = json.loads(\"[1]\")', os.path.join(PKG, 'strictjson.py'), 'exec')\n"
        "ns = {}\nexec(inner, ns)\nresult = ns['r']"
    )
    return run_planted(pkg, monkeypatch, src, extra={"PKG": str(pkg)})


def _subprocess_case(pkg, monkeypatch):
    src = (
        "import subprocess, sys\n"
        "p = subprocess.run([sys.executable, '-I', '-c', 'import json; print(json.loads(\"[1]\"))'],"
        " capture_output=True, text=True)\n"
        "result = p.stdout.strip()"
    )
    return run_planted(pkg, monkeypatch, src)


def _never_executed_case(pkg, monkeypatch):
    src = (
        "import json\ndef never():\n    return json.loads('[1]')\nresult = 'defined, never called'"
    )
    return run_planted(pkg, monkeypatch, src)


TRAP_LIMITS = {
    "parse in a thread without a src frame": (_thread_case, [1]),
    "functools.partial returned to the caller": (_partial_case, [1]),
    "map returned to the caller": (_map_case, [[1]]),
    "JSONDecoder().scan_once (C scanner, skips raw_decode)": (_scan_once_case, ([1], 3)),
    "json.scanner.c_make_scanner": (_c_scanner_case, ([1], 3)),
    "json.scanner.py_make_scanner": (_py_scanner_case, ([1], 3)),
    "compile() with a spoofed strictjson.py filename": (_spoof_case, [1]),
    "subprocess": (_subprocess_case, "[1]"),
    "code no test executes": (_never_executed_case, "defined, never called"),
}


@pytest.mark.parametrize("name", TRAP_LIMITS)
def test_trap_limit_example_is_still_missed(pkg, monkeypatch, name):
    case, want = TRAP_LIMITS[name]
    assert case(pkg, monkeypatch) == want


def test_trap_over_eager_case_test_callback_through_a_src_frame_is_blamed(pkg, monkeypatch):
    src = "def call(f):\n    return f()\nresult = call(CB)"
    with pytest.raises(pytest.fail.Exception, match="JSON parsed outside strictjson"):
        run_planted(pkg, monkeypatch, src, extra={"CB": lambda: json.loads("[1]")})


# ---- pins from the part-end mutation run ------------------------------------------------------


def test_trap_message_is_exact(pkg, monkeypatch):
    rp = os.path.realpath(pkg / "bad.py")
    with pytest.raises(
        pytest.fail.Exception, match=rf"^JSON parsed outside strictjson: {re.escape(rp)}:2$"
    ):
        run_planted(pkg, monkeypatch, PLANTED["json.loads"])


def test_trap_sees_a_direct_raw_decode_call_from_src(pkg, monkeypatch):
    """The caller of raw_decode itself (frame 1) is a src frame."""
    src = "import json\nresult = json.JSONDecoder().raw_decode('[1]')"
    with pytest.raises(pytest.fail.Exception, match="JSON parsed outside strictjson"):
        run_planted(pkg, monkeypatch, src)


def test_trap_wrapper_keeps_raw_decode_default_idx(pkg, monkeypatch):
    monkeypatch.setattr(
        json.decoder.JSONDecoder, "raw_decode", make_trap(jsontrap.ORIGINAL_RAW_DECODE, pkg)
    )
    assert json.JSONDecoder().raw_decode("[1]") == ([1], 3)


def test_trap_skips_pseudo_files_even_with_cwd_inside_the_package(pkg, monkeypatch):
    """`<string>`-style frames are skipped, not resolved against the working directory."""
    monkeypatch.chdir(pkg)
    monkeypatch.setattr(
        json.decoder.JSONDecoder, "raw_decode", make_trap(jsontrap.ORIGINAL_RAW_DECODE, pkg)
    )
    ns: dict = {}
    exec(compile("import json\nresult = json.loads('[1]')", "<planted-pseudo-file>", "exec"), ns)  # noqa: S102
    assert ns["result"] == [1]
