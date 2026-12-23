#!/usr/bin/env bash
# Copy the files git tracks, and nothing else, into a directory. Called by
# build-smoke.sh, which mounts the copy into the build container (FIBR-0495).
#
#   scripts/_export-tracked-tree.sh <repo-root> <dest-dir>
#
# The build container has network access and runs third-party code (pip
# builds, PyInstaller hooks). Mounting the working tree would hand it every
# gitignored file too: the signing key under release/, .corpus-numbers, local
# vaults. And PyInstaller's --add-data copies whole directories, so an ignored
# file under src/finbreak/data or ui/icons would ship inside the AppImage.
#
# Tracked files are copied as they stand in the working tree, so a smoke run
# tests uncommitted edits. A tracked file deleted from the tree is skipped.
set -euo pipefail

if [ "$#" -ne 2 ]; then
    echo "usage: $0 <repo-root> <dest-dir>" >&2
    exit 2
fi
root="$1"
[ -d "$2" ] || { echo "$0: $2 is not a directory" >&2; exit 2; }
# Absolute before the cd below, or a relative one is looked up inside the repo.
dest="$(cd "$2" && pwd)"
here="$(cd "$(dirname "$0")" && pwd)"

cd "$root"
"$here/_tracked-files.sh" . \
    | tar -c --null --no-recursion -T - \
    | tar -x -C "$dest"
