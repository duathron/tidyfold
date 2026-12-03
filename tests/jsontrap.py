"""Runtime trap: no code under src/tidyfold except strictjson.py may parse JSON.

Wraps `json.decoder.JSONDecoder.raw_decode` (reached by `json.loads` and `JSONDecoder.decode`).
On each call the stack is walked to the nearest frame whose file is under `src_dir`; if there
is one and it is not `strictjson.py` directly in `src_dir`, the test fails.
Not seen: code the tests never execute, subprocesses, and direct use of the C scanner
(`json.scanner` / `_json`), which skips `raw_decode`.
"""

import functools
import os
import sys

import pytest

# Set by the session fixture in conftest.py (the dir is derived from the imported package).
SESSION_SRC_DIR = None
ORIGINAL_RAW_DECODE = None


@functools.lru_cache(maxsize=4096)
def _real(filename: str) -> str:
    return os.path.realpath(filename)


def make_trap(real, src_dir):
    src = os.path.realpath(src_dir)
    prefix = src + os.sep
    allowed = os.path.join(src, "strictjson.py")

    def raw_decode(self, s, idx=0):
        f = sys._getframe(1)
        while f is not None:
            fn = f.f_code.co_filename
            if not fn.startswith("<"):
                rp = _real(fn)
                if rp.startswith(prefix):
                    if rp != allowed:
                        pytest.fail(f"JSON parsed outside strictjson: {rp}:{f.f_lineno}")
                    break
            f = f.f_back
        return real(self, s, idx)

    return raw_decode
