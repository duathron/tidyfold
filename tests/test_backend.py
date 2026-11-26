import http.server
import json
import socket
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


class Srv:
    def __init__(self, handler):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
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
        self.port = self.sock.getsockname()[1]
        self.stop = False
        self.t = threading.Thread(target=self.loop, daemon=True)

    def loop(self):
        while not self.stop:
            try:
                c, _ = self.sock.accept()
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
    v = backend.verify(SPEC, probe=mp(GOOD))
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
        v = backend.verify(spec_for(s.port))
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
    import subprocess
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
