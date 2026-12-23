import http.server
import json
import os
import re
import socket
import socketserver
import subprocess
import threading
import time
from pathlib import Path

import pytest

from tidyfold import backend, config
from tidyfold.backend import BackendSpec, ModelInfo, Probe

SRC = Path(backend.__file__).read_text(encoding="utf-8")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _NoLookupServer(http.server.ThreadingHTTPServer):
    """No reverse DNS at bind time (the stock `server_bind` calls `socket.getfqdn`)."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]


class Srv:
    def __init__(self, handler):
        self.httpd = _NoLookupServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.t.join(5)


def fixed(body: bytes, status: str = "200 OK", headers: dict | None = None, length=True):
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def do_GET(self):
            self.wfile.write(f"HTTP/1.0 {status}\r\n".encode())
            for k, v in (headers or {}).items():
                self.wfile.write(f"{k}: {v}\r\n".encode())
            if length is True:
                self.wfile.write(f"Content-Length: {len(body)}\r\n".encode())
            self.wfile.write(b"\r\n" + body)

        def log_message(self, *a):
            pass

    return H


def spec_for(port: int) -> BackendSpec:
    return BackendSpec("pplx-decider", port, "30m")


def ver_body(v="0.40.18") -> bytes:
    return json.dumps({"version": v}).encode()


class RawSrv:
    """Raw socket server; `script(conn)` runs per connection."""

    def __init__(self, script):
        self.script = script
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.stop = False
        self.t = threading.Thread(target=self.loop, daemon=True)

    def loop(self):
        while not self.stop:
            try:
                c, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self.handle, args=(c,), daemon=True).start()

    def handle(self, c):
        try:
            c.settimeout(40)
            c.recv(4096)
            self.script(c, self)
        except OSError:
            pass
        finally:
            try:
                c.close()
            except OSError:
                pass

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *a):
        self.stop = True
        self.sock.close()
        self.t.join(5)


def drip(c, srv, data: bytes, gap=0.3, total=30.0):
    end = time.monotonic() + total
    while time.monotonic() < end and not srv.stop:
        c.sendall(data)
        time.sleep(gap)


# ---- spec_from -------------------------------------------------------------


def test_spec_from():
    eff = config.effective(None, {"ollama_port": 12345})
    assert backend.spec_from(eff) == BackendSpec("pplx-decider", 12345, "30m")


def test_test_server_does_no_reverse_lookup(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("socket.getfqdn called while binding the test server")

    monkeypatch.setattr(socket, "getfqdn", boom)
    with Srv(fixed(ver_body("9.9.9"))) as s:
        assert backend.version(spec_for(s.port)) == Probe("ok", "9.9.9")


# ---- version ---------------------------------------------------------------


@pytest.mark.timeout(10)
@pytest.mark.parametrize("v", ["0.40.18", "0.41.0-rc1"])
def test_version_ok(v):
    with Srv(fixed(ver_body(v))) as s:
        assert backend.version(spec_for(s.port)) == Probe("ok", v)


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"version": 5}).encode(),
        b"[]",
        b"<html>",
        json.dumps({"version": "1.2.3; rm"}).encode(),
        b" " * (2 * 1024 * 1024),
    ],
)
def test_version_not_ollama(body):
    with Srv(fixed(body)) as s:
        assert backend.version(spec_for(s.port)) == Probe("not_ollama", None)


@pytest.mark.timeout(10)
def test_connect_timeout_bound_to_deadline(monkeypatch):
    seen = []
    real = socket.create_connection

    def spy(address, *args, **kwargs):
        seen.append(kwargs["timeout"] if "timeout" in kwargs else args[0])
        return real(address, *args, **kwargs)

    monkeypatch.setattr(backend.socket, "create_connection", spy)
    with Srv(fixed(ver_body())) as s:
        assert backend.version(spec_for(s.port), timeout=1.0) == Probe("ok", "0.40.18")
    assert len(seen) == 1
    assert 0 < seen[0] <= 1.0


@pytest.mark.timeout(10)
def test_version_unreachable():
    assert backend.version(spec_for(free_port())) == Probe("unreachable", None)


@pytest.mark.timeout(10)
def test_redirect_not_followed():
    hits = []

    class B(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(1)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(ver_body())

        def log_message(self, *a):
            pass

    with Srv(B) as b:
        loc = f"http://127.0.0.1:{b.port}/api/version"
        with Srv(fixed(b"", "302 Found", {"Location": loc})) as a:
            assert backend.version(spec_for(a.port)) == Probe("not_ollama", None)
    assert hits == []


@pytest.mark.timeout(10)
def test_header_drip_bounded():
    def script(c, srv):
        c.sendall(b"HTTP/1.0 200 OK\r\n")
        drip(c, srv, b"X-a: b\r\n")

    with RawSrv(script) as s:
        t0 = time.monotonic()
        p = backend.version(spec_for(s.port), timeout=1.0)
        assert p == Probe("not_ollama", None)
        assert time.monotonic() - t0 < 1.6


@pytest.mark.timeout(10)
def test_status_line_drip_bounded():
    def script(c, srv):
        end = time.monotonic() + 30
        for ch in b"HTTP/1.0 200":
            if time.monotonic() > end or srv.stop:
                return
            c.sendall(bytes([ch]))
            time.sleep(0.3)
        drip(c, srv, b"x")

    with RawSrv(script) as s:
        t0 = time.monotonic()
        assert backend.version(spec_for(s.port), timeout=1.0) == Probe("not_ollama", None)
        assert time.monotonic() - t0 < 1.6


@pytest.mark.timeout(10)
def test_body_drip_bounded():
    def script(c, srv):
        c.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
        drip(c, srv, b" ")

    with RawSrv(script) as s:
        t0 = time.monotonic()
        assert backend.version(spec_for(s.port), timeout=1.0) == Probe("not_ollama", None)
        assert time.monotonic() - t0 < 1.6


@pytest.mark.timeout(10)
def test_hang_bounded():
    def script(c, srv):
        time.sleep(5)

    with RawSrv(script) as s:
        t0 = time.monotonic()
        assert backend.version(spec_for(s.port), timeout=1.0) == Probe("not_ollama", None)
        assert time.monotonic() - t0 < 1.6


def raw_reply(data: bytes):
    def script(c, srv):
        c.sendall(data)

    return script


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "reply",
    [
        b"HTTP/1.0 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n15\r\n"
        + ver_body()
        + b"\r\n0\r\n\r\n",
        b"HTTP/1.0 200 OK\r\nContent-Length: 50\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\r\nContent-Length: x\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\nContent-Length: %d\r\n\r\n"
        % (len(ver_body()), len(ver_body()))
        + ver_body(),
        b"HTTP/1.0 200 OK\r\n" + b"X: y" + b"\r\n",  # no header terminator
        b"HTTP/1.0 404 Not Found\r\n\r\n" + ver_body(),
        b"HTTP/2 200 OK\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\r\n\r\n" + b'{"version":"1.2.3"}' + b" " * (1024 * 1024 + 100),
        b"HTTP/1.0 200 OK\r\n\r\n" + b"\xff\xfe",
        b"HTTP/1.0 200 OK\r\n\r\n" + b"[" * 100000,
    ],
)
def test_framing_rejected(reply):
    with RawSrv(raw_reply(reply)) as s:
        assert backend.version(spec_for(s.port)) == Probe("not_ollama", None)


@pytest.mark.timeout(10)
def test_framing_valid_without_length():
    with RawSrv(raw_reply(b"HTTP/1.0 200 OK\r\n\r\n" + ver_body())) as s:
        assert backend.version(spec_for(s.port)) == Probe("ok", "0.40.18")


@pytest.mark.timeout(10)
def test_framing_valid_with_length():
    b = ver_body()
    reply = b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(b) + b
    with RawSrv(raw_reply(reply)) as s:
        assert backend.version(spec_for(s.port)) == Probe("ok", "0.40.18")


@pytest.mark.timeout(10)
def test_proxy_ignored(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    with Srv(fixed(ver_body())) as s:
        assert backend.version(spec_for(s.port)).status == "ok"


def test_no_urllib_or_http_client():
    assert "urllib" not in SRC
    assert "http.client" not in SRC
    assert "import http" not in SRC


def test_no_ollama_host_env_read():
    for bad in (
        'os.environ.get("OLLAMA_HOST"',
        'os.getenv("OLLAMA_HOST"',
        'os.environ["OLLAMA_HOST"]',
    ):
        assert bad not in SRC


# ---- models ----------------------------------------------------------------


@pytest.mark.timeout(10)
def test_models_parse():
    payload = {
        "models": [
            {
                "name": "pplx-decider:latest",
                "size": 17475009375,
                "capabilities": ["decision", "vision"],
            },
            {"name": "cloud:x", "size": 0, "remote_host": "https://ollama.com"},
            5,
            {"size": 3},
        ]
    }
    with Srv(fixed(json.dumps(payload).encode())) as s:
        p = backend.models(spec_for(s.port))
    assert p.status == "ok"
    assert p.value == [
        ModelInfo("pplx-decider:latest", 17475009375, ("decision", "vision"), False),
        ModelInfo("cloud:x", 0, (), True),
    ]


@pytest.mark.timeout(10)
def test_models_bad_shape():
    with Srv(fixed(json.dumps({"models": 5}).encode())) as s:
        assert backend.models(spec_for(s.port)) == Probe("not_ollama", None)


# ---- spec_ok / verify ------------------------------------------------------


def mp(*entries):
    return Probe("ok", list(entries))


GOOD = ModelInfo("pplx-decider:latest", 100, ("decision",), False)
SPEC = BackendSpec("pplx-decider", 11434, "30m")


def test_spec_ok_alias():
    assert backend.spec_ok(SPEC, mp(GOOD)) == []


def test_spec_ok_exact_name_with_tag():
    spec = BackendSpec("pplx-decider:q4", 11434, "30m")
    assert backend.spec_ok(spec, mp(ModelInfo("pplx-decider:q4", 5, ("decision",), False))) == []


def test_spec_ok_no_latest_alias_when_tag_given():
    spec = BackendSpec("pplx-decider:q4", 11434, "30m")
    assert backend.spec_ok(spec, mp(GOOD)) == ["absent"]


def test_spec_ok_probe_status():
    assert backend.spec_ok(SPEC, Probe("unreachable", None)) == ["unreachable"]
    assert backend.spec_ok(SPEC, Probe("not_ollama", None)) == ["not_ollama"]


@pytest.mark.parametrize(
    "name", ["--verbose", "Pplx", "a b", "x:", "a" + chr(0), "hf.co/org/m", "", "-a"]
)
def test_spec_ok_bad_name(name):
    assert backend.spec_ok(BackendSpec(name, 11434, "30m"), mp(GOOD)) == ["bad_name"]


def test_spec_ok_absent():
    assert backend.spec_ok(SPEC, mp(ModelInfo("other:latest", 5, ("decision",), False))) == [
        "absent"
    ]
    assert backend.spec_ok(SPEC, mp()) == ["absent"]


def test_spec_ok_remote_size0():
    e = ModelInfo("pplx-decider:latest", 0, ("decision",), True)
    assert backend.spec_ok(SPEC, mp(e)) == ["remote", "not_local"]


def test_spec_ok_size0_only():
    e = ModelInfo("pplx-decider:latest", 0, ("decision",), False)
    assert backend.spec_ok(SPEC, mp(e)) == ["not_local"]


def test_spec_ok_remote_only():
    e = ModelInfo("pplx-decider:latest", 5, ("decision",), True)
    assert backend.spec_ok(SPEC, mp(e)) == ["remote"]


def test_spec_ok_no_decision():
    e = ModelInfo("pplx-decider:latest", 5, ("completion",), False)
    assert backend.spec_ok(SPEC, mp(e)) == ["no_decision"]


def test_spec_ok_all_codes_order():
    e = ModelInfo("pplx-decider:latest", 0, (), True)
    assert backend.spec_ok(SPEC, mp(e)) == ["remote", "not_local", "no_decision"]


def test_spec_ok_duplicates_fail_closed():
    bad = ModelInfo("pplx-decider:latest", 5, ("decision",), True)
    assert backend.spec_ok(SPEC, mp(GOOD, bad)) == ["remote"]
    assert backend.spec_ok(SPEC, mp(bad, GOOD)) == ["remote"]


def test_spec_ok_duplicates_exact_and_latest():
    # a bare name matches both "m" and "m:latest"; the bad one must count
    spec = BackendSpec("m", 11434, "30m")
    good = ModelInfo("m", 5, ("decision",), False)
    bad = ModelInfo("m:latest", 5, (), False)
    assert backend.spec_ok(spec, mp(good, bad)) == ["no_decision"]


def test_verify_ok():
    v = backend.verify(SPEC, probe=mp(GOOD), find=lambda: "/x/ollama")
    assert isinstance(v, backend.Verified)
    assert v.spec == SPEC


def test_verify_problems():
    assert backend.verify(SPEC, probe=Probe("unreachable", None)) == ["unreachable"]


def test_verified_needs_token():
    with pytest.raises(TypeError):
        backend.Verified(SPEC, object())


@pytest.mark.timeout(10)
def test_verify_probes_when_no_probe():
    payload = {"models": [{"name": "pplx-decider:latest", "size": 9, "capabilities": ["decision"]}]}
    with Srv(fixed(json.dumps(payload).encode())) as s:
        v = backend.verify(spec_for(s.port), find=lambda: "/x/ollama")
    assert isinstance(v, backend.Verified)


# ---- extra _get cells (mutation sweep) --------------------------------------


@pytest.mark.timeout(10)
def test_request_shape():
    seen = []

    def script(c, srv):
        c.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + ver_body())

    class Rec(RawSrv):
        def handle(self, c):
            try:
                c.settimeout(5)
                seen.append(c.recv(4096))
                self.script(c, self)
            except OSError:
                pass
            finally:
                c.close()

    with Rec(script) as s:
        assert backend.version(spec_for(s.port)).status == "ok"
    assert seen == [b"GET /api/version HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"]


@pytest.mark.timeout(10)
def test_split_reply():
    def script(c, srv):
        c.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
        time.sleep(0.2)
        c.sendall(ver_body())

    with RawSrv(script) as s:
        assert backend.version(spec_for(s.port)) == Probe("ok", "0.40.18")


DRIP = """
import socket, sys, time
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(1)
print(srv.getsockname()[1], flush=True)
c, _ = srv.accept()
c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
c.recv(4096)
c.sendall(b"HTTP/1.0 200 OK\\r\\n\\r\\n")
end = time.perf_counter() + 4
while time.perf_counter() < end:
    c.sendall(b" ")
    t = time.perf_counter() + 0.0002
    while time.perf_counter() < t:
        pass
"""


@pytest.mark.timeout(15)
def test_fast_drip_bounded():
    import sys

    p = subprocess.Popen([sys.executable, "-c", DRIP], stdout=subprocess.PIPE, text=True)
    try:
        port = int(p.stdout.readline())
        t0 = time.monotonic()
        assert backend.version(spec_for(port), timeout=1.0) == Probe("not_ollama", None)
        assert time.monotonic() - t0 < 1.6
    finally:
        p.terminate()
        p.wait(10)


@pytest.mark.timeout(15)
def test_full_backlog_connect_bounded():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(0)
    port = srv.getsockname()[1]
    fillers = []
    try:
        for _ in range(8):
            f = socket.socket()
            f.setblocking(False)
            f.connect_ex(("127.0.0.1", port))
            fillers.append(f)
        t0 = time.monotonic()
        p = backend.version(spec_for(port), timeout=1.0)
        assert p.status in {"not_ollama", "unreachable"}
        assert time.monotonic() - t0 < 1.6
    finally:
        for f in fillers:
            f.close()
        srv.close()


@pytest.mark.timeout(10)
def test_late_chunk_then_hang_bounded():
    def script(c, srv):
        time.sleep(0.7)
        c.sendall(b"HTTP/1.0 200 OK\r\n")
        time.sleep(5)

    with RawSrv(script) as s:
        t0 = time.monotonic()
        assert backend.version(spec_for(s.port), timeout=1.0) == Probe("not_ollama", None)
        assert time.monotonic() - t0 < 1.5


@pytest.mark.timeout(10)
def test_flood_capped():
    def script(c, srv):
        c.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
        chunk = b" " * 65536
        end = time.monotonic() + 8
        while time.monotonic() < end and not srv.stop:
            c.sendall(chunk)

    with RawSrv(script) as s:
        t0 = time.monotonic()
        assert backend.version(spec_for(s.port), timeout=3.0) == Probe("not_ollama", None)
        assert time.monotonic() - t0 < 1.5


def padded(n: int) -> bytes:
    core = b'{"version":"1.2.3"}'
    return core + b" " * (n - len(core))


@pytest.mark.timeout(10)
def test_body_size_boundary():
    mib = 1024 * 1024
    with RawSrv(raw_reply(b"HTTP/1.0 200 OK\r\n\r\n" + padded(mib))) as s:
        assert backend.version(spec_for(s.port)) == Probe("ok", "1.2.3")
    with RawSrv(raw_reply(b"HTTP/1.0 200 OK\r\n\r\n" + padded(mib + 1))) as s:
        assert backend.version(spec_for(s.port)) == Probe("not_ollama", None)


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "reply",
    [
        b"HTTP/1.0 200 OK" + bytes([0xFF]) + b"\r\n\r\n" + ver_body(),
        b"HTTP/1.2 200 OK\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200\r\n\r\n" + ver_body(),
        b"HTTP/1.0 2000 OK\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\nfoo\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\r\nContent-Length : 5\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\r\nTransfer-Encoding : chunked\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\r\ncontent-length: %d\r\nCONTENT-LENGTH: %d\r\n\r\n"
        % (len(ver_body()), len(ver_body()))
        + ver_body(),
        b"HTTP/1.0 200 OK\r\nTRANSFER-ENCODING: chunked\r\n\r\n" + ver_body(),
        b'HTTP/1.0 200 OK\r\n\r\n{"version":"1.2.3","x":"' + bytes([0xFF]) + b'"}',
        b"XHTTP/1.0 200 OK\r\n\r\n" + ver_body(),
        b"HTTP/1.0 204 No Content\r\n\r\n" + ver_body(),
        b"HTTP/1x0 200 OK\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\r\nContent-Length:50\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\r\nTransfer-Encoding:chunked\r\n\r\n" + ver_body(),
        b"HTTP/1.0 200 OK\r\nContent-Length: %s\r\n\r\n"
        % (str(len(ver_body()))[0] + "_" + str(len(ver_body()))[1:]).encode()
        + ver_body(),
    ],
)
def test_framing_rejected_more(reply):
    with RawSrv(raw_reply(reply)) as s:
        assert backend.version(spec_for(s.port)) == Probe("not_ollama", None)


@pytest.mark.timeout(10)
def test_socket_closed(monkeypatch):
    socks = []
    real = socket.create_connection

    def spy(*a, **k):
        s = real(*a, **k)
        socks.append(s)
        return s

    monkeypatch.setattr(backend.socket, "create_connection", spy)
    with RawSrv(raw_reply(b"HTTP/1.0 200 OK\r\n\r\n" + ver_body())) as s:
        assert backend.version(spec_for(s.port)).status == "ok"
    assert len(socks) == 1 and socks[0].fileno() == -1


@pytest.mark.timeout(10)
@pytest.mark.parametrize("t", [0, -1.0])
def test_no_time_left_is_not_ollama(t):
    with Srv(fixed(ver_body())) as s:
        assert backend.version(spec_for(s.port), timeout=t) == Probe("not_ollama", None)


# ---- ask -------------------------------------------------------------------

CLI = "/opt/dummy/ollama"
V = backend.verify(SPEC, probe=mp(GOOD), find=lambda: CLI)
CHOICES = {"finanzen": "Steuern, Rechnungen", "medien": "Fotos, Videos"}
Q = "Welche Gruppe?"
SECRET = b"SECRET-STDERR"


class Fake:
    def __init__(self, stdout=b"yes  100%\n", rc=0, exc=None):
        self.stdout, self.rc, self.exc, self.calls = stdout, rc, exc, []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(argv, self.rc, stdout=self.stdout, stderr=SECRET)


def test_ask_unverified_handle():
    f = Fake()
    with pytest.raises(TypeError):
        backend.ask(SPEC, "yesno", Q, "t", runner=f)
    assert f.calls == []


def test_ask_argv_env_stdin_shape(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "10.0.0.5:11434")
    f = Fake(b"finanzen  100%\n")
    r = backend.ask(V, "choice", Q, "Steuerbescheid", CHOICES, timeout=7.5, runner=f)
    assert r == backend.Answer("finanzen", 100, None)
    ((argv, kw),) = f.calls
    assert argv == [
        CLI,
        "run",
        "pplx-decider",
        "--nowordwrap",
        "--keepalive=30m",
        "--ask=" + Q,
        "--choice=finanzen=Steuern, Rechnungen",
        "--choice=medien=Fotos, Videos",
    ]
    assert kw["input"] == b"Steuerbescheid"
    assert "Steuerbescheid" not in " ".join(argv)
    assert set(kw["env"]) == {"PATH", "HOME", "OLLAMA_HOST"}
    assert kw["env"]["OLLAMA_HOST"] == "127.0.0.1:11434"
    assert kw["stderr"] is subprocess.DEVNULL
    assert kw["stdout"] is subprocess.PIPE
    assert kw["timeout"] == 7.5
    assert "shell" not in kw or kw["shell"] is False


@pytest.mark.parametrize("home, want", [("/h", "/h"), (None, "/")])
def test_ask_child_environment_is_fixed(monkeypatch, home, want):
    monkeypatch.setenv("PATH", ".:/x/bin")
    monkeypatch.setenv("OLLAMA_MODELS", "/planted")
    monkeypatch.setenv("HTTP_PROXY", "http://planted")
    if home is None:
        monkeypatch.delenv("HOME", raising=False)
    else:
        monkeypatch.setenv("HOME", home)
    f = Fake()
    backend.ask(V, "yesno", Q, "t", runner=f)
    assert f.calls[0][1]["env"] == {
        "PATH": "/usr/bin:/bin",
        "HOME": want,
        "OLLAMA_HOST": "127.0.0.1:11434",
    }


def test_ask_yesno_argv_has_no_choice():
    f = Fake()
    backend.ask(V, "yesno", Q, "t", runner=f)
    assert f.calls[0][0] == [
        CLI,
        "run",
        "pplx-decider",
        "--nowordwrap",
        "--keepalive=30m",
        "--ask=" + Q,
    ]


def test_ask_port_in_env():
    spec = BackendSpec("pplx-decider", 4242, "5m")
    v = backend.verify(spec, probe=mp(GOOD), find=lambda: CLI)
    f = Fake()
    backend.ask(v, "yesno", Q, "t", runner=f)
    assert f.calls[0][1]["env"]["OLLAMA_HOST"] == "127.0.0.1:4242"
    assert "--keepalive=5m" in f.calls[0][0]


OLLAMA_FILE = r"(?:[a-zA-Z]:)?(?:\./|/|\\)[\S\\ ]+?\.(?i:jpg|jpeg|png|webp|wav)\b"
PATHS = [
    "/Volumes/x/Pictures/id.png",
    "./id.JPG",
    r".\id.jpeg",
    r"C:\pics\id.webp",
    "~/voice.wav",
    "a/b.png",
    r"\\host\share\id.png",
]


@pytest.mark.parametrize("path", PATHS)
def test_ask_no_path_reaches_the_program(path):
    assert re.search(OLLAMA_FILE, "see " + path)  # the raw text would attach the file
    f = Fake(b"a  50%\n")
    choices = {"a": "see " + path, "b": "y"}
    backend.ask(V, "choice", "is " + path, "Auszug: " + path + "\n", choices, runner=f)
    ((argv, kw),) = f.calls
    sent = kw["input"].decode()
    for part in [sent, *argv[1:]]:
        assert "/" not in part and "\\" not in part
        assert not re.search(OLLAMA_FILE, part)
    assert sent == "Auszug: " + path.replace("/", " ").replace("\\", " ") + "\n"


def test_ask_text_of_only_slashes_is_empty():
    f = Fake()
    with pytest.raises(ValueError):
        backend.ask(V, "yesno", Q, "/\\/", runner=f)
    assert f.calls == []


def _cli(folder, mode=0o755):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "ollama").write_text("#!/bin/sh\n")
    (folder / "ollama").chmod(mode)
    return str(folder / "ollama")


def test_program_ignores_relative_path_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, "_FIXED", ())
    _cli(tmp_path)
    _cli(tmp_path / "sub")
    monkeypatch.chdir(tmp_path)
    for path in ("", ".", ":", "sub", "sub/..", "./sub"):
        monkeypatch.setenv("PATH", path)
        assert backend.find_program() is None, path
    monkeypatch.setenv("PATH", f".:{tmp_path / 'sub'}")
    assert backend.find_program() == str(tmp_path / "sub" / "ollama")


def test_program_order_and_fixed_places(tmp_path, monkeypatch):
    (tmp_path / "isdir" / "ollama").mkdir(parents=True)
    _cli(tmp_path / "noexec", 0o644)
    first, fixed = _cli(tmp_path / "first"), _cli(tmp_path / "fixed")
    monkeypatch.setattr(backend, "_FIXED", (str(tmp_path / "gone" / "ollama"), fixed))
    skipped = f"{tmp_path / 'isdir'}:{tmp_path / 'noexec'}"
    monkeypatch.setenv("PATH", f"{skipped}:{tmp_path / 'first'}")
    assert backend.find_program() == first
    monkeypatch.setenv("PATH", skipped)
    assert backend.find_program() == fixed
    monkeypatch.delenv("PATH")
    assert backend.find_program() == fixed


def test_fixed_places_are_absolute():
    assert "/usr/local/bin/ollama" in backend._FIXED
    assert "/opt/homebrew/bin/ollama" in backend._FIXED
    assert "/Applications/Ollama.app/Contents/Resources/ollama" in backend._FIXED
    assert all(os.path.isabs(p) for p in backend._FIXED)


def test_verify_without_a_program(monkeypatch):
    assert backend.verify(SPEC, probe=mp(GOOD), find=lambda: None) == ["no_program"]
    monkeypatch.setattr(backend, "_FIXED", ())
    monkeypatch.setenv("PATH", ".")
    assert backend.verify(SPEC, probe=mp(GOOD)) == ["no_program"]


def test_program_is_resolved_once(monkeypatch):
    calls = []
    v = backend.verify(SPEC, probe=mp(GOOD), find=lambda: calls.append(1) or CLI)
    monkeypatch.setenv("PATH", ".")
    f = Fake()
    backend.ask(v, "yesno", Q, "t", runner=f)
    backend.ask(v, "yesno", Q, "t", runner=f)
    assert len(calls) == 1 and [c[0][0] for c in f.calls] == [CLI, CLI]


def test_handle_without_program_starts_nothing():
    f = Fake()
    assert backend.ask(backend.Verified(SPEC, backend._TOKEN), "yesno", Q, "t", runner=f) is None
    assert f.calls == []


@pytest.mark.parametrize("text", ["-rf --verbose " + chr(0) + chr(0xDC80), "x" * 1_000_000, "-x"])
def test_ask_odd_text_only_on_stdin(text):
    f = Fake()
    backend.ask(V, "yesno", Q, text, runner=f)
    argv, kw = f.calls[0]
    assert kw["input"] == text.encode("utf-8", "replace")
    assert all(len(a) < 200 and "rf --verbose" not in a for a in argv)


def test_ask_description_with_dash():
    f = Fake(b"a  100%\n")
    backend.ask(V, "choice", Q, "t", {"a": "-desc", "b": "x"}, runner=f)
    assert "--choice=a=-desc" in f.calls[0][0]


@pytest.mark.parametrize(
    "kind, out, want",
    [
        ("yesno", b"yes  100%\n", backend.Answer("yes", 100, 100)),
        ("yesno", b"no  72%\n", backend.Answer("no", 72, 28)),
        ("yesno", b"yes  0%\n", backend.Answer("yes", 0, 0)),
        ("yesno", b"no  0%\n", backend.Answer("no", 0, 100)),
        ("yesno", b"yes  100%", backend.Answer("yes", 100, 100)),
        ("choice", b"finanzen  100%\n", backend.Answer("finanzen", 100, None)),
        ("choice", b"medien 5%\n", backend.Answer("medien", 5, None)),
    ],
)
def test_ask_parse_ok(kind, out, want):
    ch = CHOICES if kind == "choice" else None
    assert backend.ask(V, kind, Q, "t", ch, runner=Fake(out)) == want


BAD_OUT = [
    (b"maybe  50%\n", "yesno"),
    (b"other  90%\n", "choice"),
    (b"yes  100%\n", "choice"),
    (b"finanzen  100%\n", "yesno"),
    (b"yes  100%\nno  50%\n", "yesno"),
    (b"\x1b[2Kyes  100%\n", "yesno"),
    (b"yes  101%\n", "yesno"),
    (b"yes  -5%\n", "yesno"),
    (b"yes 1000%\n", "yesno"),
    (b"\xff  10%\n", "yesno"),
    (b"", "yesno"),
    (b"yes\n", "yesno"),
    (b"yes  100%\n\n", "yesno"),
    (b" yes  100%\n", "yesno"),
    (b"yes  100% \n", "yesno"),
    (b"yes  100%x\n", "yesno"),
    ("yes  100%\n", "yesno"),
    (None, "yesno"),
]


@pytest.mark.parametrize("out, kind", BAD_OUT)
def test_ask_parse_rejects(out, kind, capsys):
    ch = CHOICES if kind == "choice" else None
    assert backend.ask(V, kind, Q, "t", ch, runner=Fake(out)) is backend.UNUSABLE
    cap = capsys.readouterr()
    assert "SECRET-STDERR" not in cap.out + cap.err


def test_unusable_has_no_truth_value():
    with pytest.raises(TypeError):
        bool(backend.UNUSABLE)
    assert repr(backend.UNUSABLE) == "UNUSABLE"
    assert not isinstance(backend.UNUSABLE, str)


def test_ask_nonzero_rc():
    assert backend.ask(V, "yesno", Q, "t", runner=Fake(b"yes  100%\n", rc=1)) is None


@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired(["ollama"], 1),
        FileNotFoundError("ollama"),
        PermissionError("x"),
        ValueError("x"),
        subprocess.SubprocessError("x"),
    ],
)
def test_ask_runner_errors(exc):
    assert backend.ask(V, "yesno", Q, "t", runner=Fake(exc=exc)) is None


def test_ask_text_encoding_replace_does_not_raise():
    # a lone surrogate must not blow up before the call
    f = Fake()
    assert backend.ask(V, "yesno", Q, chr(0xDC80) + "a", runner=f) is not None


@pytest.mark.parametrize(
    "kind, choices, q, text",
    [
        ("other", None, Q, "t"),
        ("yesno", CHOICES, Q, "t"),
        ("choice", None, Q, "t"),
        ("choice", {"a": "x"}, Q, "t"),
        ("choice", {f"l{i}": "x" for i in range(27)}, Q, "t"),
        ("choice", {"Finanzen": "x", "b": "y"}, Q, "t"),
        ("choice", {"a=b": "x", "b": "y"}, Q, "t"),
        ("choice", {"--x": "x", "b": "y"}, Q, "t"),
        ("choice", {"": "x", "b": "y"}, Q, "t"),
        ("choice", {"a" * 25: "x", "b": "y"}, Q, "t"),
        ("choice", {"a": "x\ny", "b": "y"}, Q, "t"),
        ("choice", {"a": "x\ry", "b": "y"}, Q, "t"),
        ("choice", {"a": "x" + chr(0), "b": "y"}, Q, "t"),
        ("choice", {"a": "", "b": "y"}, Q, "t"),
        ("choice", {"a": 5, "b": "y"}, Q, "t"),
        ("yesno", None, "a\nb", "t"),
        ("yesno", None, "a\rb", "t"),
        ("yesno", None, "a" + chr(0), "t"),
        ("yesno", None, "", "t"),
        ("yesno", None, 5, "t"),
        ("yesno", None, Q, "   "),
        ("yesno", None, Q, ""),
        ("yesno", None, Q, 5),
    ],
)
def test_ask_bad_arguments(kind, choices, q, text):
    f = Fake()
    with pytest.raises(ValueError):
        backend.ask(V, kind, q, text, choices, runner=f)
    assert f.calls == []


def test_ask_choice_bounds_ok():
    f = Fake(b"l0  50%\n")
    two = {"a": "x", "b": "y"}
    ok = backend.Answer
    assert type(backend.ask(V, "choice", Q, "t", two, runner=Fake(b"a  50%\n"))) is ok
    many = {f"l{i}": "x" for i in range(26)}
    assert type(backend.ask(V, "choice", Q, "t", many, runner=f)) is ok
    last = backend.ask(V, "choice", Q, "t", {"a" * 24: "x", "b": "y"}, runner=Fake(b"b  1%\n"))
    assert type(last) is ok


def test_ask_secret_not_in_result_or_output(capsys):
    f = Fake()
    r = backend.ask(V, "yesno", Q, "t", runner=f)
    cap = capsys.readouterr()
    assert "SECRET-STDERR" not in repr(r) + cap.out + cap.err


def test_ollama_host_once_in_source():
    assert SRC.count("OLLAMA_HOST") == 1


def test_ask_default_runner_is_subprocess_run_without_shell():
    import inspect

    sig = inspect.signature(backend.ask)
    assert sig.parameters["runner"].default is subprocess.run
    assert sig.parameters["timeout"].default == 300.0


@pytest.mark.skipif(
    os.environ.get("TIDYFOLD_OLLAMA_IT") != "1", reason="needs local Ollama (TIDYFOLD_OLLAMA_IT=1)"
)
@pytest.mark.timeout(600)
def test_integration_real_model():
    v = backend.verify(backend.spec_from(config.effective(None, {})))
    assert isinstance(v, backend.Verified), v
    text = "Dateiname: Steuerbescheid_2024.pdf\n"
    r = backend.ask(v, "yesno", "Gehört diese Datei zu Finanzen?", text)
    assert r is not None and r.label == "yes" and r.p_yes >= 70
    c = {"finanzen": "Steuern, Rechnungen, Bank", "medien": "Fotos, Videos, Musik"}
    r2 = backend.ask(v, "choice", "In welche Gruppe gehört die Datei?", text, c)
    assert r2 is not None and r2.label == "finanzen"
