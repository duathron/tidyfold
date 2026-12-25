"""`doctor`: says whether tidyfold can be used here, and what to do if not (A18).

Checks only: nothing is written or created, Ollama is not started and no model is asked. Each rule
belongs to its module (`backend`, `config`, `paths`, `taxonomy`, `protect`); this one turns the
answers into one entry per check. `ok` is true, false, or None for a note or a check that could not
run. Every text is fixed: no path, no name and no value from a file or from Ollama is shown.
Every check runs, whatever the others say.
"""

import argparse
import functools
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType

from tidyfold import backend, cli, config, paths, protect, taxonomy

Result = tuple[bool | None, str]

_NEEDS_PYTHON = (3, 12)

_MODEL_PROBLEMS = {
    "no_program": "the program ollama was not found; install Ollama or put it on PATH",
    "bad_name": "the setting `model` in data/config.json is not a model name",
    "absent": "the model is not installed; run `ollama pull` with the model named by the setting "
    "`model` (default pplx-decider)",
    "remote": "the configured model runs on a remote server; set `model` to a local one",
    "not_local": "the configured model is not stored locally; run `ollama pull` for it again",
    "no_decision": "the configured model cannot make decisions; set `model` to a decision model "
    "(default pplx-decider)",
}


def _platform() -> Result:
    if sys.platform == "darwin" or sys.platform.startswith("linux"):
        return True, "this platform is supported"
    return False, "this platform is not supported; use macOS or Linux"


def _python() -> Result:
    if sys.version_info[:2] >= _NEEDS_PYTHON:
        return True, "the Python version is new enough"
    return False, "Python 3.12 or newer is required; install it and start bin/tidyfold again"


def _data_root() -> Path:
    return paths.data_root(os.environ, cli.CODE_ROOT, Path.home())


def _data_folder(root: Path | None) -> Result:
    """Read-only: what `paths.ensure_data_root` would meet, without creating anything."""
    bad = (
        False,
        (
            "the data folder cannot be used; set TIDYFOLD_DATA_DIR to a folder of your own, "
            "outside temporary and plugin folders"
        ),
    )
    if root is None:
        return bad
    for folder in (root, root / "data", root / "runs"):
        if os.path.lexists(folder):
            # the root itself may be a link to a folder, its two subfolders may not
            real = folder.is_dir() and (folder == root or not folder.is_symlink())
            if not (real and os.access(folder, os.W_OK | os.X_OK)):
                return bad
        elif folder == root and not os.access(paths.existing_parent(root), os.W_OK | os.X_OK):
            return bad
    return True, "the data folder is usable"


def _defaults() -> config.Effective:
    """The shipped settings, for a broken user file (only `config.load` may read one)."""
    values = {key: spec.default for key, spec in config.DEFAULTS.items()}
    return config.Effective(MappingProxyType(values), MappingProxyType({}), "")


def _settings(root: Path | None) -> tuple[Result, config.Effective]:
    """The settings; with a broken file the other checks go on with the defaults."""
    if root is not None:
        try:
            return (True, "the settings are valid"), config.load(root, {})
        except config.ConfigError:
            pass
    text = "the settings cannot be read; correct or remove data/config.json in the data folder"
    return (False, text), _defaults()


def _categories(root: Path | None, effective: config.Effective) -> Result:
    if root is None:
        return False, "the category list cannot be checked; fix the data folder first"
    try:
        taxonomy.load(root, effective)
    except taxonomy.MissingList:
        return False, "there is no category list; run `tidyfold categories --init de` (or en)"
    except taxonomy.TaxonomyError:
        return False, "the category list is not valid; run `tidyfold categories` to see why"
    return True, "the category list is valid"


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("-")[0].split("."))


def _server(probe: backend.Probe) -> Result:
    if probe.status == "ok":
        return True, "Ollama is reachable"
    if probe.status == "unreachable":
        return False, "Ollama is not reachable; start Ollama, then run doctor again"
    return False, "no usable answer from Ollama; see the check of the port"


def _port(probe: backend.Probe) -> Result:
    if probe.status == "ok":
        return True, "the configured port is answered by Ollama"
    if probe.status == "unreachable":
        return None, "not checked: Ollama is not reachable"
    return False, (
        "something else answers on the configured port, or Ollama hangs; restart Ollama or "
        "set `ollama_port`"
    )


def _server_version(probe: backend.Probe, effective: config.Effective) -> Result:
    if probe.status != "ok":
        return None, "not checked: no answer from Ollama"
    if _numbers(probe.value) >= _numbers(effective.values["min_ollama"]):
        return True, "the Ollama version is new enough"
    return False, "Ollama is older than the setting `min_ollama`; update Ollama"


def _model(effective: config.Effective) -> Result:
    """Asked on its own: a failed version probe must not hide this check."""
    got = backend.verify(backend.spec_from(effective))
    if isinstance(got, backend.Verified):
        return True, "the configured model is installed and local"
    if got[0] in _MODEL_PROBLEMS:
        return False, "; ".join(_MODEL_PROBLEMS[problem] for problem in got)
    if got == ["unreachable"]:
        return None, "not checked: Ollama is not reachable"
    return False, "the list of models could not be read from Ollama; run doctor again"


def _calibration() -> Result:
    return None, (
        "not calibrated: the thresholds are defaults; look at the review before you approve a move"
    )


def _folder(folder: str, root: Path | None, effective: config.Effective) -> Result:
    try:
        protect.root_ok(
            folder,
            data_root=root,
            code_root=cli.CODE_ROOT,
            home=Path.home(),
            env=os.environ,
            extra=effective.values["protect_extra"],
        )
    except protect.RootRefused as e:
        return False, f"{e}; choose another folder"
    return True, "this folder can be sorted"


def _guarded(check: Callable[[], Result]) -> Result:
    try:
        return check()
    except Exception as e:  # noqa: BLE001 - one failing check never hides the others
        return False, f"this check failed ({type(e).__name__}); run doctor again"


def _checks(folder: str | None) -> list[dict]:
    try:
        root = _data_root()
    except Exception:  # noqa: BLE001 - reported by the data folder check
        root = None
    settings, effective = _settings(root)
    # one probe for three checks; if it fails, each of them says so
    probe = functools.cache(lambda: backend.version(backend.spec_from(effective)))
    checks: list[tuple[str, Callable[[], Result]]] = [
        ("platform", _platform),
        ("python", _python),
        ("data_folder", lambda: _data_folder(root)),
        ("settings", lambda: settings),
        ("categories", lambda: _categories(root, effective)),
        ("ollama", lambda: _server(probe())),
        ("port", lambda: _port(probe())),
        ("ollama_version", lambda: _server_version(probe(), effective)),
        ("model", lambda: _model(effective)),
        ("calibration", _calibration),
    ]
    if folder is not None:
        checks.append(("folder", lambda: _folder(folder, root, effective)))
    out = []
    for check_id, check in checks:
        ok, text = _guarded(check)
        out.append({"id": check_id, "ok": ok, "text": text})
    return out


def _run(args: argparse.Namespace) -> int:
    checks = _checks(args.folder)
    ok = all(check["ok"] is not False for check in checks)
    cli.emit({"checks": checks, "ok": ok})
    return 0 if ok else 1


def register(reg) -> None:
    p = reg.add(
        "doctor",
        mutating=False,
        help="check that tidyfold can be used here (changes nothing)",
        sample=lambda d: [["categories", "--init", "de"], ["doctor"], ["doctor", str(d)]],
        shows_names=False,
    )
    p.add_argument("folder", nargs="?", help="also check that this folder can be sorted")
    p.set_defaults(func=_run)
