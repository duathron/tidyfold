"""Local Ollama decision-model backend: probes, the "model is local" check and validated calls."""

import os
import re
import socket
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass

from . import config, strictjson

_MAX_BODY = 1024 * 1024
_MAX_RECV = _MAX_BODY + 16 * 1024
_NAME = r"[a-z0-9][a-z0-9._-]{0,127}(:[a-z0-9._-]{1,64})?"
_VERSION = r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}(-[0-9A-Za-z.]{1,32})?"
_TOKEN = object()
_LABEL = r"[a-z][a-z0-9_]{0,23}"
_ANSWER = r"(\S+) +([0-9]{1,3})%\n?"
# where Ollama installs its CLI: the macOS app and Homebrew, the Linux install script and packages
_FIXED = (
    "/usr/local/bin/ollama",
    "/opt/homebrew/bin/ollama",
    "/usr/bin/ollama",
    "/Applications/Ollama.app/Contents/Resources/ollama",
)
_CHILD_PATH = "/usr/bin:/bin"


@dataclass(frozen=True)
class BackendSpec:
    model: str
    port: int
    keepalive: str


def spec_from(effective: config.Effective) -> BackendSpec:
    v = effective.values
    return BackendSpec(v["model"], v["ollama_port"], v["keepalive"])


@dataclass(frozen=True)
class ModelInfo:
    name: str
    size: int
    capabilities: tuple[str, ...]
    remote: bool


@dataclass(frozen=True)
class Probe:
    status: str
    value: object


def _get(spec: BackendSpec, path: str, timeout: float) -> tuple[str, object]:
    deadline = time.monotonic() + timeout

    def left() -> float:
        return max(deadline - time.monotonic(), 0.001)

    def expired() -> bool:
        return deadline - time.monotonic() <= 0

    if expired():
        return ("not_ollama", None)
    sock = None
    try:
        try:
            sock = socket.create_connection(("127.0.0.1", spec.port), timeout=left())
        except ConnectionRefusedError:
            return ("unreachable", None)
        sock.settimeout(left())
        request = f"GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        sock.sendall(request.encode("ascii"))
        data = b""
        while True:
            if expired():
                return ("not_ollama", None)
            sock.settimeout(left())
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) > _MAX_RECV:
                return ("not_ollama", None)
        head, sep, body = data.partition(b"\r\n\r\n")
        if not sep:
            return ("not_ollama", None)
        lines = head.decode("ascii").split("\r\n")
        if not re.fullmatch(r"HTTP/1\.[01] 200 [^\r\n]*", lines[0], re.ASCII):
            return ("not_ollama", None)
        lengths = []
        for line in lines[1:]:
            name, _, value = line.partition(":")
            name = name.strip().lower()
            if name == "transfer-encoding":
                return ("not_ollama", None)
            if name == "content-length":
                lengths.append(value.strip())
        if len(lengths) > 1:
            return ("not_ollama", None)
        if lengths and (
            not re.fullmatch(r"[0-9]{1,10}", lengths[0], re.ASCII) or int(lengths[0]) != len(body)
        ):
            return ("not_ollama", None)
        if len(body) > _MAX_BODY:
            return ("not_ollama", None)
        return ("ok", strictjson.loads(body))
    except (OSError, ValueError, RecursionError):
        return ("not_ollama", None)
    finally:
        if sock is not None:
            sock.close()


def version(spec: BackendSpec, *, timeout: float = 3.0) -> Probe:
    status, obj = _get(spec, "/api/version", timeout)
    if status != "ok":
        return Probe(status, None)
    if isinstance(obj, dict):
        v = obj.get("version")
        if isinstance(v, str) and re.fullmatch(_VERSION, v, re.ASCII):
            return Probe("ok", v)
    return Probe("not_ollama", None)


def models(spec: BackendSpec, *, timeout: float = 3.0) -> Probe:
    status, obj = _get(spec, "/api/tags", timeout)
    if status != "ok":
        return Probe(status, None)
    if not isinstance(obj, dict) or not isinstance(obj.get("models"), list):
        return Probe("not_ollama", None)
    out = []
    for e in obj["models"]:
        if not isinstance(e, dict) or not isinstance(e.get("name"), str):
            continue
        size = e.get("size")
        caps = e.get("capabilities")
        out.append(
            ModelInfo(
                e["name"],
                size if type(size) is int else 0,
                tuple(c for c in caps if isinstance(c, str)) if isinstance(caps, list) else (),
                any(isinstance(k, str) and k.startswith("remote") for k in e),
            )
        )
    return Probe("ok", out)


def spec_ok(spec: BackendSpec, models_probe: Probe) -> list[str]:
    if models_probe.status != "ok":
        return [models_probe.status]
    if not re.fullmatch(_NAME, spec.model, re.ASCII):
        return ["bad_name"]
    wanted = {spec.model} | ({spec.model + ":latest"} if ":" not in spec.model else set())
    hits = [m for m in models_probe.value if m.name in wanted]
    if not hits:
        return ["absent"]
    problems = []
    if any(m.remote for m in hits):
        problems.append("remote")
    if any(m.size <= 0 for m in hits):
        problems.append("not_local")
    if any("decision" not in m.capabilities for m in hits):
        problems.append("no_decision")
    return problems


def find_program() -> str | None:
    """The `ollama` CLI by absolute path: absolute PATH entries, then the fixed places.

    An empty or relative entry would start a file that came with the current folder.
    """
    entries = os.environ.get("PATH", "").split(os.pathsep)
    found = [os.path.join(d, "ollama") for d in entries if os.path.isabs(d)]
    return next((p for p in (*found, *_FIXED) if os.path.isfile(p) and os.access(p, os.X_OK)), None)


@dataclass(frozen=True)
class Verified:
    spec: BackendSpec
    _token: object
    program: str | None = None

    def __post_init__(self) -> None:
        if self._token is not _TOKEN:
            raise TypeError("Verified can only be built by verify()")


def verify(
    spec: BackendSpec, *, timeout: float = 3.0, probe: Probe | None = None, find=None
) -> Verified | list[str]:
    p = probe if probe is not None else models(spec, timeout=timeout)
    problems = spec_ok(spec, p)
    if problems:
        return problems
    program = (find or find_program)()
    if program is None:
        return ["no_program"]
    return Verified(spec, _TOKEN, program)


@dataclass(frozen=True)
class Answer:
    label: str
    pct: int
    p_yes: int | None


class Unusable:
    """The model ran, but its output is not one offered label with 0 to 100 percent.

    Test with `is UNUSABLE`: it has no truth value, so it cannot pass as an answer or as None.
    """

    def __bool__(self) -> bool:
        raise TypeError("UNUSABLE has no truth value")

    def __repr__(self) -> str:
        return "UNUSABLE"


UNUSABLE = Unusable()


def _line(value: object, what: str) -> str:
    if not isinstance(value, str) or not value or any(c in value for c in "\x00\n\r"):
        raise ValueError(f"{what}: must be a non-empty single-line string")
    return value


def _no_paths(value: str) -> str:
    """No "/" and no "\\" in anything the model is shown.

    `ollama run` attaches every existing picture or sound file whose path it finds in the piped
    text (`extractFileNames`, cmd/interactive.go, v0.40.25); every match of its pattern needs
    one of the two. Questions and descriptions are not scanned there; they are cleaned as well.
    """
    return value.replace("/", " ").replace("\\", " ")


def ask(
    verified: Verified,
    kind: str,
    question: str,
    text: str,
    choices: Mapping[str, str] | None = None,
    *,
    timeout: float = 300.0,
    runner=subprocess.run,
) -> Answer | Unusable | None:
    """None: no answer (not started, timeout, exit code not 0). UNUSABLE: see `Unusable`."""
    if type(verified) is not Verified:
        raise TypeError("ask needs a Verified handle from verify()")
    if kind not in ("choice", "yesno"):
        raise ValueError("kind must be 'choice' or 'yesno'")
    if kind == "yesno":
        if choices is not None:
            raise ValueError("yesno takes no choices")
    elif choices is None or not 2 <= len(choices) <= 26:
        raise ValueError("choice needs 2 to 26 choices")
    question = _no_paths(_line(question, "question"))
    pairs = []
    for label, desc in (choices or {}).items():
        if not isinstance(label, str) or not re.fullmatch(_LABEL, label, re.ASCII):
            raise ValueError("bad choice label")
        pairs.append(f"--choice={label}={_no_paths(_line(desc, 'description'))}")
    if not isinstance(text, str) or not _no_paths(text).strip():
        raise ValueError("text must be non-empty")
    text = _no_paths(text)
    if verified.program is None:
        return None
    spec = verified.spec
    argv = [
        verified.program,
        "run",
        spec.model,
        "--nowordwrap",
        f"--keepalive={spec.keepalive}",
        f"--ask={question}",
        *pairs,
    ]
    env = {
        "PATH": _CHILD_PATH,
        "HOME": os.environ.get("HOME", "/"),
        "OLLAMA_HOST": f"127.0.0.1:{spec.port}",
    }
    try:
        done = runner(
            argv,
            input=text.encode("utf-8", "replace"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    if done.returncode != 0:
        return None
    if not isinstance(done.stdout, bytes):
        return UNUSABLE
    try:
        out = done.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return UNUSABLE
    m = re.fullmatch(_ANSWER, out, re.ASCII)
    if m is None or int(m.group(2)) > 100:
        return UNUSABLE
    label, pct = m.group(1), int(m.group(2))
    offered = {"yes", "no"} if kind == "yesno" else set(choices)
    if label not in offered:
        return UNUSABLE
    p_yes = (pct if label == "yes" else 100 - pct) if kind == "yesno" else None
    return Answer(label, pct, p_yes)
