#!/bin/sh
# Full check for the push hook: starts in the repo root and runs the same steps as CI.
set -eu
cd "$(dirname "$0")/.."
[ "$(uname -s)" = Darwin ] || exec sh scripts/ci-local.sh

# macOS: everything below the default $TMPDIR (/var/folders) is about three times slower than
# below /private/tmp, and the push hook has a time limit. So the check gets a new folder there.
tmp=$(mktemp -d /private/tmp/tidyfold-check.XXXXXX)  # set -e: no folder, no check
x='[A-Za-z0-9]'
case $tmp in
    # shellcheck disable=SC2254  # the six characters are patterns on purpose
    /private/tmp/tidyfold-check.$x$x$x$x$x$x) ;;
    *)
        echo "check.sh: mktemp gave no usable folder" >&2
        exit 1
        ;;
esac
trap 'rm -rf "$tmp"' EXIT  # keeps the exit code
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
TMPDIR=$tmp sh scripts/ci-local.sh
