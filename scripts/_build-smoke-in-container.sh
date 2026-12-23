#!/usr/bin/env bash
# Runs INSIDE the build container (invoked by scripts/build-smoke.sh). Freezes
# `python -m finbreak --self-test` to a PyInstaller --onedir and wraps that same
# directory in an AppImage, proving every native stack travels: Qt (PySide6),
# SQLCipher, qpdf (pikepdf), Argon2 (argon2-cffi), and ofxparse's tree incl.
# native lxml. The image is python:3.12-slim-bookworm: it ships a
# SHARED libpython (PyInstaller needs one — manylinux's is static) and an
# older-than-host glibc (~2.36), which bounds the artifact's floor below the
# debian:13-slim test target (FIBR-0003 INV-2/INV-4).
#
# Reads FREEZE_NAME / APPIMAGE / VERSION from the environment; writes both artifacts to /out
# (a host bind-mount). /src is a read-only copy of the project's tracked files
# (FIBR-0495), so nothing gitignored is bundled; /cache persists the
# fetched appimagetool between runs.
set -euo pipefail

VENV=/tmp/benv
APPDIR=/tmp/AppDir

echo "-- installing build prerequisites + Qt runtime libs --"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
# Two groups:
#  - build tools: binutils (objdump/objcopy for PyInstaller + appimagetool),
#    file (appimagetool needs it), ca-certificates (HTTPS appimagetool fetch).
#  - Qt's system-library dependencies: PySide6 bundles Qt itself but Qt links
#    these OS libs. They must be PRESENT here so PyInstaller's dependency
#    analysis collects them INTO the bundle (ADR-0007 "collect native libs");
#    otherwise the artifact fails on a bare target. apt pulls their transitive
#    deps (libpng, libbrotlicommon, …) too, which PyInstaller then also bundles.
#
# libxkbcommon0 is DELIBERATELY ABSENT from that list, and re-adding it puts
# FIBR-0208 back. Qt's xcb platform plugin NEEDS libxkbcommon.so.0 AND
# libxkbcommon-x11.so.0; the two are one upstream project, released together,
# and are only guaranteed to work as a matched pair. This list never carried the
# -x11 half, so installing the base half bundled ONE of the pair and left the
# other to the host — every X11 launch then linked the host's current
# libxkbcommon-x11 against Debian 12's libxkbcommon. That pair segfaults inside
# libxkbcommon (coredump frame #0 at +0x1d9b8, measured on 0.1.19 and again on
# 0.1.23), and when it does not crash it logs "unrecognized keysym" down the
# host's Compose file. Leaving BOTH halves to the host keeps them matched, and
# is what AppImage's own guidance says for this library: it must agree with the
# host's xkeyboard-config data. build-smoke.sh's clean-room installs it, exactly
# as it already does for libGL/libEGL.
#
# Nothing in THIS container loads Qt — it only freezes — so nothing here needs
# the library present. ci-setup.sh installs it for the GATE, where the self-test
# really does load QtGui; that list is a different set and must keep it.
#
# The xcb utility libraries on the third line ARE collected, on purpose: Qt's
# xcb plugin links them, a bare host often lacks them, and without them the
# app cannot open an X11 window (FIBR-0430). PyInstaller leaves out only the
# core libxcb.so and libxcb-dri*, which stay the host's.
apt-get install -y -qq --no-install-recommends \
    binutils file ca-certificates \
    libglib2.0-0 libgl1 libegl1 libdbus-1-3 libx11-6 \
    libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxcb-shape0 libxcb-image0 \
    libxcb-render-util0 libxcb-util1 libxcb-render0 libxcb-xkb1 libx11-xcb1 \
    libfreetype6 libfontconfig1 libbrotli1 libharfbuzz0b >/dev/null

echo "-- provisioning the build venv from pyproject --"
# Persist pip's download cache in /cache (a host bind-mount) so re-runs reuse
# the ~250 MB PySide6 wheel instead of re-fetching it every build.
export PIP_CACHE_DIR=/cache/pip
python3 -m venv "$VENV"
# shellcheck disable=SC1091
. "$VENV/bin/activate"
python -m pip install --quiet --upgrade pip
# Install the project's REAL runtime deps, read straight from pyproject (single
# source of truth), NOT a hand-maintained list — that drift silently dropped
# argon2-cffi from the bundle after FIBR-0004 and would have dropped ofxparse
# (FIBR-0008). We read `[project].dependencies` and install exactly those
# (PySide6, sqlcipher3-wheels, pikepdf, argon2-cffi, ofxparse + its bs4/lxml/six
# tree). We do NOT `pip install /src` (the finbreak package itself): PyInstaller
# freezes the source directly via --paths /src/src, and building the sdist would
# fail writing egg-info into the read-only /src mount. PyInstaller is a build
# tool (pyproject `build` group), installed separately.
mapfile -t RUNTIME_DEPS < <(python -c "import tomllib; [print(d) for d in tomllib.load(open('/src/pyproject.toml','rb'))['project']['dependencies']]")
# VERSION is also the release-mode switch: build-smoke.sh sets it only for
# --release, so an empty one means the self-test smoke, which ships no SBOM.
if [ -n "${VERSION:-}" ]; then
    # RELEASE MODE (FIBR-0096 § 3.4) — generate a CycloneDX SBOM of the bundled
    # runtime closure. Split the combined install so the SBOM reflects the runtime
    # deps AS INSTALLED, captured BEFORE any build tool enters the venv.
    python -m pip install --quiet "${RUNTIME_DEPS[@]}"
    # This pip freeze IS the runtime closure PyInstaller then collects from — no
    # build tools, no re-resolution of the ranged/transitive versions. Honest
    # scope (§ 2 out-of-scope residuals): NOT a byte-level proof every listed
    # package landed in the bundle; installing PyInstaller after this snapshot
    # can bump a SHARED transitive (e.g. packaging) by a patch; and a plain freeze
    # also lists base tooling (pip/setuptools/wheel) PyInstaller does not bundle.
    FROZEN="$(mktemp)"
    python -m pip freeze > "$FROZEN"
    # pip-audit is NOT in the freeze venv (it's a dev-group tool the gate installs
    # on the HOST), so install the SAME pin (pyproject) into the venv now — AFTER
    # the snapshot, so it never pollutes it; it only READS the frozen file.
    python -m pip install --quiet pip-audit==2.10.1
    OUT="/out/finbreak-$VERSION-linux.cdx.json"
    # Remove any stale SBOM from a same-version re-cut first (/out is persistent —
    # build-smoke.sh only mkdir -p's it), so the guard below can't false-pass on it.
    rm -f "$OUT"
    # --no-deps audits the fully-pinned freeze AS-IS: without it `pip-audit -r`
    # RE-RESOLVES against PyPI, reintroducing the drift the freeze exists to avoid.
    # The `|| true` is deliberate: pip-audit exits NON-ZERO when it finds any
    # advisory but STILL writes the SBOM, and this runs under `set -euo pipefail` —
    # the SBOM is a TRANSPARENCY artifact, not the vuln gate (that still fails the
    # build on the host, T7). An un-tolerated call would abort the release build
    # the moment a pinned dep ages into a CVE.
    pip-audit -r "$FROZEN" --no-deps --format cyclonedx-json --output "$OUT" || true
    # Existence guard — a swallowed ADVISORY is fine, a swallowed CRASH is not: a
    # resolver/network failure writes NO file, which `|| true` would hide until the
    # § 3.5 upload of a mandatory asset. Assert the output exists now.
    [ -f "$OUT" ] || { echo "SBOM: pip-audit produced no output — a real failure, not a tolerated advisory" >&2; exit 1; }
    python -m pip install --quiet pyinstaller==6.22.3
else
    python -m pip install --quiet "${RUNTIME_DEPS[@]}" pyinstaller==6.22.3
fi

# INV-2: exactly one Qt binding must be present before freezing (PyInstaller
# 6.x refuses to collect more than one).
qt_count="$(python -m pip list --format=freeze \
    | grep -icE '^(PySide2|PySide6|PyQt5|PyQt6)==' || true)"
if [ "$qt_count" != "1" ]; then
    echo "build-smoke: expected exactly one Qt binding, found $qt_count" >&2
    exit 1
fi

echo "-- freezing --onedir --"
# The self-test imports every native stack LAZILY (inside its _check_* fn), so
# each needs help travelling into the frozen bundle. sqlcipher3/pikepdf use the
# hidden-import + collect-binaries pair; argon2-cffi (native lib in the separate
# _argon2_cffi_bindings package) and ofxparse's tree (bs4 + native lxml) use
# --collect-all to pull submodules + data + binaries wholesale. pdfplumber
# (FIBR-0009) is likewise lazily imported and its tree is native-heavy: PDFium's
# libpdfium.so ships in the SEPARATE top-level pypdfium2_raw package (a plain
# --collect-all pypdfium2 would miss the binary — the exact DoD #2 failure), and
# Pillow (PIL) + cryptography (via pdfminer.six) carry native/data payloads
# PyInstaller does not follow by import alone. Without these, the clean-room
# launch fails with ModuleNotFoundError (FIBR-0004 argon2 gap; FIBR-0008 adds
# ofxparse/lxml; FIBR-0009 adds pdfplumber's tree).
# The ui/icons/ package data (FIBR-0051 SVG toolbar glyphs + the FIBR-0037 app.png
# window icon) is data, not an import, so PyInstaller does not follow it — the
# directory-level --add-data below places the WHOLE dir at the same package-relative
# path ui/icons.py resolves via Path(__file__).parent / "icons" (the DoD #2
# non-null-pixmap self-test legs fail the bundle if the SVG glyph OR app.png don't
# travel). The Qt SVG plugins (imageformats/qsvg + iconengines/qsvgicon) that RENDER
# the SVGs are collected by PyInstaller's PySide6 hook by default; PNG decoding is
# built into Qt Gui, so app.png needs no extra plugin.
# --onedir, not --onefile (FIBR-0099): the AppImage is already a mounted
# image, so a onefile inside it unpacked its whole tree into /tmp on every
# launch. The directory replaces any earlier build's file or directory of the
# same name, which PyInstaller will not overwrite on its own.
rm -rf "/out/$FREEZE_NAME"
pyinstaller --onedir --noconfirm --name "$FREEZE_NAME" \
    --paths /src/src \
    --add-data "/src/src/finbreak/ui/icons:finbreak/ui/icons" \
    --add-data "/src/src/finbreak/data:finbreak/data" \
    --hidden-import sqlcipher3 \
    --hidden-import pikepdf \
    --hidden-import PySide6.QtWidgets \
    --collect-binaries pikepdf \
    --collect-binaries sqlcipher3 \
    --collect-all argon2 \
    --collect-all _argon2_cffi_bindings \
    --collect-all ofxparse \
    --collect-all bs4 \
    --collect-all lxml \
    --collect-all pdfplumber \
    --collect-all pdfminer \
    --collect-all pypdfium2 \
    --collect-all pypdfium2_raw \
    --collect-all PIL \
    --collect-all cryptography \
    --collect-all certifi \
    --distpath /out --workpath /tmp/build --specpath /tmp \
    /src/src/finbreak/__main__.py

echo "-- fetching appimagetool --"
# PINNED to a release tag with a checksum, not the mutable `continuous` tag.
# ci.yml states this project's own rule for exactly this hazard -- "a tag is
# mutable: whoever controls the action repo can repoint v7 and it lands in a
# finbreak build" -- and this is the tool that BUILDS the AppImage users
# download. It is worse than the `uses:` case it argues about: the cached copy
# serves every future release, so the digest is checked on every run, not only
# after a download.
#
# Digest taken from a download on 2026-08-31; upstream publishes no checksums
# file for this asset, so it attests that the bytes have not changed since,
# which is the threat here.
APPIMAGETOOL_VERSION=1.9.1
APPIMAGETOOL_SHA256=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
TOOL=/cache/appimagetool-${APPIMAGETOOL_VERSION}-x86_64.AppImage
if [ ! -x "$TOOL" ]; then
    python -c 'import urllib.request,sys; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
        "https://github.com/AppImage/appimagetool/releases/download/${APPIMAGETOOL_VERSION}/appimagetool-x86_64.AppImage" \
        "$TOOL.part"
    echo "$APPIMAGETOOL_SHA256  $TOOL.part" | sha256sum -c - >/dev/null || {
        echo "build-smoke: appimagetool CHECKSUM MISMATCH" >&2
        echo "  expected $APPIMAGETOOL_SHA256" >&2
        echo "  actual   $(sha256sum "$TOOL.part" | cut -d" " -f1)" >&2
        rm -f "$TOOL.part"; exit 1; }
    mv "$TOOL.part" "$TOOL"
    chmod +x "$TOOL"
fi
# Re-checked on EVERY use, not only after a download: the cache persists across
# releases, so a tool altered there would otherwise build every later AppImage
# (FIBR-0399). A mismatch deletes the cached copy so the next run re-downloads.
echo "$APPIMAGETOOL_SHA256  $TOOL" | sha256sum -c - >/dev/null || {
    echo "build-smoke: cached appimagetool CHECKSUM MISMATCH — deleted $TOOL; re-run to download it again" >&2
    rm -f "$TOOL"; exit 1; }

echo "-- assembling AppDir --"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/lib"
cp -a "/out/$FREEZE_NAME" "$APPDIR/usr/lib/$FREEZE_NAME"
cat > "$APPDIR/AppRun" <<EOF
#!/bin/sh
HERE="\$(dirname "\$(readlink -f "\$0")")"
exec "\$HERE/usr/lib/$FREEZE_NAME/$FREEZE_NAME" "\$@"
EOF
chmod +x "$APPDIR/AppRun"
# Desktop metadata is env-driven so the same freeze serves both the self-test
# smoke stub (defaults below) and the real release build (build-smoke.sh
# --release exports APP_DISPLAY_NAME=finbreak, APP_TERMINAL=false, a real icon).
APP_DISPLAY_NAME="${APP_DISPLAY_NAME:-finbreak-selftest}"
APP_TERMINAL="${APP_TERMINAL:-true}"
APP_CATEGORIES="${APP_CATEGORIES:-Utility;}"
# The launcher identity (FIBR-0188). The .desktop BASENAME must equal the window's
# Wayland app_id — app.py sets that with setDesktopFileName("io.github.milnet01.
# finbreak") — or the panel cannot associate the running window with its launcher
# and shows a SECOND icon. StartupWMClass is the X11 half, matched against WM_CLASS
# (derived from applicationName(), the bare "finbreak", not the versioned binary).
# Both default to $FREEZE_NAME so the self-test stub, which nobody pins to a panel, is
# unchanged; the release build exports the real values.
APP_ID="${APP_ID:-$FREEZE_NAME}"
APP_WM_CLASS="${APP_WM_CLASS:-$FREEZE_NAME}"
cat > "$APPDIR/$APP_ID.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=$APP_DISPLAY_NAME
Exec=$FREEZE_NAME
Icon=$APP_ID
StartupWMClass=$APP_WM_CLASS
Categories=$APP_CATEGORIES
Terminal=$APP_TERMINAL
EOF
# appimagetool requires an icon. A release build points APP_ICON_SRC at the real
# app.png (FIBR-0037); the smoke stub has none, so generate a placeholder square
# (Pillow is present — a pikepdf dependency).
# The icon filename must match the Icon= key above, so it follows APP_ID too.
if [ -n "${APP_ICON_SRC:-}" ] && [ -f "$APP_ICON_SRC" ]; then
    cp "$APP_ICON_SRC" "$APPDIR/$APP_ID.png"
else
    python -c 'import sys; from PIL import Image; Image.new("RGBA", (64, 64), (30, 120, 80, 255)).save(sys.argv[1])' "$APPDIR/$APP_ID.png"
fi

echo "-- building AppImage --"
# Containers lack /dev/fuse, so extract-and-run instead of mounting; skip the
# optional AppStream metadata check (no metainfo in this smoke stub).
ARCH=x86_64 "$TOOL" --appimage-extract-and-run --no-appstream "$APPDIR" "/out/$APPIMAGE"

echo "-- in-container build done --"
