#!/usr/bin/env bash
# FIBR-0003 — bundling smoke-test: prove the three NATIVE stacks (Qt via
# PySide6, the SQLCipher library, and qpdf behind pikepdf) freeze into a
# portable Linux artifact and run with NO Python installed.
#
# Builds a PyInstaller --onedir AND an AppImage of `python -m finbreak
# --self-test` inside a python:3.12-slim-bookworm container (glibc ~2.36, so the
# floor is bounded to the container's, not the bleeding-edge build host), then
# launches each
# inside a Python-free debian:13-slim container with a scrubbed, offline
# environment and asserts FINBREAK_SELFTEST_OK. Exits 0 only if BOTH pass.
#
# This is the opt-in build stage FIBR-0001 promised ci-local.sh would gain; it
# is NOT part of the everyday fast gate. See docs/specs/FIBR-0003.md.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIST="$ROOT/dist"
CACHE="$DIST/.build-cache"
# python:3.12-slim-bookworm, pinned by digest to match ci.yml (FIBR-0345;
# harness INV-6). podman refuses tag+digest together, so the tag lives here.
BUILD_IMAGE="docker.io/library/python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
# debian:13-slim, pinned the same way (FIBR-0560).
TEST_IMAGE="docker.io/library/debian@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979"
CLEANROOM_IMAGE="localhost/finbreak-cleanroom:13"
SENTINEL="FINBREAK_SELFTEST_OK"
CONTAINER_PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# --- mode: self-test smoke (default) vs the real signed release (FIBR-0054) --
# `--release` freezes the SAME GUI entry (python -m finbreak — the frozen binary
# already contains the full app; --self-test is only a runtime arg) but names it
# finbreak-<version>-x86_64.AppImage with real desktop metadata + the app icon,
# and signs it after the clean-room proof (INV-14/INV-15, Deliverable 5). The
# smoke path is byte-for-byte unchanged when --release is absent.
MODE="smoke"
if [ "${1:-}" = "--release" ]; then
    MODE="release"
fi

# Release mode's switch in the container: a VERSION the caller exports must not
# turn a smoke run into a release build.
VERSION=""
if [ "$MODE" = "release" ]; then
    VERSION="$("$ROOT/scripts/_read-version.sh")"
    FREEZE_NAME="finbreak-$VERSION"
    APPIMAGE="finbreak-$VERSION-x86_64.AppImage"
    export APP_DISPLAY_NAME="finbreak"
    # The launcher's identity (FIBR-0188). APP_ID is the .desktop BASENAME, which
    # a Wayland compositor matches against the window's app_id — and app.py sets
    # that app_id to this exact string via setDesktopFileName(). APP_WM_CLASS is
    # the X11 equivalent, which Qt's xcb backend derives from applicationName()
    # ("finbreak", not the versioned binary name). Both mirror the RPM/deb
    # launcher at packaging/obs/io.github.milnet01.finbreak.desktop.
    export APP_ID="io.github.milnet01.finbreak"
    export APP_WM_CLASS="finbreak"
    export APP_TERMINAL="false"
    export APP_CATEGORIES="Office;Finance;Utility;"
    export APP_ICON_SRC="/src/src/finbreak/ui/icons/app.png"
    echo "== build-release: version=$VERSION artifact=$APPIMAGE =="
else
    FREEZE_NAME="finbreak-selftest"
    APPIMAGE="finbreak-selftest-x86_64.AppImage"
fi

# --- pick a container runtime (podman preferred; docker fallback) -----------
if command -v podman >/dev/null 2>&1; then
    RUNNER=podman
elif command -v docker >/dev/null 2>&1; then
    RUNNER=docker
else
    echo "build-smoke: no container runtime (podman/docker) on PATH" >&2
    exit 1
fi
echo "== build-smoke: runner=$RUNNER =="

mkdir -p "$DIST" "$CACHE"
# A signature left by an earlier build of the same name would no longer match the
# rebuilt AppImage, and an unsigned rebuild would still list it as an artifact.
rm -f "$DIST/$APPIMAGE.sig"

# --- 1) build both artifacts inside the python:3.12-slim-bookworm container -
# The build phase needs network (pip + appimagetool fetch); only the run phase
# (step 2) is offline.
echo "== build-smoke: freezing in $BUILD_IMAGE (this takes a few minutes) =="
# The container gets a copy of the TRACKED files, never the working tree: it
# has network access and runs third-party code, and the tree's gitignored files
# include the signing key and .corpus-numbers. The copy is also what the freeze
# bundles, so no ignored file can reach the AppImage (FIBR-0495).
mkdir -p "$ROOT/build"
# A killed run cannot remove its copy. A build takes minutes, so one a day old
# is taken for abandoned.
find "$ROOT/build" -maxdepth 1 -type d -name 'smoke-src.*' -mmin +1440 -exec rm -rf {} +
SRC_EXPORT="$(mktemp -d "$ROOT/build/smoke-src.XXXXXX")"
trap 'rm -rf "$SRC_EXPORT"' EXIT
bash "$ROOT/scripts/_export-tracked-tree.sh" "$ROOT" "$SRC_EXPORT"
# mktemp makes the folder 0700, which a container root mapped to another user
# (docker's userns-remap) cannot read. It holds tracked files only.
chmod -R a+rX "$SRC_EXPORT"
# label=disable: this host labels bind mounts (container-selinux present) so a
# plain :ro mount is unreadable inside the container; disabling per-container
# labeling fixes the read without relabelling the host tree. No-op under Docker.
"$RUNNER" run --rm \
    --security-opt label=disable \
    -v "$SRC_EXPORT":/src:ro \
    -v "$DIST":/out \
    -v "$CACHE":/cache \
    -e "FREEZE_NAME=$FREEZE_NAME" \
    -e "APPIMAGE=$APPIMAGE" \
    -e "APP_DISPLAY_NAME=${APP_DISPLAY_NAME:-}" \
    -e "APP_ID=${APP_ID:-}" \
    -e "APP_WM_CLASS=${APP_WM_CLASS:-}" \
    -e "APP_TERMINAL=${APP_TERMINAL:-}" \
    -e "APP_CATEGORIES=${APP_CATEGORIES:-}" \
    -e "APP_ICON_SRC=${APP_ICON_SRC:-}" \
    -e "VERSION=${VERSION:-}" \
    "$BUILD_IMAGE" bash /src/scripts/_build-smoke-in-container.sh

[ -x "$DIST/$FREEZE_NAME/$FREEZE_NAME" ] || { echo "build-smoke: onedir not produced" >&2; exit 1; }
[ -f "$DIST/$APPIMAGE" ] || { echo "build-smoke: AppImage not produced" >&2; exit 1; }

# --- prepare the clean-room image -------------------------------------------
# A minimal, Python-free target with the UNIVERSAL desktop baseline
# (libGL/libEGL + libxkbcommon). Everything app-specific — CPython, Qt's
# glib/freetype/fontconfig/harfbuzz, SQLCipher, qpdf — travels INSIDE the
# bundle; these are the libs PyInstaller (and every AppImage) leaves to the
# host, so having them here represents a real GUI-capable machine rather than a
# bare container (FIBR-0003 INV-3).
#
# libGL/libEGL are here because they are driver-tied. libxkbcommon is here for a
# different reason and joined on 2026-09-21 with FIBR-0208's fix: it must agree
# with the HOST's keyboard data and with the host's libxkbcommon-x11, which is
# its other half and which nothing bundles. The freeze therefore stops bundling
# it (_build-smoke-in-container.sh carries the full reasoning) and the host
# supplies both halves as a matched pair. Without it here the clean-room's
# --self-test cannot load QtGui, so this line is what keeps that proof honest.
echo "== build-smoke: preparing clean-room image ($TEST_IMAGE + desktop baseline) =="
# Output is kept and shown only on failure; discarding it left a failed build
# with nothing to read (FIBR-0399).
if ! CLEANROOM_BUILD_OUT="$(printf 'FROM %s\nRUN apt-get update && apt-get install -y --no-install-recommends libgl1 libegl1 libxkbcommon0 && rm -rf /var/lib/apt/lists/*\n' \
    "$TEST_IMAGE" | "$RUNNER" build -t "$CLEANROOM_IMAGE" -f - "$DIST" 2>&1)"; then
    printf '%s\n' "$CLEANROOM_BUILD_OUT" >&2
    echo "build-smoke: building the clean-room image failed (output above)" >&2
    exit 1
fi

# --- 2) clean-room: run each artifact in a Python-free, offline container ----
# Absence of an exact SENTINEL stdout line == failure (catches a loader crash
# that dies before printing anything).
run_clean_room() {
    local label="$1"
    shift
    echo "== build-smoke: clean-room [$label] in $CLEANROOM_IMAGE =="
    local out
    # No host env is inherited by `run` (the container env starts clean), so we
    # simply set the few vars the launch needs. --network=none keeps it offline.
    if ! out="$("$RUNNER" run --rm --network=none \
            --security-opt label=disable \
            -e "PATH=$CONTAINER_PATH" \
            -e "QT_QPA_PLATFORM=offscreen" \
            -e "APPIMAGE_EXTRACT_AND_RUN=1" \
            -v "$DIST":/artifact:ro \
            "$CLEANROOM_IMAGE" "$@" 2>&1)"; then
        printf '%s\n' "$out"
        echo "build-smoke: [$label] exited non-zero (see output above)" >&2
        return 1
    fi
    if ! grep -Fxq "$SENTINEL" <<<"$out"; then
        printf '%s\n' "$out"
        echo "build-smoke: [$label] did not print an exact $SENTINEL line" >&2
        return 1
    fi
    echo "build-smoke: [$label] OK"
}

# The frozen binary is identical for both modes (it IS the GUI app; --self-test
# is a runtime arg), so the release AppImage proves it loads Python-free through
# the exact same sentinel check — that is the INV-15 clean-room proof for it.
run_clean_room "onedir" "/artifact/$FREEZE_NAME/$FREEZE_NAME" --self-test
run_clean_room "AppImage" "/artifact/$APPIMAGE" --self-test

echo "== build-smoke: PASS — both artifacts ran with no Python installed =="

# --- release only: sign the AppImage on the HOST (the private key never enters
# the build container; INV-14), then list what was built and name the script that
# publishes it. ----------------------------------------------------------------
if [ "$MODE" = "release" ]; then
    KEY="${FINBREAK_SIGNING_KEY:-$ROOT/release/finbreak-signing.key}"
    if [ -f "$KEY" ]; then
        echo "== build-release: signing $APPIMAGE with $KEY =="
        # Run with the project venv active so cryptography is importable.
        python3 "$ROOT/scripts/sign-release.py" --key "$KEY" "$DIST/$APPIMAGE"
    else
        echo "== build-release: NO signing key at $KEY — AppImage is UNSIGNED ==" >&2
        echo "   Restore the existing key to that path (or set FINBREAK_SIGNING_KEY)," >&2
        echo "   then re-run this, or sign manually: python scripts/sign-release.py $DIST/$APPIMAGE" >&2
        echo "   Never run scripts/gen-signing-key.py here: its public half is committed" >&2
        echo "   (update_key.RELEASE_PUBLIC_KEY_B64), and a new key signs releases every" >&2
        echo "   installed updater rejects (FIBR-0384)." >&2
    fi
    echo ""
    echo "Release artifacts in $DIST:"
    echo "    $APPIMAGE"
    [ -f "$DIST/$APPIMAGE.sig" ] && echo "    $APPIMAGE.sig"
    # The linux SBOM the container just produced (FIBR-0096). SHA256SUMS + its sig
    # are NOT listed here — release-linux.sh creates those later, after this returns.
    [ -f "$DIST/finbreak-$VERSION-linux.cdx.json" ] && echo "    finbreak-$VERSION-linux.cdx.json"
    echo ""
    # No hand-publish recipe: a release needs all eight assets, and one printed
    # here attached two (full audit 2026-09-27 row 43).
    echo "Next: scripts/release-linux.sh publishes these with SHA256SUMS. Do not publish by hand."
fi
