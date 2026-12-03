"""The one JSON reader: UTF-8 only, finite numbers, bounded depth.

Raises ValueError only (RecursionError anywhere in decode, parse or depth walk is converted).
Depth is checked after parsing, iteratively.
"""

import json as _json

MAX_DEPTH = 32


def _reject(name: str) -> None:
    raise ValueError(f"non-finite constant {name}")


def _finite(s: str) -> float:
    f = float(s)
    if f in (float("inf"), float("-inf")):
        raise ValueError("float overflow")
    return f


def _depth(value: object) -> int:
    best = 0
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        v, d = stack.pop()
        if isinstance(v, list):
            d += 1
            best = max(best, d)
            stack.extend((c, d) for c in v)
        elif isinstance(v, dict):
            d += 1
            best = max(best, d)
            stack.extend((c, d) for c in v.values())
    return best


def loads(raw: bytes, *, max_depth: int = MAX_DEPTH) -> object:
    try:
        value = _json.loads(raw.decode("utf-8"), parse_constant=_reject, parse_float=_finite)
        too_deep = _depth(value) > max_depth
    except RecursionError as e:
        raise ValueError("JSON nested too deeply") from e
    if too_deep:
        raise ValueError(f"JSON depth exceeds {max_depth}")
    return value
