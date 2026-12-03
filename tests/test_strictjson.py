import ast
import json
import os
from pathlib import Path

import pytest

from tidyfold import strictjson


def depth_of(value) -> int:
    """Own iterative depth counter: scalar 0, each list/dict level +1."""
    best = 0
    stack = [(value, 0)]
    while stack:
        v, d = stack.pop()
        if isinstance(v, list | dict):
            d += 1
            best = max(best, d)
            stack.extend((c, d) for c in (v.values() if isinstance(v, dict) else v))
    return best


def nest_list(n: int) -> bytes:
    return b"[" * n + b"1" + b"]" * n


def nest_dict(n: int) -> bytes:
    return b'{"a":' * n + b"1" + b"}" * n


def test_depth_counter_itself():
    assert depth_of(1) == 0
    assert depth_of([]) == 1
    assert depth_of(json.loads(nest_list(32))) == 32
    assert depth_of(json.loads(nest_dict(32))) == 32
    assert depth_of({"a": [{"b": [1]}]}) == 4


@pytest.mark.parametrize("make", [nest_list, nest_dict])
def test_depth_32_returned(make):
    raw = make(32)
    assert depth_of(json.loads(raw)) == 32
    assert strictjson.loads(raw) == json.loads(raw)


def test_depth_32_mixed_returned():
    raw = b'{"a":[' * 16 + b"1" + b"]}" * 16
    assert depth_of(json.loads(raw)) == 32
    assert strictjson.loads(raw) == json.loads(raw)


@pytest.mark.parametrize("make", [nest_list, nest_dict])
def test_depth_33_rejected(make):
    raw = make(33)
    assert depth_of(json.loads(raw)) == 33
    with pytest.raises(ValueError, match="depth"):
        strictjson.loads(raw)


def test_depth_33_mixed_rejected():
    raw = b'{"a":[' * 16 + b"[1]" + b"]}" * 16
    assert depth_of(json.loads(raw)) == 33
    with pytest.raises(ValueError, match="depth"):
        strictjson.loads(raw)


@pytest.mark.parametrize("n", [100000, 250000])
def test_balanced_very_deep_rejected(n):
    with pytest.raises(ValueError):
        strictjson.loads(nest_list(n))


def test_unbalanced_deep_rejected():
    with pytest.raises(ValueError):
        strictjson.loads(b"[" * 100000)


@pytest.mark.parametrize(
    "raw",
    [
        b"NaN",
        b"Infinity",
        b"-Infinity",
        b"[NaN]",
        b"1e999",
        b"-1e999",
        b"\xff",
        "[1]".encode("utf-16"),
        "[1]".encode("utf-32"),
        b"\xef\xbb\xbf[1]",
        b"not json",
        b"",
    ],
)
def test_rejected_inputs(raw):
    with pytest.raises(ValueError):
        strictjson.loads(raw)


@pytest.mark.parametrize(
    ("raw", "want"),
    [(b"1.5", 1.5), (b"0", 0), (b'"x"', "x"), (b"{}", {}), (b'{"a":[1,2.5]}', {"a": [1, 2.5]})],
)
def test_plain_values_returned(raw, want):
    assert strictjson.loads(raw) == want


def test_max_depth_parameter():
    with pytest.raises(ValueError, match="depth"):
        strictjson.loads(b"[]", max_depth=0)
    assert strictjson.loads(b"1", max_depth=0) == 1
    assert strictjson.loads(b"[]", max_depth=1) == []


def test_strictjson_exposes_no_json_name():
    assert not hasattr(strictjson, "json")


def test_max_depth_constant():
    assert strictjson.MAX_DEPTH == 32


def test_recursion_error_converted(monkeypatch):
    def boom(*a, **k):
        raise RecursionError("x")

    monkeypatch.setattr(strictjson._json, "loads", boom)
    with pytest.raises(ValueError) as ei:
        strictjson.loads(b"[1]")
    assert isinstance(ei.value.__cause__, RecursionError)


_JSON_MODULES = {"json", "_json"}

# Regression guard only. What this static scan does NOT see: each entry has one concrete example,
# and `test_guard_limit_example_is_still_missed` pins that the scan still misses it (so the list
# stays honest when someone hardens the guard). The runtime trap (conftest.py, jsontrap.py) covers
# code the tests execute; its own limits are TRAP_LIMITS in test_json_trap.py.
GUARD_LIMITS = {
    "sys.modules": 'import sys\nsys.modules["json"].loads(x)',
    "__globals__": "import json\njson.dumps.__globals__['loads'](x)",
    "getattr on a computed name": 'import sys\ngetattr(sys.modules["js" + "on"], "loads")(x)',
    "vars": 'import sys\nvars(sys.modules["js" + "on"])["loads"](x)',
    "eval": "eval(\"__import__('js' + 'on')\")",
    "exec": 'exec("import json; json.loads(x)")',
    "builtins.__import__": 'import builtins\nbuiltins.__import__("json")',
    "pkgutil.resolve_name": 'import pkgutil\npkgutil.resolve_name("json.loads")(x)',
    "split-constant f-string": 'import importlib\nimportlib.import_module(f"j{x}")',
}
# Not JSON readers, so not goals of the guard.
GUARD_NON_GOALS = {
    "ast.literal_eval": "import ast\nast.literal_eval(x)",
    "marshal": "import marshal\nmarshal.loads(x)",
    "pickle": "import pickle\npickle.loads(x)",
}


def _import_module_ok(call: ast.Call) -> bool:
    """Only `import_module(f"{package.__name__}...")` (or an f-string led by a safe constant)."""
    if len(call.args) != 1 or call.keywords:
        return False
    arg = call.args[0]
    if not isinstance(arg, ast.JoinedStr) or not arg.values:
        return False
    first = arg.values[0]
    if isinstance(first, ast.Constant):
        return isinstance(first.value, str) and not first.value.lstrip("_").startswith("json")
    return (
        isinstance(first, ast.FormattedValue)
        and isinstance(first.value, ast.Attribute)
        and first.value.attr == "__name__"
        and isinstance(first.value.value, ast.Name)
        and first.value.value.id == "package"
    )


def json_violations(source: str) -> list[str]:
    """Allow-list: a bare `import json` and the name `json` only as the value of `.dumps`."""
    tree = ast.parse(source)
    allowed: set[int] = set()
    ok_import_module: set[int] = set()
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _import_module_ok(node):
            ok_import_module.add(id(node.func))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "dumps"
            and isinstance(node.value, ast.Name)
            and node.value.id == "json"
        ):
            allowed.add(id(node.value))
        # every reference to import_module must be the `func` of an allowed call
        # (catches `f = importlib.import_module` and `partial(importlib.import_module, ...)`)
        if isinstance(node, ast.Attribute | ast.Name) and id(node) not in ok_import_module:
            ref = node.attr if isinstance(node, ast.Attribute) else node.id
            if ref == "import_module":
                out.append(f"line {node.lineno}: import_module")
        if isinstance(node, ast.Attribute) and node.attr == "_json":
            out.append(f"line {node.lineno}: ._json")
        if isinstance(node, ast.Name) and node.id == "__import__":
            out.append(f"line {node.lineno}: __import__")
        if isinstance(node, ast.Import):
            for a in node.names:
                root = a.name.split(".")[0]
                if root in _JSON_MODULES and not (a.name == "json" and a.asname is None):
                    out.append(f"line {node.lineno}: import {a.name}")
        if isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if node.level == 0 and root in _JSON_MODULES:
                out.append(f"line {node.lineno}: from {node.module}")
            if any(a.name == "_json" for a in node.names):
                out.append(f"line {node.lineno}: import of the name _json")
            if node.level == 0 and any(a.name == "import_module" for a in node.names):
                out.append(f"line {node.lineno}: from {node.module} import import_module")
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "json" and id(node) not in allowed:
            out.append(f"line {node.lineno}: name json")
    return out


PLANTED = [
    "from json import loads\nloads(x)",
    "import json as j\nj.loads(x)",
    "from json.decoder import JSONDecoder",
    "import _json",
    "import json.decoder",
    '__import__("json")',
    'import importlib\nimportlib.import_module("json")',
    "from importlib import import_module",
    'import json\ngetattr(json, "loads")',
    'import json\nvars(json)["loads"]',
    "import json\njson.JSONDecoder()",
    "import json\njson.loads(x)",
    'import importlib\nimportlib.import_module("json").loads(x)',
    'import importlib\nimportlib.import_module(f"json{x}")',
    "import importlib\nimportlib.import_module(name)",
    "import importlib\nf = importlib.import_module\nf('json')",
    "import importlib, functools\nfunctools.partial(importlib.import_module, 'json')",
    "from tidyfold.strictjson import _json",
    "from tidyfold import strictjson\nstrictjson._json.loads(x)",
    "from importlib import import_module as im",
]


@pytest.mark.parametrize("source", PLANTED)
def test_json_violations_catches_each_bypass(source):
    assert json_violations(source) != []


@pytest.mark.parametrize(
    "source",
    [
        "import json\njson.dumps(x)",
        "import json\n",
        "import json\nx = json.dumps(1)",
        'import importlib\nimportlib.import_module(f"{package.__name__}.{info.name}")',
    ],
)
def test_json_violations_allows(source):
    assert json_violations(source) == []


@pytest.mark.parametrize("name", GUARD_LIMITS)
def test_guard_limit_example_is_still_missed(name):
    assert json_violations(GUARD_LIMITS[name]) == []


@pytest.mark.parametrize("name", GUARD_NON_GOALS)
def test_guard_non_goal_is_clean(name):
    assert json_violations(GUARD_NON_GOALS[name]) == []


def scan_tree(src_dir: Path) -> tuple[list[str], dict[str, list[str]]]:
    scanned = sorted(p.relative_to(src_dir).as_posix() for p in src_dir.rglob("*.py"))
    offenders = {}
    for rel in scanned:
        if rel == "strictjson.py":
            continue
        found = json_violations((src_dir / rel).read_text(encoding="utf-8"))
        if found:
            offenders[rel] = found
    return scanned, offenders


def derived_py_files(src_dir: Path) -> list[str]:
    out = []
    for dirpath, _dirs, files in os.walk(src_dir):
        for f in files:
            if f.endswith(".py"):
                out.append((Path(dirpath) / f).relative_to(src_dir).as_posix())
    return sorted(out)


def test_planted_subpackage_file_is_flagged(tmp_path):
    (tmp_path / "sub" / "deep").mkdir(parents=True)
    (tmp_path / "ok.py").write_text("import json\njson.dumps(1)\n")
    (tmp_path / "sub" / "deep" / "bad.py").write_text("import json as j\nj.loads(x)\n")
    scanned, offenders = scan_tree(tmp_path)
    assert scanned == ["ok.py", "sub/deep/bad.py"]
    assert list(offenders) == ["sub/deep/bad.py"]


def test_no_other_json_reader():
    src_dir = Path(__file__).resolve().parents[1] / "src" / "tidyfold"
    scanned, offenders = scan_tree(src_dir)
    assert scanned == derived_py_files(src_dir)
    assert {"ledger.py", "config.py", "view.py", "lock.py", "backend.py", "cli.py"} <= set(scanned)
    assert offenders == {}


def _nest(n: int) -> str:
    return "[" * (n - 1) + "1" + "]" * (n - 1)


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("[1," + _nest(33) + "]", False),
        ("[" + _nest(32) + "," + _nest(33) + "]", False),
        ("[1," + _nest(31) + "]", True),
        ("[" + _nest(31) + ",1]", True),
    ],
)
def test_list_non_first_element_depth(text, ok):
    if ok:
        assert strictjson.loads(text.encode()) == json.loads(text)
    else:
        with pytest.raises(ValueError, match="depth"):
            strictjson.loads(text.encode())


def _recurse(k: int, fn):
    import inspect
    import sys

    def go(n):
        return fn() if n <= 0 else go(n - 1)

    # leave k frames of headroom below the limit
    return go(sys.getrecursionlimit() - len(inspect.stack(0)) - k)


def _escaped_from_loads(e: BaseException) -> bool:
    tb = e.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_name == "loads" and tb.tb_frame.f_code.co_filename.endswith(
            "strictjson.py"
        ):
            return True
        tb = tb.tb_next
    return False


def _edge_outcomes(raw: bytes) -> dict[str, int]:
    out = {"result": 0, "value_error": 0, "recursion_before_loads": 0}
    for k in range(40):
        try:
            _recurse(k, lambda: strictjson.loads(raw))
            out["result"] += 1
        except ValueError:
            out["value_error"] += 1
        except RecursionError as e:
            # raised in the caller before `loads` ran its body is a test-stack artefact
            assert not _escaped_from_loads(e), "RecursionError escaped strictjson.loads"
            out["recursion_before_loads"] += 1
    return out


def test_loads_near_recursion_limit_only_value_error_or_result():
    raw = ("[" * 25 + "1" + "]" * 25).encode()
    out = _edge_outcomes(raw)
    assert sum(out.values()) == 40
    # witness: the edge was really reached inside loads (converted), not just far from it
    assert out["value_error"] >= 1


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"NaN", "non-finite constant NaN"),
        (b"-Infinity", "non-finite constant -Infinity"),
        (b"1e999", "float overflow"),
        (b"[[1]]", None),
    ],
)
def test_error_messages_are_exact(raw, message):
    if message is None:
        with pytest.raises(ValueError) as e:
            strictjson.loads(raw, max_depth=1)
        assert str(e.value) == "JSON depth exceeds 1"
    else:
        with pytest.raises(ValueError) as e:
            strictjson.loads(raw)
        assert str(e.value) == message


def test_recursion_message_is_exact(monkeypatch):
    def boom(*a, **k):
        raise RecursionError("x")

    monkeypatch.setattr(strictjson._json, "loads", boom)
    with pytest.raises(ValueError) as e:
        strictjson.loads(b"[1]")
    assert str(e.value) == "JSON nested too deeply"
