#!/usr/bin/env bash
# Print the version in src/finbreak/__init__.py, the single source of truth.
# Called by build-smoke.sh, release-linux.sh and release-windows.sh, which each
# parsed it their own way and disagreed on a version that is not X.Y.Z
# (FIBR-0508). Anything else is refused: .claude/bump.json's version_pattern
# takes only X.Y.Z too.
#
#   scripts/_read-version.sh
set -euo pipefail

INIT="$(cd "$(dirname "$0")/.." && pwd)/src/finbreak/__init__.py"
VERSION="$(sed -nE 's/^__version__ = "([0-9]+\.[0-9]+\.[0-9]+)"$/\1/p' "$INIT")"
[[ "$VERSION" =~ ^[0-9.]+$ ]] || { echo "$0: no single __version__ = \"X.Y.Z\" line in $INIT" >&2; exit 1; }
printf '%s\n' "$VERSION"
