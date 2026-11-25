"""Entry point; A0b replaces this stub with the real CLI."""

import sys

from tidyfold import __version__


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--version"]:
        print(f"tidyfold {__version__}")
        return 0
    print("usage: tidyfold --version", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
