#!/usr/bin/env bash
# Cut + publish the LINUX release: build the signed AppImage and publish the
# GitHub release for the CURRENT source version (the FIBR-0016 Linux slice).
#
# Run this FIRST, after `cut-release <X.Y.Z> --no-publish` (FIBR-0275). It creates
# the GitHub release on the vX.Y.Z tag cut-release pushed; on a hand bump with no
# tag yet, the gh publish step makes the tag REMOTELY — nothing here tags locally —
# so step 5 fetches it back and the local clone has it too. The companion
# scripts/release-windows.sh then builds the Windows .exe against that tag and
# attaches it to the SAME release.
#
# What it does:
#   1. Read VERSION from src/finbreak/__init__.py (the single source of truth),
#      check version lockstep across all version-bearing files, and require a
#      clean tree at the commit the tag names (or, before the tag exists, at the
#      pushed branch tip).
#   2. scripts/build-release-appimage.sh → freeze + Python-free clean-room proof +
#      Ed25519-sign → dist/finbreak-<V>-x86_64.AppImage (+ .sig).
#   3. HARD GATE: verify the .sig against the committed RELEASE_PUBLIC_KEY_B64 (the
#      exact key the in-app updater checks) — never publish a release the updater
#      would reject.
#   4. Build the signed SHA256SUMS manifest + linux SBOM, then create the vX.Y.Z
#      GitHub release (non-prerelease, --latest) with the AppImage + .sig + those
#      supply-chain artifacts, and notes lifted from the CHANGELOG [X.Y.Z] section.
#   5. Fetch the just-published tag so `git rev-parse vX.Y.Z` resolves locally,
#      and print its sha.
#
# Prerequisites: the project venv ACTIVE (`. .venv/bin/activate` — cryptography is
# needed to sign + verify), podman/docker on PATH (the build container), a signing
# key at release/finbreak-signing.key (or $FINBREAK_SIGNING_KEY), and an
# authenticated `gh`.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

VERSION="$(scripts/_read-version.sh)"
TAG="v$VERSION"
DIST="$ROOT/dist"
APPIMAGE="finbreak-$VERSION-x86_64.AppImage"
echo "== release-linux: version $VERSION (tag $TAG) =="

# --- preconditions --------------------------------------------------------
command -v gh >/dev/null 2>&1 || { echo "release-linux: gh CLI not on PATH" >&2; exit 1; }
python3 -c "import cryptography" 2>/dev/null || {
    echo "release-linux: activate the venv first (. .venv/bin/activate) — cryptography is needed to sign/verify" >&2; exit 1; }
[ -f release/finbreak-signing.key ] || [ -n "${FINBREAK_SIGNING_KEY:-}" ] || {
    echo "release-linux: no signing key (release/finbreak-signing.key or \$FINBREAK_SIGNING_KEY)" >&2; exit 1; }

# Version lockstep — refuse a half-bumped tree. It RUNS .claude/bump.json's own
# post_check rather than copying it: the copy that stood here checked four of
# its files and let a stale Flatpak tag or OBS revision through (FIBR-0399).
POST_CHECK="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["post_check"])' .claude/bump.json)" || {
    echo "release-linux: could not read post_check from .claude/bump.json" >&2; exit 1; }
if ! LOCKSTEP_OUT="$(bash -c "$POST_CHECK" 2>&1)"; then
    printf '%s\n' "$LOCKSTEP_OUT" >&2
    echo "release-linux: VERSION DRIFT — bump every version-bearing file to $VERSION first (see .claude/bump.json)" >&2
    exit 1
fi

# One release run at a time per clone: both release scripts merge SHA256SUMS,
# and two at once lose a line (FIBR-0399). release-windows.sh takes the same lock.
LOCK="$(git rev-parse --git-dir)/finbreak-release.lock"
exec 9>"$LOCK"
flock -n 9 || { echo "release-linux: another release run holds $LOCK — wait for it to finish" >&2; exit 1; }

[ -z "$(git status --porcelain)" ] || { echo "release-linux: working tree is dirty — commit + push the bump first" >&2; exit 1; }

# The message above says PUSH, and the check above only tested COMMITTED. Step 7
# creates the tag on the REMOTE, off the remote's HEAD — so a committed but
# unpushed bump passed this gate and then tagged the PRE-bump commit, publishing
# assets built from a version the tag does not point at. Nothing caught it
# (FIBR-0327).
#
# Fetch first: without it @{u} is whatever this clone last saw, so the comparison
# answers a stale question. A fetch failure is fatal here rather than skipped —
# the script cannot reach GitHub for the release either.
git fetch --quiet origin || { echo "release-linux: could not fetch origin — cannot tell whether the bump is pushed" >&2; exit 1; }

# The AppImage must be built from the commit the tag names (full audit
# 2026-09-27 row 41). cut-release creates the tag BEFORE this script runs, so a
# commit pushed after it was frozen into that version's AppImage; and counting
# unpushed commits never caught a clone BEHIND its upstream or on another branch.
#   - Tag exists on origin: HEAD must be the commit it names. Nothing else is
#     asked -- a detached checkout of the tag is the fix for a mismatch, and it
#     has no upstream.
#   - No tag yet: HEAD must be the pushed tip (not ahead, not behind), and the
#     release is created with --target "$HEAD_SHA" below, so the tag lands here.
HEAD_SHA="$(git rev-parse HEAD)"
# Every tag, matched exactly below: a pattern argument would drop the "^{}" line.
TAG_REFS="$(git ls-remote --tags origin)" || { echo "release-linux: could not list origin's tags — cannot tell what $TAG names" >&2; exit 1; }
# An annotated tag lists twice: the tag object, then "^{}" peeled to its commit.
TAG_SHA="$(printf '%s\n' "$TAG_REFS" | awk -v peeled="refs/tags/$TAG^{}" -v plain="refs/tags/$TAG" '$2 == peeled { p = $1 } $2 == plain { t = $1 } END { print (p != "" ? p : t) }')"
if [ -n "$TAG_SHA" ]; then
    [ "$TAG_SHA" = "$HEAD_SHA" ] || { echo "release-linux: tag $TAG names $TAG_SHA but HEAD is $HEAD_SHA — the AppImage must be built from the tagged commit. Run: git checkout $TAG" >&2; exit 1; }
else
    UNPUSHED="$(git rev-list --count '@{u}..HEAD')"
    [ "$UNPUSHED" -eq 0 ] || { echo "release-linux: $UNPUSHED commit(s) not pushed — the tag is created on the REMOTE, so it would point at the pre-bump commit. Push first." >&2; exit 1; }
    [ "$HEAD_SHA" = "$(git rev-parse '@{u}')" ] || { echo "release-linux: HEAD is not the pushed branch tip (behind it, or on another branch) — the release would be tagged on a commit this build did not come from." >&2; exit 1; }
fi

# --- 1) build + clean-room + sign the AppImage ----------------------------
echo "== release-linux: building + clean-rooming + signing the AppImage (a few minutes) =="
scripts/build-release-appimage.sh

[ -f "$DIST/$APPIMAGE" ]     || { echo "release-linux: $APPIMAGE was not produced" >&2; exit 1; }
[ -f "$DIST/$APPIMAGE.sig" ] || { echo "release-linux: $APPIMAGE.sig was not produced — signing failed?" >&2; exit 1; }

# --- 2) HARD GATE: verify the signature against the committed public key ---
echo "== release-linux: verifying the signature against RELEASE_PUBLIC_KEY_B64 =="
PYTHONPATH="$ROOT/src" python3 - "$DIST/$APPIMAGE" "$DIST/$APPIMAGE.sig" <<'PY'
import base64, sys
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from finbreak.services.update_key import RELEASE_PUBLIC_KEY_B64

pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(RELEASE_PUBLIC_KEY_B64))
artifact, sig = sys.argv[1], sys.argv[2]
try:
    with open(artifact, "rb") as a, open(sig, "rb") as s:
        pub.verify(s.read(), a.read())
except InvalidSignature:
    sys.exit("release-linux: SIGNATURE VERIFICATION FAILED — refusing to publish")
print("release-linux: signature verified against the committed public key")
PY

# --- 3) release notes from the CHANGELOG section --------------------------
NOTES="$(mktemp)"
trap 'rm -f "$NOTES"' EXIT
awk -v ver="$VERSION" '
    $0 ~ ("^## \\[" ver "\\]") { grab = 1; next }
    grab && /^## \[/           { exit }
    grab                       { print }
' CHANGELOG.md > "$NOTES"
[ -s "$NOTES" ] || echo "Release $VERSION." > "$NOTES"

# --- 4) SHA256SUMS manifest: clean → fetch → verify → merge → sign → verify ---
# (§ 3.3). Symmetric with release-windows.sh so re-running either script in any
# order re-derives the union of the published lines and never regresses the
# manifest to a single platform.
echo "== release-linux: building the signed SHA256SUMS manifest =="

# Step 1 — start clean (INV-4): a stale SHA256SUMS from a PREVIOUS version must
# not leak phantom basenames into this release's merge.
rm -f "$DIST/SHA256SUMS" "$DIST/SHA256SUMS.sig"

# Step 2 — fetch the current manifest, guided by the release and FAILING CLOSED
# on ambiguity. release-not-found is the legitimate first-publish case (→ start
# fresh); ANY other gh failure (network/API flake on view OR download) must
# abort, never be read as "no prior manifest" — else the --clobber upload below
# would REGRESS a complete manifest back to a single platform.
VIEW_ERR="$(mktemp)"
VIEW_ASSETS="$(mktemp)"
trap 'rm -f "$NOTES" "$VIEW_ERR" "$VIEW_ASSETS"' EXIT
if gh release view "$TAG" --json assets --jq '.assets[].name' >"$VIEW_ASSETS" 2>"$VIEW_ERR"; then
    if grep -qx SHA256SUMS "$VIEW_ASSETS"; then
        echo "== release-linux: fetching the published SHA256SUMS to merge into =="
        gh release download "$TAG" -p SHA256SUMS -p SHA256SUMS.sig -D "$DIST" || {
            echo "release-linux: could not download the published SHA256SUMS — aborting (won't regress the manifest to one platform)" >&2; exit 1; }
        # Step 3 — VERIFY the fetched manifest against the committed key BEFORE
        # trusting its carried line (the anti-laundering gate). Refuse on a
        # missing .sig or a signature mismatch: present-but-unverifiable is
        # tampering, not a fresh start. Without this the re-sign in step 5 would
        # launder a tampered carried line into a freshly-valid signature.
        [ -f "$DIST/SHA256SUMS.sig" ] || { echo "release-linux: published SHA256SUMS has no .sig — refusing to merge an unverifiable manifest" >&2; exit 1; }
        echo "== release-linux: verifying the fetched SHA256SUMS against RELEASE_PUBLIC_KEY_B64 =="
        PYTHONPATH="$ROOT/src" python3 - "$DIST/SHA256SUMS" "$DIST/SHA256SUMS.sig" <<'PY'
import base64, sys
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from finbreak.services.update_key import RELEASE_PUBLIC_KEY_B64

pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(RELEASE_PUBLIC_KEY_B64))
manifest, sig = sys.argv[1], sys.argv[2]
try:
    with open(manifest, "rb") as m, open(sig, "rb") as s:
        pub.verify(s.read(), m.read())
except InvalidSignature:
    sys.exit("release-linux: FETCHED SHA256SUMS FAILED VERIFICATION — refusing to merge (won't launder a tampered manifest)")
print("release-linux: fetched SHA256SUMS verified against the committed public key")
PY
    else
        # The release exists and lists no manifest. That is a fresh start only
        # when nothing says one was ever published (full audit 2026-09-27 row 42).
        scripts/_manifest-may-start-fresh.sh "$VIEW_ASSETS" '*.exe'
        echo "== release-linux: release $TAG has no SHA256SUMS yet — starting a fresh one =="
    fi
elif grep -qi "release not found" "$VIEW_ERR"; then
    echo "== release-linux: no existing release $TAG — starting a fresh SHA256SUMS =="
else
    echo "release-linux: 'gh release view' failed (not a release-not-found) — aborting rather than risk regressing SHA256SUMS:" >&2
    cat "$VIEW_ERR" >&2
    exit 1
fi

# Step 4 — merge this phase's line (the AppImage): the helper keeps the fetched
# other-platform line and adds/replaces only the AppImage basename (§ 3.2).
echo "== release-linux: adding the AppImage to SHA256SUMS =="
scripts/gen-checksums.sh "$DIST/SHA256SUMS" "$DIST/$APPIMAGE"

# Step 5 — sign the FINAL merged bytes (never reuse a fetched sig; INV-3).
echo "== release-linux: signing SHA256SUMS with the release key =="
python3 scripts/sign-release.py "$DIST/SHA256SUMS"
[ -f "$DIST/SHA256SUMS.sig" ] || { echo "release-linux: SHA256SUMS.sig was not produced — signing failed?" >&2; exit 1; }

# Step 6 — HARD GATE: verify the re-signed SHA256SUMS.sig against the committed
# key before publishing, exactly as the binary is gated above. A Kind: security
# item must not publish a signature its own committed key rejects.
echo "== release-linux: verifying SHA256SUMS.sig against RELEASE_PUBLIC_KEY_B64 =="
PYTHONPATH="$ROOT/src" python3 - "$DIST/SHA256SUMS" "$DIST/SHA256SUMS.sig" <<'PY'
import base64, sys
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from finbreak.services.update_key import RELEASE_PUBLIC_KEY_B64

pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(RELEASE_PUBLIC_KEY_B64))
manifest, sig = sys.argv[1], sys.argv[2]
try:
    with open(manifest, "rb") as m, open(sig, "rb") as s:
        pub.verify(s.read(), m.read())
except InvalidSignature:
    sys.exit("release-linux: SHA256SUMS SIGNATURE VERIFICATION FAILED — refusing to publish")
print("release-linux: SHA256SUMS signature verified against the committed public key")
PY

# --- 7) publish (non-prerelease so /releases/latest resolves) -------------
# Step 7 — the manifest, its sig, and the linux SBOM ride the SAME asset list as
# the AppImage; --clobber replaces any prior manifest with this merged, re-signed one.
# The upload's exit status is CAPTURED rather than left to `set -e`. --clobber
# deletes each existing asset before replacing it, so a failure part-way down the
# list leaves the release SHORT, not unchanged — which is exactly the state the
# read-back gate below exists to report. Dying here skipped that gate on the one
# failure it was written for: measured on 0.1.21, a 503 mid-list left the release
# carrying SHA256SUMS.sig without SHA256SUMS (FIBR-0327).
UPLOAD_RC=0
if gh release view "$TAG" >/dev/null 2>"$VIEW_ERR"; then
    echo "== release-linux: release $TAG already exists — uploading AppImage assets (clobber) =="
    gh release upload "$TAG" "$DIST/$APPIMAGE" "$DIST/$APPIMAGE.sig" \
        "$DIST/SHA256SUMS" "$DIST/SHA256SUMS.sig" "$DIST/finbreak-$VERSION-linux.cdx.json" --clobber ||
        UPLOAD_RC=$?
elif ! grep -qi "release not found" "$VIEW_ERR"; then
    # Any other failure says nothing about whether the release exists, so
    # creating one is a guess (FIBR-0508).
    echo "release-linux: 'gh release view' failed (not a release-not-found) — nothing was published; re-run:" >&2
    cat "$VIEW_ERR" >&2
    exit 1
else
    echo "== release-linux: creating release $TAG =="
    gh release create "$TAG" "$DIST/$APPIMAGE" "$DIST/$APPIMAGE.sig" \
        "$DIST/SHA256SUMS" "$DIST/SHA256SUMS.sig" "$DIST/finbreak-$VERSION-linux.cdx.json" \
        --target "$HEAD_SHA" --title "finbreak $TAG" --notes-file "$NOTES" --latest ||
        UPLOAD_RC=$?
fi
if [ "$UPLOAD_RC" -ne 0 ]; then
    echo "release-linux: the publish step exited $UPLOAD_RC — running the read-back gate anyway to report what is actually on the release" >&2
fi

# Step 7a — HARD GATE: read the published asset list back (FIBR-0275, INV-8).
# v0.1.20 published with ZERO assets and nothing noticed for ten days, while
# README § Install and the in-app updater both resolve to the release page.
# This cannot be a pre-flight: the assets do not exist until the tag does.
#
# The expected total is FIVE — this phase's OWN count (the AppImage, its .sig,
# SHA256SUMS, its .sig, the linux SBOM). release-windows.sh completes the
# release to eight and checks for eight. A flat 8 here would fail every
# release before the Windows half had ever run.
echo "== release-linux: reading the published asset list back from $TAG =="

ASSET_NAMES=""
READBACK_OK=0
for attempt in 1 2 3; do
    if ASSET_NAMES="$(gh release view "$TAG" --json assets -q '.assets[].name' | sort)"; then
        READBACK_OK=1
        break
    fi
    echo "release-linux: asset read-back attempt $attempt failed — retrying in 5s" >&2
    sleep 5
done

# A read-back that never completed is NOT the same finding as an incomplete
# release, and saying so matters: the transient 503s this API hands out would
# otherwise cry wolf on a release that is perfectly fine.
if [ "$READBACK_OK" -ne 1 ]; then
    echo "release-linux: could not read $TAG's assets back after 3 attempts. The release may well be complete — check with 'gh release view $TAG --json assets' before assuming otherwise." >&2
    exit 1
fi

if [ -n "$ASSET_NAMES" ]; then
    mapfile -t PUBLISHED <<< "$ASSET_NAMES"
else
    PUBLISHED=()
fi
ASSET_COUNT=${#PUBLISHED[@]}

# Check 1 — this phase's five assets are all present. This is what v0.1.20
# needed and did not have.
#
# A SUBSET assertion, not `-ne 5`. FIBR-0096 § 3.3 makes the two phases
# symmetric so that either script is safe to re-run in any order, and the
# SHA256SUMS half honours that by merging rather than clobbering. An equality
# check does not: after the Windows phase the release carries eight assets, so
# a repair re-run of THIS script uploads correctly and then exits 1 with
# "carries 8 asset(s), expected 5" — a successful run reported as a failure,
# which is the hazard guarded against 60 lines below. Naming the five we are
# responsible for still catches the zero-asset case v0.1.20 shipped.
MISSING=()
for want in "$APPIMAGE" "$APPIMAGE.sig" SHA256SUMS SHA256SUMS.sig "finbreak-$VERSION-linux.cdx.json"; do
    printf '%s\n' "${PUBLISHED[@]}" | grep -qxF -- "$want" || MISSING+=("$want")
done
if [ ${#MISSING[@]} -ne 0 ]; then
    {
        printf 'release-linux: PUBLISH INCOMPLETE — %s is missing %d of this phase'"'"'s 5 asset(s):\n' \
            "$TAG" "${#MISSING[@]}"
        printf '  %s\n' "${MISSING[@]}"
        printf 'Published now: %s\n' "${ASSET_NAMES:-<none>}"
    } >&2
    exit 1
fi

# Check 2 — every .sig has the artifact it signs. This is the v0.1.21 shape: a
# 503 part-way down the final --clobber upload, which DELETES each asset
# before replacing it, left SHA256SUMS.sig without SHA256SUMS and .exe.sig
# without the .exe — a signed release whose signed manifest was gone. The
# count alone accepts that, so this is not redundant with check 1.
#
# (Do not spell the publish command out in these comments. INV-4 and INV-8
# both scrape this file for that literal, and a mention in a comment reads to
# them as a real publish — which is how this guard first broke both.)
for name in "${PUBLISHED[@]}"; do
    case "$name" in
    *.sig)
        subject="${name%.sig}"
        if ! printf '%s\n' "${PUBLISHED[@]}" | grep -Fxq -- "$subject"; then
            echo "release-linux: PUBLISH INCOMPLETE — $name is published but $subject, the artifact it signs, is not" >&2
            exit 1
        fi
        ;;
    esac
done

# Check 2b — every file the signed manifest lists is on the release (INV-13).
if ! scripts/_manifest-names-published.sh "$DIST/SHA256SUMS" <(printf '%s\n' "${PUBLISHED[@]}"); then
    echo "release-linux: PUBLISH INCOMPLETE — SHA256SUMS on $TAG lists a file the release does not carry (above)" >&2
    exit 1
fi

# Check 3 — the AppImage carries the exact name the in-app updater greps for
# (AppImageInstaller.asset_suffix() in src/finbreak/services/update_installer.py).
# A correctly built, correctly signed AppImage under any other name is
# invisible to every installed copy's updater — the trap .claude/bump.json
# warns about in prose with "no automated guard". This is that guard.
if ! printf '%s\n' "${PUBLISHED[@]}" | grep -q -- '-x86_64.AppImage$'; then
    echo "release-linux: PUBLISH INCOMPLETE — no asset matches the updater's AppImage suffix -x86_64.AppImage" >&2
    exit 1
fi

echo "== release-linux: asset read-back OK — $ASSET_COUNT/5 assets, every .sig has its subject =="

# The gate passing means the NAMES are all there; it cannot tell whether a failed
# upload left stale bytes behind an existing name. So an errored upload still
# exits non-zero, and says which of the two questions it is answering.
if [ "$UPLOAD_RC" -ne 0 ]; then
    echo "release-linux: PUBLISH SUSPECT — every expected asset name is present, but the publish step exited $UPLOAD_RC. Verify the asset bytes before announcing $TAG." >&2
    exit 1
fi

# Step 8 — bring the tag home. The publish step above creates the ref on the
# REMOTE only (nothing in this script tags locally), so without this the local
# clone has no $TAG: `git rev-parse $TAG` and a re-run from `git checkout $TAG`
# fail on a tag that demonstrably exists on GitHub. Non-fatal: the release is
# already published, so a fetch hiccup must not exit non-zero and read as a
# failed release.
if git fetch --tags --quiet origin 2>/dev/null && SHA="$(git rev-parse "$TAG^{commit}" 2>/dev/null)"; then
    echo "== release-linux: fetched $TAG locally — commit $SHA =="
else
    echo "== release-linux: WARNING — could not fetch $TAG locally; run 'git fetch --tags origin' ==" >&2
fi

echo "== release-linux: DONE — $TAG published with the Linux AppImage + .sig =="
echo "   Next: run scripts/release-windows.sh to build, sign, and attach the Windows .exe."
