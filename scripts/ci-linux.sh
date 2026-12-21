#!/bin/sh
# Run the CI checks inside a Linux container (Python 3.12 only).
# Packages are installed as root; the checks run as a normal user, because tidyfold refuses root.
set -eu
REPO=$(cd "$(dirname "$0")/.." && pwd)
# Worktree: .git is a file pointing at the host's common git dir; mount it at the same path.
COMMON=$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir)
docker run --rm -e UV_PROJECT_ENVIRONMENT=/tmp/venv -v "$REPO":/src:ro -v "$COMMON":"$COMMON":ro python:3.12-slim sh -c 'apt-get -qq update && apt-get -qq install -y git >/dev/null && pip install -q uv && useradd --create-home ci && cp -a /src /w && chown -R ci: /w && exec su ci -c "git config --global --add safe.directory \"*\" && cd /w && sh scripts/ci-local.sh"'
