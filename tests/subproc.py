"""Run a child process in its own process group; the group is killed when the call ends."""

import contextlib
import os
import signal
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def child_env(extra_path: Path | None = None, **more: str) -> dict[str, str]:
    paths = [str(SRC)] if extra_path is None else [str(extra_path), str(SRC)]
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "TIDYFOLD_DATA_DIR": os.environ.get("TIDYFOLD_DATA_DIR", ""),
        "PYTHONPATH": os.pathsep.join(paths),
    }
    env.update(more)
    return env


def run_group(
    argv: list[str], *, env: dict[str, str], cwd: Path | None = None, timeout: int = 60
) -> tuple[int, str, str]:
    """Run `argv` in its own process group; the group is killed when the call ends.

    Limit: the group is killed after its leader has been reaped. If the system reuses the pid in
    between, a foreign group can be hit.
    """
    proc = subprocess.Popen(
        argv,
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    return (
        proc.returncode,
        out.decode("utf-8", "surrogateescape"),
        err.decode("utf-8", "surrogateescape"),
    )


def run_python(code: str, *args: str, env: dict[str, str], timeout: int = 60):
    return run_group([sys.executable, "-c", code, *args], env=env, timeout=timeout)
