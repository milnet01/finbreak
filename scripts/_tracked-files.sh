#!/usr/bin/env bash
# List, NUL-separated, the tracked files that exist in the working tree. Called
# by _export-tracked-tree.sh and ci-docker.sh, which pipe the list into tar: tar
# fails on a name that is not there, so a file deleted but not yet committed
# failed a whole ci-docker.sh run (FIBR-0508).
#
#   scripts/_tracked-files.sh <repo-root>
set -euo pipefail

cd "${1:?usage: $0 <repo-root>}"
git ls-files -z | while IFS= read -r -d '' f; do
    if [ -e "$f" ] || [ -L "$f" ]; then printf '%s\0' "$f"; fi
done
