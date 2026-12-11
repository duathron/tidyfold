#!/bin/sh
# Full check for the push hook: starts in the repo root and runs the same steps as CI.
set -eu
cd "$(dirname "$0")/.."
exec sh scripts/ci-local.sh
