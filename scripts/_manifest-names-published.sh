#!/usr/bin/env bash
# Is every file SHA256SUMS lists an asset of the release? Called by both release
# scripts after publishing. A line merged in from an earlier run can name a file
# the release no longer carries, and the signed manifest would then vouch for
# something nobody can download (security-model.md INV-13).
#
#   scripts/_manifest-names-published.sh <sumsfile> <asset-list-file>
set -euo pipefail

sums="$1"
# Read once, up front: the callers pass a pipe, which a second read finds empty.
assets="$(cat "$2")"

[ -s "$sums" ] || { echo "release: $sums is missing or empty" >&2; exit 1; }
missing=0
while IFS= read -r line; do
    name="${line#*  }" # gen-checksums.sh writes "<hash>  <name>"
    if ! grep -qxF -- "$name" <<<"$assets"; then
        echo "release: SHA256SUMS lists $name, which the release does not carry" >&2
        missing=1
    fi
done <"$sums"
exit "$missing"
