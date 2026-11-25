"""Derived guard helpers (AST/tree checks) shared by guard tests.

Known limit: modules held as attributes (``self.os = os; self.os.remove(p)``) are not tracked;
only plain-name aliases (imports and ``o = os`` assignments, also chained) are resolved.
"""

from pathlib import Path


def subpackage_dirs(root: Path) -> list[Path]:
    """Every directory directly in ``root`` except ``__pycache__``."""
    return sorted(p for p in root.iterdir() if p.is_dir() and p.name != "__pycache__")


import ast

FORBIDDEN = {
    ("os", "rename"),
    ("os", "replace"),
    ("os", "remove"),
    ("os", "unlink"),
    ("os", "rmdir"),
    ("os", "removedirs"),
    ("shutil", "move"),
    ("shutil", "rmtree"),
}
FORBIDDEN_METHODS = {"unlink", "rmdir", "rename"}
EXEMPT = {"src/tidyfold/fsguard.py", "src/tidyfold/datafs.py"}
TRACKED = {"os", "shutil", "subprocess"}
PROC_EXACT = {
    ("os", "system"),
    ("os", "popen"),
    ("subprocess", "getoutput"),
    ("subprocess", "getstatusoutput"),
}
PROC_PREFIX = {"os": ("exec", "spawn", "posix_spawn")}


def _is_proc(mod: str, name: str) -> bool:
    return (mod, name) in PROC_EXACT or name.startswith(PROC_PREFIX.get(mod, ("\0",)))


def find_violations(source: str, relpath: str) -> list[str]:
    tree = ast.parse(source)
    exempt = relpath in EXEMPT
    # local name -> module; bare os/shutil/subprocess resolve even without an import
    mods: dict[str, str] = {m: m for m in TRACKED}
    names: dict[str, tuple[str, str]] = {}  # local name -> (module, attr)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                if top in TRACKED:
                    mods[a.asname or top] = top if a.asname is None else a.name
        elif isinstance(node, ast.ImportFrom) and node.module in TRACKED:
            for a in node.names:
                names[a.asname or a.name] = (node.module, a.name)

    changed = True
    while changed:  # assignment aliases, also via an already-tracked alias
        changed = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Name)
                and node.value.id in mods
            ):
                for t in node.targets:
                    if isinstance(t, ast.Name) and t.id not in mods:
                        mods[t.id] = mods[node.value.id]
                        changed = True

    found: dict[tuple[int, int], str] = {}

    def flag(node: ast.AST, text: str) -> None:
        found.setdefault((node.lineno, node.col_offset), f"{relpath}:{node.lineno}: {text}")

    def resolve(func: ast.expr) -> tuple[str, str] | None:
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            mod = mods.get(func.value.id)
            return (mod, func.attr) if mod else None
        if isinstance(func, ast.Name):
            return names.get(func.id)
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and not exempt and node.module in TRACKED:
            if any((node.module, a.name) in FORBIDDEN for a in node.names):
                flag(node, f"forbidden import from {node.module}")
        elif isinstance(node, ast.Attribute) and not exempt:
            ref = resolve(node)
            if ref in FORBIDDEN:
                flag(node, f"forbidden reference {ref[0]}.{ref[1]}")
        elif isinstance(node, ast.Call):
            func = node.func
            ref = resolve(func)
            if (
                not exempt
                and isinstance(func, ast.Name)
                and func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in mods
                and isinstance(node.args[1], ast.Constant)
                and (mods[node.args[0].id], node.args[1].value) in FORBIDDEN
            ):
                flag(node, "forbidden getattr on os/shutil")
            if (
                not exempt
                and isinstance(func, ast.Attribute)
                and (
                    func.attr in FORBIDDEN_METHODS
                    or (func.attr == "replace" and len(node.args) == 1 and not node.keywords)
                )
            ):
                flag(node, f"forbidden method .{func.attr}()")
            for kw in node.keywords:
                if kw.arg == "shell" and not (
                    isinstance(kw.value, ast.Constant) and kw.value.value is False
                ):
                    flag(node, "shell= must be constant False")
                if kw.arg is None and ref and ref[0] == "subprocess":
                    flag(node, "**kwargs to subprocess call")
            if ref and _is_proc(*ref):
                flag(node, f"shell-like process start {ref[0]}.{ref[1]}")
    return sorted(found.values())
