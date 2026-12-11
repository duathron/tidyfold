"""Check that every collected pytest test ran and none failed (dev tool, stdlib only).

Usage: python3 scripts/count_tests.py COLLECT_FILE JUNIT_FILE
COLLECT_FILE is the output of `pytest --collect-only -q`; JUNIT_FILE comes from the real run.
Exit 0 if the junit `tests` total equals the collected number and no test failed or errored.
Exit 1 with a named reason on stderr otherwise.
"""

import re
import sys
from pathlib import Path
from xml.etree import ElementTree

COLLECTED = re.compile(r"([0-9]+) tests? collected in .*")


class PlainNumberError(ValueError):
    """A junit count attribute is not made of ASCII digits only."""


# Note: a module-level `pytest.skip(allow_module_level=True)` is reported as an extra junit
# testcase that was not collected, so `ran` exceeds `want` and this check fails closed.


def fail(reason: str) -> int:
    print(f"count_tests: {reason}", file=sys.stderr)
    return 1


def collected_count(text: str) -> int | None:
    """The number on the last non-empty line, if that line is exactly the pytest summary."""
    lines = [line for line in text.splitlines() if line.strip()]
    match = COLLECTED.fullmatch(lines[-1]) if lines else None
    return int(match.group(1)) if match else None


def junit_totals(path: Path) -> tuple[int, int, int]:
    """Sums of tests, failures and errors over all testsuite elements."""
    root = ElementTree.parse(path).getroot()
    totals = [0, 0, 0]
    for suite in root.iter("testsuite"):
        for i, key in enumerate(("tests", "failures", "errors")):
            raw = suite.get(key, "0")
            if not (raw.isascii() and raw.isdigit()):
                raise PlainNumberError(key)
            totals[i] += int(raw)
    return totals[0], totals[1], totals[2]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        return fail("usage: count_tests.py COLLECT_FILE JUNIT_FILE")
    collect_path, junit_path = Path(argv[0]), Path(argv[1])
    try:
        want = collected_count(collect_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        want = None
    if want is None:
        return fail("collect output has no 'N tests collected in ...' last line")
    if not junit_path.is_file():
        return fail("no junit file: the test run ended before pytest wrote its report")
    try:
        ran, failed, errored = junit_totals(junit_path)
    except PlainNumberError as exc:
        return fail(f"junit attribute {exc} is not a plain number")
    except (ElementTree.ParseError, ValueError, OSError):
        return fail("junit file is not readable")
    if ran != want:
        return fail(f"ran {ran} of {want} collected tests")
    if failed:
        return fail(f"{failed} failed")
    if errored:
        return fail(f"{errored} errored")
    print(f"count_tests: ok, {ran} tests ran")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
