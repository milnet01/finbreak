#!/usr/bin/env bash
# Build this platform's signed SHA256SUMS beside its artifact, keeping the line
# the other platform already published (FIBR-0096 § 3.3). Called by both release
# scripts, so either can be re-run in any order.
#
#   scripts/_build-signed-manifest.sh <tag> <artifact> <other-platform-glob>
#
# Leaves SHA256SUMS + SHA256SUMS.sig in the artifact's directory. Any exit but 0
# means the caller must not publish.
set -euo pipefail

TAG="$1"
ARTIFACT="$2"
OTHER="$3"
HERE="$(cd "$(dirname "$0")" && pwd)"
DIST="$(dirname "$ARTIFACT")"
SUMS="$DIST/SHA256SUMS"
echo "== release: building the signed SHA256SUMS manifest =="

# Start clean (INV-4): a stale SHA256SUMS from a PREVIOUS version must not leak
# phantom basenames into this release's merge.
rm -f "$SUMS" "$SUMS.sig"

# Fetch the published manifest, FAILING CLOSED on ambiguity. release-not-found is
# the legitimate first-publish case; ANY other gh failure must abort, never be
# read as "no prior manifest" — else the caller's --clobber upload would REGRESS
# a complete manifest to a single platform.
VIEW_ERR="$(mktemp)"
VIEW_ASSETS="$(mktemp)"
trap 'rm -f "$VIEW_ERR" "$VIEW_ASSETS"' EXIT
if gh release view "$TAG" --json assets --jq '.assets[].name' >"$VIEW_ASSETS" 2>"$VIEW_ERR"; then
    if grep -qx SHA256SUMS "$VIEW_ASSETS"; then
        echo "== release: fetching the published SHA256SUMS to merge into =="
        gh release download "$TAG" -p SHA256SUMS -p SHA256SUMS.sig -D "$DIST" || {
            echo "release: could not download the published SHA256SUMS — aborting (won't regress the manifest to one platform)" >&2; exit 1; }
        # Verify BEFORE trusting the carried line (the anti-laundering gate).
        # Present-but-unverifiable is tampering, not a fresh start: without this
        # the re-sign below would launder a tampered line into a valid signature.
        [ -f "$SUMS.sig" ] || { echo "release: published SHA256SUMS has no .sig — refusing to merge an unverifiable manifest" >&2; exit 1; }
        echo "== release: verifying the fetched SHA256SUMS against RELEASE_PUBLIC_KEY_B64 =="
        python3 "$HERE/_verify-signature.py" "$SUMS" || {
            echo "release: that is the PUBLISHED manifest, not this build's — it may have been altered; refusing to merge it" >&2; exit 1; }
    else
        # The release exists and lists no manifest. That is a fresh start only
        # when nothing says one was ever published (full audit 2026-09-27 row 42).
        "$HERE/_manifest-may-start-fresh.sh" "$VIEW_ASSETS" "$OTHER"
        echo "== release: release $TAG has no SHA256SUMS yet — starting a fresh one =="
    fi
elif grep -qi "release not found" "$VIEW_ERR"; then
    echo "== release: no existing release $TAG — starting a fresh SHA256SUMS =="
else
    echo "release: 'gh release view' failed (not a release-not-found) — aborting rather than risk regressing SHA256SUMS:" >&2
    cat "$VIEW_ERR" >&2
    exit 1
fi

# The helper keeps the fetched other-platform line and adds or replaces only
# this artifact's basename (§ 3.2).
echo "== release: adding $(basename "$ARTIFACT") to SHA256SUMS =="
"$HERE/gen-checksums.sh" "$SUMS" "$ARTIFACT"

# Sign the FINAL merged bytes, never reusing a fetched sig (INV-3), then verify
# what was signed: a signature the committed key rejects must not be published.
echo "== release: signing SHA256SUMS with the release key =="
python3 "$HERE/sign-release.py" "$SUMS"
[ -f "$SUMS.sig" ] || { echo "release: SHA256SUMS.sig was not produced — signing failed?" >&2; exit 1; }
echo "== release: verifying SHA256SUMS.sig against RELEASE_PUBLIC_KEY_B64 =="
python3 "$HERE/_verify-signature.py" "$SUMS"
