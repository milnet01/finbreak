"""FIBR-0155 — OBS native RPM/deb packaging.

Enforces tests/features/obs_packaging/spec.md. Two families, no real OBS build:

  * source/recipe scrape (INV-1/2/3/4/6/7) — read packaging/obs/* + app.py and
    assert the FIBR-0155 structure + substrings, mirroring
    tests/features/release_integrity/test_release_integrity.py and
    tests/features/windows_build/test_windows_build.py.
  * runtime assertion (INV-5, INV-8) — the distro-launch updater-inert gate and
    the console entry-point resolve.

No network, no real OBS build, no financial data.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from conftest import posix_only

pytestmark = [pytest.mark.features, posix_only]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_OBS = _REPO_ROOT / "packaging" / "obs"
_SPEC = _OBS / "finbreak.spec"
_SERVICE = _OBS / "_service"
_VENDOR_SCRIPT = _OBS / "vendor-wheels.sh"
_RPMLINTRC = _OBS / "finbreak-rpmlintrc"
_LAUNCHER = _OBS / "finbreak.sh"
_DEB = _OBS / "debian"
_DEB_CONTROL = _DEB / "control"
_DEB_RULES = _DEB / "rules"
_DEB_CHANGELOG = _DEB / "changelog"
_DEB_SOURCE_FORMAT = _DEB / "source" / "format"
_DEB_SOURCE_OPTIONS = _DEB / "source" / "options"
_DSC = _OBS / "finbreak.dsc"
_OBS_SUBMIT = _OBS / "obs-submit.sh"
_APP_PY = _REPO_ROOT / "src" / "finbreak" / "app.py"
_PYPROJECT = _REPO_ROOT / "pyproject.toml"

APP_ID = "io.github.milnet01.finbreak"
_DESKTOP = _OBS / f"{APP_ID}.desktop"
_METAINFO = _OBS / f"{APP_ID}.metainfo.xml"

# The security-critical native stack (§ 3.2) that stays BUNDLED — a distro
# Requires:/Depends: on any of these would contradict the bundling decision.
_BUNDLED_STACK_BLOCKLIST = (
    "sqlcipher",
    "qpdf",
    "pdfium",
    "pypdfium",
    "pyside",
    "pikepdf",
    "python3-pyside6",
    "python3-pikepdf",
    "python3-sqlcipher",
    "python3-pdfplumber",
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _read(path: Path) -> str:
    assert path.is_file(), f"missing packaging asset: {path.relative_to(_REPO_ROOT)}"
    return path.read_text(encoding="utf-8")


def _desktop_entries(text: str) -> dict[str, str]:
    """Parse a .desktop [Desktop Entry] group into key→value."""
    out: dict[str, str] = {}
    in_group = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            in_group = line == "[Desktop Entry]"
            continue
        if in_group and "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    return out


def _control_field(control: str, field: str) -> str:
    """A deb control field's full value, joining RFC5322-style folded continuation
    lines (a Depends: can span several indented lines)."""
    lines = control.splitlines()
    out: list[str] = []
    capturing = False
    for line in lines:
        if line.startswith(f"{field}:"):
            out.append(line[len(field) + 1 :])
            capturing = True
        elif capturing and line[:1] in (" ", "\t"):
            out.append(line)
        elif capturing:
            break
    return " ".join(out)


def _app_call_arg(func: str) -> str:
    """Extract the single string literal passed to ``func(...)`` in app.py — e.g.
    ``setApplicationName("finbreak")`` → ``finbreak``."""
    text = _APP_PY.read_text(encoding="utf-8")
    m = re.search(rf'{re.escape(func)}\(\s*["\']([^"\']+)["\']', text)
    assert m, f"could not find {func}(...) call in app.py"
    return m.group(1)


def _version() -> str:
    text = (_REPO_ROOT / "src" / "finbreak" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__ = "([0-9]+\.[0-9]+\.[0-9]+)"', text)
    assert m, "could not read __version__"
    return m.group(1)


def _pkg_names(field_value: str) -> set[str]:
    """A Depends:/Build-Depends: field value -> the set of bare package names,
    with version constraints ("(= 13)"), "|" alternates, and trailing "#"
    comments stripped. Used to compare two copies of the same field (e.g.
    finbreak.dsc vs debian/control) as SETS rather than as literal text, so
    the comparison survives reformatting and only fails when the two actually
    name different packages."""
    names: set[str] = set()
    for raw in field_value.split(","):
        raw = raw.split("#", 1)[0].strip()
        if not raw:
            continue
        for alt in raw.split("|"):
            m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9+.-]*)", alt)
            if m:
                names.add(m.group(1))
    return names


def _requires_lines(spec_text: str) -> list[str]:
    """The `Requires:` runtime-dep lines (NOT BuildRequires:)."""
    return [
        ln.strip() for ln in spec_text.splitlines() if re.match(r"\s*Requires:", ln)
    ]


# --------------------------------------------------------------------------- #
# INV-1 — frozen payload; minimal runtime deps; no distro-shared security stack
# --------------------------------------------------------------------------- #
def test_INV1_frozen_payload_minimal_runtime_deps() -> None:
    spec = _read(_SPEC)
    control = _read(_DEB_CONTROL)

    # (a) both %if branches for the two RPM families.
    assert "%if 0%{?suse_version}" in spec
    assert "%if 0%{?fedora}" in spec

    # (b) the runtime Requires: set is the host-left libGL/libEGL pair only — the
    # rest of the stack travels in-bundle. Assert GL + EGL are required...
    req_blob = "\n".join(_requires_lines(spec)).lower()
    assert "libgl" in req_blob, "runtime Requires: must name libGL"
    assert "libegl" in req_blob, "runtime Requires: must name libEGL"

    control_depends = _control_field(control, "Depends").lower()
    assert "libgl1" in control_depends and "libegl1" in control_depends

    # (c) ...and NO bundled-stack package appears in either runtime dep set.
    for name in _BUNDLED_STACK_BLOCKLIST:
        assert name.lower() not in req_blob, f"{name} must not be in .spec Requires:"
        assert name.lower() not in control_depends, (
            f"{name} must not be in debian/control Depends:"
        )


# --------------------------------------------------------------------------- #
# INV-2 — installed launcher works + self-tests against the staged buildroot
# --------------------------------------------------------------------------- #
def test_INV2_launcher_and_buildroot_selftest() -> None:
    spec = _read(_SPEC)
    rules = _read(_DEB_RULES)
    launcher = _read(_LAUNCHER)

    # The /usr/bin/finbreak wrapper exec's the frozen entry with "$@" passthrough.
    assert "/usr/lib/finbreak/finbreak" in launcher
    assert '"$@"' in launcher
    assert launcher.lstrip().startswith("#!")

    for name, text in (("finbreak.spec", spec), ("debian/rules", rules)):
        # (a) the self-test runs against the STAGED buildroot path, never a bare
        # `finbreak` on $PATH (the package isn't installed at build/%check time).
        assert "lib/finbreak/finbreak --self-test" in text, (
            f"{name}: self-test must invoke the staged buildroot freeze"
        )
        # (b) headless build roots require the offscreen platform.
        assert "QT_QPA_PLATFORM=offscreen" in text, (
            f"{name}: self-test must set QT_QPA_PLATFORM=offscreen"
        )


# --------------------------------------------------------------------------- #
# INV-3 — identity matches on BOTH Wayland and X11
# --------------------------------------------------------------------------- #
def test_INV3_identity_wayland_and_x11() -> None:
    entries = _desktop_entries(_read(_DESKTOP))
    metainfo = _read(_METAINFO)

    # .desktop basename IS the app-id (file exists — _read asserts it).
    assert _DESKTOP.name == f"{APP_ID}.desktop"
    assert entries.get("Icon") == APP_ID
    assert entries.get("Exec") == "finbreak"
    assert entries.get("Type") == "Application"
    assert entries.get("Name"), "a mandatory non-empty Name= is required"

    # metainfo identity fields.
    assert f"<id>{APP_ID}</id>" in metainfo
    assert f'<launchable type="desktop-id">{APP_ID}.desktop</launchable>' in metainfo

    # X11: StartupWMClass equals app.py's applicationName arg VERBATIM.
    app_name = _app_call_arg("setApplicationName")
    assert entries.get("StartupWMClass") == app_name, (
        "StartupWMClass must equal setApplicationName arg verbatim (X11 WM_CLASS)"
    )

    # Wayland: setDesktopFileName arg equals the .desktop basename (the app-id).
    desktop_file_name = _app_call_arg("setDesktopFileName")
    assert desktop_file_name == APP_ID, (
        "setDesktopFileName arg must equal the reverse-DNS .desktop basename "
        "(Wayland app_id)"
    )


# --------------------------------------------------------------------------- #
# INV-4 — metainfo validates (skip-if-absent; manual / pre-submit)
# --------------------------------------------------------------------------- #
def test_INV4_metainfo_validates() -> None:
    validator = shutil.which("appstreamcli")
    if validator is None:
        pytest.skip("appstreamcli not installed (manual / pre-OBS-submit check)")
    result = subprocess.run(
        [validator, "validate", "--no-net", str(_METAINFO)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --------------------------------------------------------------------------- #
# INV-5 — self-updater inert in a distro launch ($APPIMAGE unset)
# --------------------------------------------------------------------------- #
def test_INV5_updater_inert_without_appimage(monkeypatch: pytest.MonkeyPatch) -> None:
    from finbreak.services import update_installer

    monkeypatch.delenv("APPIMAGE", raising=False)
    monkeypatch.setattr(update_installer.sys, "platform", "linux")
    # sys.frozen absent (running from source) — the Windows branch never fires.
    monkeypatch.delattr(update_installer.sys, "frozen", raising=False)

    assert update_installer.detect_installer() is None
    assert update_installer.is_update_supported() is False


# --------------------------------------------------------------------------- #
# INV-6 — version single-source (metainfo AND deb changelog)
# --------------------------------------------------------------------------- #
def test_INV6_version_single_source() -> None:
    version = _version()
    spec = _read(_SPEC)
    metainfo = _read(_METAINFO)
    changelog = _read(_DEB_CHANGELOG)

    # (a) the .spec Version: is the service placeholder, not a hard-coded semver.
    m = re.search(r"^\s*Version:\s*(\S+)", spec, re.MULTILINE)
    assert m, ".spec must carry a Version: tag"
    assert not re.fullmatch(r"\d+\.\d+\.\d+", m.group(1)), (
        f".spec Version: must be the OBS set_version placeholder, not {m.group(1)!r}"
    )

    # (b) the newest metainfo <release version> equals __version__.
    releases = re.findall(r'<release[^>]*\bversion="([0-9.]+)"', metainfo)
    assert releases, "metainfo must carry at least one <release version=...>"
    assert releases[0] == version, (
        f"newest metainfo <release> {releases[0]!r} != __version__ {version!r}"
    )

    # (c) the top debian/changelog stanza equals __version__.
    first = changelog.splitlines()[0]
    m = re.match(r"finbreak \(([0-9][^)]*)\)", first)
    assert m, f"debian/changelog first line malformed: {first!r}"
    assert m.group(1) == version, (
        f"debian/changelog stanza {m.group(1)!r} != __version__ {version!r}"
    )


# --------------------------------------------------------------------------- #
# INV-7 — offline build (vendored wheels, no network in the build phase)
# --------------------------------------------------------------------------- #
def test_INV7_offline_build() -> None:
    spec = _read(_SPEC)
    rules = _read(_DEB_RULES)
    service = _read(_SERVICE)

    for name, text in (("finbreak.spec", spec), ("debian/rules", rules)):
        installs = [
            ln for ln in text.splitlines() if re.search(r"\bpip\b.*\binstall\b", ln)
        ]
        assert installs, f"{name}: expected a build-phase pip install"
        for ln in installs:
            assert "--no-index" in ln, (
                f"{name}: build-phase pip install must be offline (--no-index): {ln!r}"
            )
        assert "--find-links" in text and "vendor" in text, (
            f"{name}: must install from the vendored wheel dir"
        )

    # The offline wheel closure is vendored by packaging/obs/vendor-wheels.sh —
    # a real script, NOT an XML comment in _service, because shell flags contain
    # "--" which is illegal inside an XML comment and aborts `osc service`.
    vendor_script = _read(_VENDOR_SCRIPT)
    assert "pip" in vendor_script and (
        "download" in vendor_script or "wheel" in vendor_script
    ), "vendor-wheels.sh must build the offline wheel closure via pip download/wheel"
    assert "vendor.tar.gz" in vendor_script, (
        "vendor-wheels.sh must produce vendor.tar.gz (the offline Source1)"
    )

    # _service pulls the tagged source (obs_scm), injects the version
    # (set_version), and references the vendored closure.
    assert "obs_scm" in service or "tar_scm" in service, (
        "_service must fetch the tagged source via obs_scm"
    )
    assert "set_version" in service, (
        "_service must inject the version from the tag via set_version"
    )
    assert "vendor" in service, "_service must reference the vendored wheel closure"


# --------------------------------------------------------------------------- #
# INV-8 — console entry point declared (this spec's INV-8)
# --------------------------------------------------------------------------- #
def test_INV8_console_entry_point() -> None:
    with _PYPROJECT.open("rb") as fh:
        meta = tomllib.load(fh)
    scripts = meta.get("project", {}).get("scripts", {})
    assert scripts.get("finbreak") == "finbreak.__main__:main", (
        "pyproject [project.scripts] must map finbreak -> finbreak.__main__:main"
    )

    from finbreak.__main__ import main

    assert callable(main)


# --------------------------------------------------------------------------- #
# INV-9 — deb source recipe (.dsc): un-excludes the Debian/Ubuntu OBS targets
# --------------------------------------------------------------------------- #
def test_INV9_deb_source_recipe() -> None:
    """FIBR-0158. Without a `.dsc` at the OBS package root, OBS marks every
    Debian/Ubuntu repository "excluded" and no .deb is ever attempted — this is
    the file whose mere presence turns the build on. Every assertion here
    compares the .dsc against its sibling file (debian/source/format,
    debian/control, obs-submit.sh) rather than against a hard-coded value, so a
    defect that returns via either side of the pair is still caught."""
    dsc = _read(_DSC)
    fmt_file = _read(_DEB_SOURCE_FORMAT)
    control = _read(_DEB_CONTROL)
    submit = _read(_OBS_SUBMIT)

    # (a) Format: lockstep. debtransform GENERATES debian/source/format from the
    # .dsc's Format: at submit time — if the checked-in files disagree, the
    # committed debian/source/format describes a source format the build does
    # not actually produce.
    m = re.search(r"^Format:\s*(.+)$", dsc, re.MULTILINE)
    assert m, "finbreak.dsc must carry a Format: tag"
    dsc_format = m.group(1).strip()
    assert dsc_format == fmt_file.strip(), (
        f"finbreak.dsc Format: {dsc_format!r} != debian/source/format "
        f"{fmt_file.strip()!r} — debtransform derives the latter from the "
        "former at submit time, so a mismatch means the file committed to git "
        "lies about the source format the build will actually use"
    )

    # (b) Version: is the OBS set_version placeholder, exactly like finbreak.spec
    # (INV-6) — set_version stamps the real version at submit time.
    m = re.search(r"^Version:\s*(\S+)", dsc, re.MULTILINE)
    assert m, "finbreak.dsc must carry a Version: tag"
    dsc_version = m.group(1)
    assert not re.fullmatch(r"\d+\.\d+\.\d+", dsc_version), (
        f"finbreak.dsc Version: must be the OBS set_version placeholder, not a "
        f"hard-coded semver like {dsc_version!r} — a hard-coded value is never "
        "restamped, so every future deb release would carry today's version"
    )

    # (c) DEBTRANSFORM-FILES-TAR: must name BOTH debian.tar.gz and vendor.tar.gz.
    # debtransform reads a debian/ recipe ONLY in the form debian.tar.gz — never
    # a bare directory — so dropping that name leaves OBS with no deb recipe at
    # all. vendor.tar.gz is the ONLY route the offline wheel closure reaches the
    # deb build tree at vendor/, where debian/rules' --find-links vendor/ looks
    # (deb builds have no RPM-style Source1); dropping that name silently
    # removes the vendored wheels from the build.
    m = re.search(r"^DEBTRANSFORM-FILES-TAR:\s*(.+)$", dsc, re.MULTILINE)
    assert m, "finbreak.dsc must carry a DEBTRANSFORM-FILES-TAR: tag"
    tar_names = m.group(1).split()
    assert "debian.tar.gz" in tar_names, (
        "finbreak.dsc DEBTRANSFORM-FILES-TAR: must name debian.tar.gz — "
        "debtransform reads a debian/ recipe only in this archive form, never a "
        f"bare directory; without it OBS builds with no deb recipe: {tar_names!r}"
    )
    assert "vendor.tar.gz" in tar_names, (
        "finbreak.dsc DEBTRANSFORM-FILES-TAR: must name vendor.tar.gz — this is "
        "the only route the offline wheel closure reaches vendor/ in the deb "
        "build tree; without it debian/rules' --find-links vendor/ finds "
        f"nothing and the build fails or reaches out to the network: {tar_names!r}"
    )

    # (d) Build-Depends: must agree with debian/control's, as SETS of package
    # names — OBS resolves deb build dependencies from the .dsc alone (it cannot
    # see inside debian.tar.gz), so a name present in one but not the other is a
    # dependency the real build either lacks at resolve time or never needed.
    dsc_deps = _pkg_names(_control_field(dsc, "Build-Depends"))
    control_deps = _pkg_names(_control_field(control, "Build-Depends"))
    assert dsc_deps, "finbreak.dsc Build-Depends: must be non-empty"
    assert dsc_deps == control_deps, (
        "finbreak.dsc Build-Depends: must match debian/control's Build-Depends: "
        "as sets of package names — OBS resolves deb build dependencies from "
        "the .dsc alone and cannot see inside debian.tar.gz, so a build "
        f"resolved from the .dsc would differ from what debian/control asks "
        f"for; only in .dsc: {sorted(dsc_deps - control_deps)}, only in "
        f"debian/control: {sorted(control_deps - dsc_deps)}"
    )

    # (e) obs-submit.sh must ship the recipe as a debian.tar.gz ARCHIVE, never a
    # bare debian/ directory — `osc add debian` stores a directory as
    # debian.obscpio, a form debtransform cannot read at all, so a package
    # carrying it silently has no working deb recipe (part (c) above depends on
    # this actually happening, not just being declared). That the archive is
    # produced, with debian/ at its top, is proven by running the script:
    # test_FIBR0462_debian_tar_holds_only_tracked_files.
    lines = submit.splitlines()
    osc_add_line = None
    for i, ln in enumerate(lines):
        if ln.strip().startswith("osc") and " add " in ln:
            # a shell line ending in "\" continues onto the next line(s) — the
            # osc add invocation here wraps, so join them before tokenising.
            joined = [ln]
            j = i
            while joined[-1].rstrip().endswith("\\"):
                j += 1
                joined.append(lines[j])
            osc_add_line = " ".join(part.rstrip("\\").strip() for part in joined)
            break
    assert osc_add_line is not None, "obs-submit.sh must osc add the recipe files"
    add_tokens = osc_add_line.split()
    assert "debian.tar.gz" in add_tokens, (
        f"obs-submit.sh's osc add line must stage debian.tar.gz: {osc_add_line!r}"
    )
    assert "debian" not in add_tokens, (
        "obs-submit.sh's osc add line must never stage a bare 'debian' "
        "directory — `osc add debian` stores it as debian.obscpio, a form "
        "debtransform cannot read, silently leaving the package with no "
        f"working deb recipe: {osc_add_line!r}"
    )

    # (f) debian/source/options must keep vendor/ out of the source-package
    # diff. dpkg-buildpackage rebuilds the source package before building the
    # binary, and 3.0 (quilt) aborts on vendor/ — present in the build tree via
    # (c), absent from the .orig tarball, and unrepresentable as a patch because
    # the wheels are binary. Measured 2026-08-31 against dpkg-source in
    # debian:13-slim: include-binaries alone still aborted with "unexpected
    # upstream changes"; extend-diff-ignore exits 0. Deleting this file turns
    # every deb target red again while nothing else in the recipe looks wrong.
    options = _read(_DEB_SOURCE_OPTIONS)
    ignore = [
        ln
        for ln in options.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    assert any("extend-diff-ignore" in ln and "vendor/" in ln for ln in ignore), (
        "debian/source/options must carry an extend-diff-ignore covering "
        "vendor/ — without it dpkg-source aborts the deb build with "
        "'unexpected upstream changes', because the vendored wheels sit "
        "outside debian/ and cannot be represented as a quilt patch.\n"
        f"  expected: a line matching extend-diff-ignore ... vendor/\n"
        f"  actual:   {ignore!r}"
    )


# --------------------------------------------------------------------------- #
# rpmlint filter — the bundled foreign tree under /usr/lib/finbreak trips checks
# that assume a native, system-linked distro package; openSUSE aborts the build
# on the accumulated badness without a filter file (FIBR-0155 §5).
# --------------------------------------------------------------------------- #
def test_FIBR0206_metainfo_screenshot_urls_use_the_hosted_path_shape() -> None:
    """Pin the screenshot URL shape the download site actually serves.

    INV-4 above runs `appstreamcli validate --no-net`, and `--no-net` is exactly
    what let this rot: without the network the validator never fetches an
    `<image>`, so all six URLs can 404 while the gate stays green. They did, for
    months — the metainfo guessed `/img/finbreak/<name>.png` from the in-repo
    basenames, while the site serves `/assets/img/shots/finbreak-<name>.png`
    (FIBR-0206). A store listing whose screenshots 404 renders with none, and
    Flathub's own appstream check fails on it.

    This test stays offline on purpose — reachability needs a network the gate
    must not depend on. It pins the *shape* verified live on 2026-08-07, which
    is what a careless re-edit would break. A genuine site-layout change should
    fail here and be re-verified against the live URLs, not silenced.
    """
    metainfo = _read(_METAINFO)
    urls = re.findall(r"<image[^>]*>([^<]+)</image>", metainfo)
    assert len(urls) == 6, f"expected the six curated screenshots, got {len(urls)}"

    pattern = re.compile(
        r"^https://antsprojectshub\.co\.za/assets/img/shots/finbreak-[a-z]+\.png$"
    )
    bad = [u for u in urls if not pattern.match(u)]
    assert not bad, (
        "screenshot URLs must use the site's hosted path shape "
        "(/assets/img/shots/ + a finbreak- basename prefix); these do not: "
        f"{bad}"
    )


def test_rpmlintrc_filters_bundled_tree_noise() -> None:
    rc = _read(_RPMLINTRC)
    assert "addFilter" in rc, "rpmlintrc must use addFilter() entries"
    # missing-hash-section on the bundled Qt .so's is the dominant badness; the
    # others are the recurring bundled-wheel noise. All must be filtered or the
    # openSUSE build aborts (badness far exceeds the threshold).
    for check in (
        "missing-hash-section",
        "devel-file-in-non-devel-package",
        "unstripped-binary-or-object",
    ):
        assert check in rc, f"rpmlintrc must filter {check} for the bundled payload"


def _rules_recipes(text: str) -> dict[str, list[str]]:
    """Split a Makefile into {target: [recipe lines]}, tabs stripped."""
    bodies: dict[str, list[str]] = {}
    cur: list[str] = []
    name: str | None = None
    for line in text.splitlines():
        if line.startswith("\t"):
            if name:
                cur.append(line[1:])
        else:
            if name and cur:
                bodies[name] = cur
            cur = []
            m = re.match(r"^([A-Za-z0-9_%.-]+):", line)
            name = m.group(1) if m else None
    if name and cur:
        bodies[name] = cur
    return bodies


def _logical_commands(lines: list[str]) -> list[str]:
    """Join backslash continuations — make hands ONE shell invocation per
    non-continued recipe line, and that split is the whole point of this
    helper: checking a recipe body as a single script hides the defect."""
    out: list[str] = []
    buf: list[str] = []
    for ln in lines:
        buf.append(ln)
        if not ln.rstrip().endswith("\\"):
            out.append("\n".join(buf))
            buf = []
    if buf:
        out.append("\n".join(buf))
    return out


def test_INV10_deb_rules_commands_are_valid_shell() -> None:
    """FIBR-0158. Every command in debian/rules must parse as shell, checked the
    way make actually runs it: one invocation per non-continued line.

    The defect this locks: a comment placed after a line ending in `&& \\` is
    spliced onto that line, leaving the `&&` with nothing but a comment after
    it, and dash aborts with "end of file unexpected". Nothing in the local gate
    reads debian/rules — shellcheck does not take a Makefile — so the first
    reader was an OBS build root, three minutes per attempt.

    Checking the recipe as ONE script does NOT catch it: `&&` followed by a
    comment and then a further line is valid in a single script, and only
    make's per-line split makes it a truncated command. Measured 2026-08-31 —
    the first version of this check passed against the live defect.
    """
    bodies = _rules_recipes(_read(_DEB_RULES))
    assert bodies, "debian/rules must define at least one recipe"

    failures = []
    for target, lines in bodies.items():
        for cmd in _logical_commands(lines):
            probe = (
                cmd.replace("$(CURDIR)", "/tmp/curdir")
                .replace("$@", "target")
                .replace("$$", "$")
            )
            proc = subprocess.run(
                ["sh", "-n"], input=probe, text=True, capture_output=True
            )
            if proc.returncode != 0:
                failures.append(
                    f"{target}: {proc.stderr.strip()}\n"
                    f"      first line: {cmd.splitlines()[0][:80]}"
                )

    assert not failures, (
        "debian/rules contains a command that is not valid shell, so the deb "
        "build dies in the OBS build root with no local warning at all.\n"
        "  expected: every logical command parses under `sh -n`\n"
        "  actual:\n    " + "\n    ".join(failures)
    )


# --------------------------------------------------------------------------- #
# Full audit 2026-09-27 row 47 — the OBS source is the release tag, not `main`.
# --------------------------------------------------------------------------- #
def test_obs_builds_the_release_tag_not_main() -> None:
    """`revision` was `main`, while the version came from the latest tag: a
    package labelled 0.1.23 carried every unreleased commit on main. The
    revision is now the tag for __version__, and the bump recipe moves it."""
    import json

    from finbreak import __version__

    revision = re.search(
        r'<param name="revision">([^<]+)</param>', _SERVICE.read_text(encoding="utf-8")
    )
    assert revision is not None
    assert revision.group(1) == f"v{__version__}", (
        f"_service builds {revision.group(1)!r}, not the release v{__version__}"
    )

    bump = json.loads(
        (_REPO_ROOT / ".claude" / "bump.json").read_text(encoding="utf-8")
    )
    patterns = {f["path"]: f["pattern"] for f in bump["files"]}
    assert patterns.get("packaging/obs/_service") == (
        '<param name="revision">v{OLD}</param>'
    ), "the bump recipe must move the OBS revision with the version"
    assert "packaging/obs/_service" in bump["post_check"], (
        "the lockstep check must catch an OBS revision left behind"
    )


# --------------------------------------------------------------------------- #
# FIBR-0400 — obs-submit.sh and obs-status.sh, EXECUTED with a stub `osc`.
# --------------------------------------------------------------------------- #
_OSC_STUB = """#!/bin/sh
# Drop the -A <api> pair, log the rest.
shift 2
echo "$*" >> "$OSC_LOG"
case "$1" in
  checkout) mkdir -p "$2/$3/.osc" ;;
  add) [ -z "${OSC_FAIL_ADD:-}" ] || { echo "osc: add failed" >&2; exit 1; } ;;
  results)
    # A --format query reads one row's details: OBS's reason it cannot build.
    case " $* " in
      *" --format "*)
        [ -z "${OSC_FAIL_DETAILS:-}" ] || { echo "osc: details unreachable"; exit 1; }
        echo "${OSC_DETAILS:-None}"; exit 0 ;;
    esac
    # The first $OSC_FAIL_RESULTS calls fail, as a dropped connection would.
    n=$(cat "$OSC_LOG.results" 2>/dev/null || echo 0); n=$((n + 1))
    echo "$n" > "$OSC_LOG.results"
    if [ "$n" -le "${OSC_FAIL_RESULTS:-0}" ]; then
      echo "osc: results unreachable" >&2; exit 1
    fi
    # The first $OSC_STALE_POLLS calls show $OSC_STALE, the previous source's
    # results as OBS can still report them straight after a commit.
    if [ "$n" -le "${OSC_STALE_POLLS:-0}" ]; then
      cat "$OSC_STALE"
    else
      cat "$OSC_RESULTS"
    fi
    # osc hides an excluded repo unless asked to show it.
    case " $* " in
      *" --show-excluded "*) [ -z "${OSC_EXCLUDED:-}" ] || cat "$OSC_EXCLUDED" ;;
    esac ;;
  api)
    [ -z "${OSC_FAIL_API:-}" ] || { echo "osc: api unreachable" >&2; exit 1; }
    case "$2" in
      */_jobhistory*)
        echo "<jobhist package=\\"finbreak\\" srcmd5=\\"${OSC_BUILT_MD5:-new}\\"/>" ;;
      *) echo "<directory name=\\"finbreak\\" srcmd5=\\"${OSC_SOURCE_MD5:-new}\\">" ;;
    esac ;;
  buildlog) echo "log tail" ;;
  ls)
    [ -z "${OSC_FAIL_LS:-}" ] || { echo "osc: ls unreachable" >&2; exit 1; }
    [ -z "${OSC_LS:-}" ] || cat "$OSC_LS" ;;
esac
exit 0
"""


def _osc_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    import os

    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    (stubs / "osc").write_text(_OSC_STUB)
    (stubs / "osc").chmod(0o755)
    if "OSC_LS" not in extra:
        extra["OSC_LS"] = _obs_listing(tmp_path, _release_tarball())
    return {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "OSC_LOG": str(tmp_path / "osc.log"),
        **extra,
    }


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _tagged_repo(tmp_path: Path) -> Path:
    """A throwaway repo holding the real recipes, committed and tagged with the
    release `_service` builds, plus a stub vendor-wheels.sh that records a run.
    The bundle is left newer than pyproject.toml, so a submit reuses it."""
    import os
    import time

    root = tmp_path / "repo"
    shutil.copytree(_OBS, root / "packaging" / "obs")
    shutil.copy(_PYPROJECT, root / "pyproject.toml")
    (root / "src" / "finbreak").mkdir(parents=True)
    (root / "src" / "finbreak" / "__init__.py").write_text('__version__ = "1.2.3"\n')
    (root / "packaging" / "obs" / "vendor-wheels.sh").write_text(
        'echo vendored >> "$OSC_LOG"; : > vendor.tar.gz\n'
    )
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "release")
    tag = re.search(
        r'<param name="revision">([^<]+)</param>', _SERVICE.read_text(encoding="utf-8")
    )
    assert tag is not None
    _git(root, "tag", tag.group(1))
    vendor = root / "vendor.tar.gz"
    vendor.write_bytes(b"")
    later = time.time() + 60
    os.utime(vendor, (later, later))
    return root


def _submit(root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    # obs_scm fetches the tag from GitHub; here the repo itself stands in.
    return subprocess.run(
        ["sh", str(root / "packaging" / "obs" / "obs-submit.sh")],
        env={"OBS_SCM_URL": str(root), **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _osc_calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "osc.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_FIBR0400_a_failed_osc_add_stops_the_submit(tmp_path):
    """osc add/addremove errors were sent to /dev/null behind `|| true`, so a
    commit could go up without the new source tarball."""
    root = _tagged_repo(tmp_path)
    env = _osc_env(tmp_path, OSC_FAIL_ADD="1", OBS_WORKDIR=str(tmp_path / "co"))

    result = _submit(root, env)

    calls = _osc_calls(tmp_path)
    assert any(c.startswith("add") for c in calls), calls  # reached the add
    assert result.returncode != 0, result.stdout
    assert not any(c.startswith("commit") for c in calls), calls


# --------------------------------------------------------------------------- #
# FIBR-0385 — one submission, one moment: the recipes and the wheel bundle
# must match the release tag the source is taken from.
# --------------------------------------------------------------------------- #
def _obs_listing(tmp_path: Path, *tarballs: str) -> str:
    """A file standing in for `osc ls`: the package's files after a commit."""
    listing = tmp_path / "osc-ls.txt"
    listing.write_text("\n".join(["_service", "finbreak.spec", *tarballs]) + "\n")
    return str(listing)


def _release_tarball() -> str:
    tag = re.search(
        r'<param name="revision">v([^<]+)</param>', _SERVICE.read_text(encoding="utf-8")
    )
    assert tag is not None
    return f"finbreak-{tag.group(1)}.tar.gz"


def test_FIBR0385_a_clean_tree_at_the_tag_submits(tmp_path):
    root = _tagged_repo(tmp_path)
    env = _osc_env(
        tmp_path,
        OBS_WORKDIR=str(tmp_path / "co"),
        OSC_LS=_obs_listing(tmp_path, _release_tarball()),
    )

    result = _submit(root, env)

    calls = _osc_calls(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert any(c.startswith("commit") for c in calls), calls
    assert "vendored" not in calls, "a bundle newer than pyproject was rebuilt"


@pytest.mark.parametrize(
    "held",
    [("finbreak-1.0.2.tar.gz",), ("finbreak-1.0.2.tar.gz", "RELEASE"), ()],
    ids=["old-only", "old-and-new", "none"],
)
def test_FIBR0317_submit_fails_unless_obs_holds_the_release_source(tmp_path, held):
    """OBS sat six versions behind with green builds: the builds were green on
    the OLD source. The submit now reads the package back after its commit and
    fails unless the release tag's tarball is the one source archive OBS holds."""
    root = _tagged_repo(tmp_path)
    tarballs = [_release_tarball() if t == "RELEASE" else t for t in held]
    env = _osc_env(
        tmp_path,
        OBS_WORKDIR=str(tmp_path / "co"),
        OSC_LS=_obs_listing(tmp_path, *tarballs),
    )

    result = _submit(root, env)

    assert any(c.startswith("commit") for c in _osc_calls(tmp_path))
    assert result.returncode != 0, result.stdout
    assert _release_tarball() in result.stderr, result.stderr


@pytest.mark.parametrize(
    ("held", "ok"),
    [
        (("RELEASE", "finbreak-1.0.2.obscpio"), False),
        (("RELEASE", "finbreak-1.0.2.tar"), False),
        (("RELEASE", "finbreak-1.0.2.tar.xz"), False),
        (("RELEASE", "RELEASE.obscpio"), True),
    ],
    ids=["old-obscpio", "old-tar", "old-tar-xz", "own-obscpio"],
)
def test_FIBR0462_the_read_back_counts_every_source_archive(tmp_path, held, ok):
    """The read-back looked at .tar.gz files only, so five old .obscpio
    archives sat on OBS beside the release tarball and the check passed."""
    root = _tagged_repo(tmp_path)
    stem = _release_tarball().removesuffix(".tar.gz")
    names = [t.replace("RELEASE", stem) if "RELEASE." in t else t for t in held]
    names = [_release_tarball() if t == "RELEASE" else t for t in names]
    env = _osc_env(
        tmp_path,
        OBS_WORKDIR=str(tmp_path / "co"),
        OSC_LS=_obs_listing(tmp_path, *names),
    )

    result = _submit(root, env)

    assert (result.returncode == 0) == ok, result.stdout + result.stderr


def test_FIBR0462_old_archives_leave_the_checkout_before_the_services(tmp_path):
    """Only old .tar.gz files were removed, so `osc addremove` kept every
    earlier release's .obscpio in the package."""
    root = _tagged_repo(tmp_path)
    co = tmp_path / "co" / "home:milnet:finbreak" / "finbreak"
    (co / ".osc").mkdir(parents=True)
    old = [
        "finbreak-1.0.0.obscpio",
        "finbreak-1.0.0.tar",
        "finbreak-1.0.0.tar.gz",
        "finbreak-1.0.0.tar.xz",
    ]
    for name in old:
        (co / name).write_bytes(b"old")
    env = _osc_env(tmp_path, OBS_WORKDIR=str(tmp_path / "co"))

    result = _submit(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert [n for n in old if (co / n).exists()] == []


def test_FIBR0462_debian_tar_holds_only_tracked_files(tmp_path):
    """debian.tar.gz was packed from the working tree, so a gitignored file
    under debian/ shipped although the drift check never looked at it."""
    import tarfile

    root = _tagged_repo(tmp_path)
    (root / ".gitignore").write_text("*.ignored\n")
    (root / "packaging" / "obs" / "debian" / "notes.ignored").write_text("x\n")
    env = _osc_env(tmp_path, OBS_WORKDIR=str(tmp_path / "co"))

    result = _submit(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    archive = tmp_path / "co" / "home:milnet:finbreak" / "finbreak" / "debian.tar.gz"
    with tarfile.open(archive) as tar:
        members = {m.name.rstrip("/"): m for m in tar.getmembers()}
    assert "debian/notes.ignored" not in members
    assert all(n == "debian" or n.startswith("debian/") for n in members), members
    assert members["debian/rules"].mode & 0o111, "debian/rules lost its exec bit"


def test_FIBR0462_a_failed_listing_is_not_reported_as_empty(tmp_path):
    """`osc ls | grep || true` turned an osc failure into "(no source
    archive)", which sends the reader looking at the wrong thing."""
    root = _tagged_repo(tmp_path)
    env = _osc_env(tmp_path, OBS_WORKDIR=str(tmp_path / "co"), OSC_FAIL_LS="1")

    result = _submit(root, env)

    assert result.returncode != 0, result.stdout
    assert "ls unreachable" in result.stderr, result.stderr
    assert "(no source archive)" not in result.stderr, result.stderr


@pytest.mark.parametrize("remote", ["moved", "missing"])
def test_FIBR0462_the_remote_tag_must_be_the_local_one(tmp_path, remote):
    """The drift check read the LOCAL tag, while obs_scm fetches it from
    GitHub. A tag moved or never pushed meant OBS built something else."""
    root = _tagged_repo(tmp_path)
    tag = re.search(
        r'<param name="revision">([^<]+)</param>', _SERVICE.read_text(encoding="utf-8")
    )
    assert tag is not None
    other = tmp_path / "other"
    # A developer's own git config (hooks) must not run in the clone.
    subprocess.run(
        ["git", "clone", "-q", str(root), str(other)],
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        },
    )
    if remote == "moved":
        _git(other, "commit", "-q", "--allow-empty", "-m", "elsewhere")
        _git(other, "tag", "-f", tag.group(1))
    else:
        _git(other, "tag", "-d", tag.group(1))
    env = _osc_env(tmp_path, OBS_WORKDIR=str(tmp_path / "co"), OBS_SCM_URL=str(other))

    result = _submit(root, env)

    assert result.returncode != 0, result.stdout
    assert tag.group(1) in result.stderr, result.stderr
    assert _osc_calls(tmp_path) == [], "refused only after touching OBS"


@pytest.mark.parametrize(
    ("changed", "committed"),
    [
        ("finbreak.spec", False),
        ("finbreak.spec", True),
        ("debian/new-file", False),
    ],
    ids=["uncommitted", "after-tag", "untracked"],
)
def test_FIBR0385_a_recipe_unlike_the_tag_refuses(tmp_path, changed, committed):
    """The source came from the tag while the recipes came from the working
    tree, so an edit made since the release shipped under the release's name."""
    root = _tagged_repo(tmp_path)
    path = root / "packaging" / "obs" / changed
    path.write_text(
        (path.read_text(encoding="utf-8") if path.exists() else "") + "# after\n"
    )
    if committed:
        _git(root, "commit", "-q", "-am", "later")
    env = _osc_env(tmp_path, OBS_WORKDIR=str(tmp_path / "co"))

    result = _submit(root, env)

    assert result.returncode != 0, result.stdout
    assert Path(changed).name in result.stderr, result.stderr
    assert _osc_calls(tmp_path) == [], "refused only after touching OBS"


def test_FIBR0385_a_missing_release_tag_refuses(tmp_path):
    """With no tag to compare against, `git diff` fails inside a command
    substitution that still succeeds — so the drift check would pass empty."""
    root = _tagged_repo(tmp_path)
    tag = re.search(
        r'<param name="revision">([^<]+)</param>', _SERVICE.read_text(encoding="utf-8")
    )
    assert tag is not None
    _git(root, "tag", "-d", tag.group(1))
    env = _osc_env(tmp_path, OBS_WORKDIR=str(tmp_path / "co"))

    result = _submit(root, env)

    assert result.returncode != 0, result.stdout
    assert "not a tag" in result.stderr, result.stderr
    assert _osc_calls(tmp_path) == []


@pytest.mark.parametrize("newer", ["pyproject.toml", "packaging/obs/vendor-wheels.sh"])
def test_FIBR0385_a_bundle_older_than_its_inputs_is_rebuilt(tmp_path, newer):
    """REVENDOR defaulted off, so a bundle built from an older pyproject.toml
    shipped with a newer source whose pins it did not satisfy."""
    import os

    root = _tagged_repo(tmp_path)
    base = (root / "vendor.tar.gz").stat().st_mtime  # newer than both inputs
    os.utime(root / newer, (base + 60, base + 60))  # only this one moves past it
    env = _osc_env(tmp_path, OBS_WORKDIR=str(tmp_path / "co"))

    result = _submit(root, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "vendored" in _osc_calls(tmp_path)


@pytest.mark.parametrize(
    ("rows", "expect_rc", "expect_text"),
    [
        ("repo x86_64 finbreak succeeded\n", 0, ""),
        ("repo x86_64 finbreak failed\n", 1, "failed"),
        ("repo x86_64 finbreak building\n", 1, "timed out"),
        # FIBR-0317: OBS stars a result left over from the previous source while
        # the rebuild is queued. The status stopped polling on it at once.
        ("repo x86_64 finbreak succeeded*\n", 1, "timed out"),
        # FIBR-0463: a lock or a delete is not a finished build.
        ("repo x86_64 finbreak locked\n", 1, "timed out"),
        ("repo x86_64 finbreak deleting\n", 1, "timed out"),
    ],
    ids=["succeeded", "failed", "timeout", "outdated", "locked", "deleting"],
)
def test_FIBR0400_obs_status_exit_reflects_the_builds(
    tmp_path, rows, expect_rc, expect_text
):
    """obs-status.sh exited 0 on a failed build and when its polls ran out."""
    result = _status(tmp_path, rows)

    assert (result.returncode != 0) == bool(expect_rc), result.stdout
    assert expect_text in (result.stdout + result.stderr)


@pytest.mark.parametrize("final", ["succeeded", "failed"])
def test_FIBR0463_a_result_built_from_the_old_source_is_not_final(tmp_path, final):
    """Straight after a commit OBS can still show the last source's results
    without the `*` that marks them stale. The status must wait for a build of
    the source just committed, not take the old one as the answer."""
    result = _status(
        tmp_path,
        f"repo x86_64 finbreak {final}\n",
        OSC_SOURCE_MD5="new",
        OSC_BUILT_MD5="old",
    )

    assert result.returncode != 0, result.stdout
    assert "timed out" in result.stderr, result.stderr


@pytest.mark.parametrize("stale", ["unresolvable", "broken", "excluded"])
def test_FIBR0464_a_stale_unbuildable_row_is_not_taken_as_final(tmp_path, stale):
    """An unresolvable or broken row has no build job to date it, so straight
    after a commit the previous source's state was taken as the answer, and
    the resubmit meant to fix it reported failure at once."""
    old = tmp_path / "stale.txt"
    old.write_text(f"repo x86_64 finbreak {stale}\n")
    result = _status(
        tmp_path,
        "repo x86_64 finbreak succeeded\n",
        OSC_STALE=str(old),
        OSC_STALE_POLLS="2",  # the first poll and the final read, as it was
        SETTLE_POLLS="3",
        MAX_POLLS="5",
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("state", ["unresolvable", "broken"])
def test_FIBR0464_a_current_unbuildable_row_still_fails(tmp_path, state):
    """The wait must end: a row that stays unbuildable is a failure, with its
    reason shown, not a timeout."""
    result = _status(tmp_path, f"repo x86_64 finbreak {state}\n", MAX_POLLS="10")

    assert result.returncode != 0, result.stdout
    assert f"repo ({state})" in result.stdout, result.stdout
    assert "timed out" not in result.stderr, result.stderr


@pytest.mark.parametrize("state", ["unresolvable", "broken", "excluded"])
def test_FIBR0466_an_unbuildable_row_shows_why(tmp_path, state):
    """A row that never built has no build log, so osc printed its own "no
    log" error where the reason belonged. OBS keeps the reason in the row's
    details, and the status must show it."""
    rows = "repo x86_64 finbreak succeeded\n"
    extra = {"OSC_DETAILS": "nothing provides python3-foo"}
    if state == "excluded":
        excluded = tmp_path / "excluded.txt"
        excluded.write_text("Debian_13 x86_64 finbreak excluded\n")
        extra["OSC_EXCLUDED"] = str(excluded)
    else:
        rows = f"repo x86_64 finbreak {state}\n"
    result = _status(tmp_path, rows, MAX_POLLS="10", **extra)

    assert result.returncode != 0, result.stdout
    assert "nothing provides python3-foo" in result.stdout, result.stdout


def test_FIBR0466_an_unreadable_reason_still_reports_the_failure(tmp_path):
    """Under `set -e` a failed details read would end the script before it
    said a build failed."""
    result = _status(
        tmp_path,
        "repo x86_64 finbreak unresolvable\n",
        MAX_POLLS="10",
        OSC_FAIL_DETAILS="1",
    )

    assert result.returncode != 0, result.stdout
    assert "could not read the reason" in result.stdout, result.stdout
    assert "at least one build failed" in result.stderr, result.stderr


def test_FIBR0466_a_failed_build_still_shows_its_log(tmp_path):
    """A build that ran and failed has a log, and its tail is the reason."""
    result = _status(tmp_path, "repo x86_64 finbreak failed\n", MAX_POLLS="10")

    assert result.returncode != 0, result.stdout
    assert "log tail" in result.stdout, result.stdout


@pytest.mark.parametrize("state", ["unresolvable*", "blocked*", "scheduled"])
def test_FIBR0466_a_row_that_never_built_shows_why_on_a_timeout(tmp_path, state):
    """osc stars a row that is not current, and always stars a blocked one. A
    row still waiting when the polls ran out fell through to the build log,
    which it does not have, instead of showing OBS's reason."""
    result = _status(
        tmp_path,
        f"repo x86_64 finbreak {state}\n",
        OSC_DETAILS="waiting for 2 compliant workers",
    )

    assert "timed out" in result.stderr, result.stderr
    assert "waiting for 2 compliant workers" in result.stdout, result.stdout
    assert "log tail" not in result.stdout, result.stdout


def test_FIBR0466_a_row_with_no_reason_says_so(tmp_path):
    """osc prints the word None for a row that carries no details, which reads
    as if None were the reason."""
    result = _status(tmp_path, "repo x86_64 finbreak broken\n", MAX_POLLS="10")

    assert result.returncode != 0, result.stdout
    assert "None" not in result.stdout, result.stdout
    assert "OBS gave no reason" in result.stdout, result.stdout


@pytest.mark.parametrize("knob", ["SETTLE_POLLS", "MAX_POLLS", "POLL_SECS"])
def test_FIBR0464_a_count_that_is_not_a_whole_number_is_refused(tmp_path, knob):
    """`[ "$i" -lt 3s ]` fails inside an `elif` without tripping `set -e`, so a
    mistyped SETTLE_POLLS silently switched the settle period off."""
    result = _status(tmp_path, "repo x86_64 finbreak succeeded\n", **{knob: "3s"})

    assert result.returncode != 0, result.stdout
    assert f"{knob} must be a whole number" in result.stderr, result.stderr


def test_FIBR0463_an_excluded_repo_is_a_failure(tmp_path):
    """osc hides an excluded repo by default, so a target that stopped
    building at all (no .dsc: every deb repo excluded) read as green."""
    excluded = tmp_path / "excluded.txt"
    excluded.write_text("Debian_13 x86_64 finbreak excluded\n")
    result = _status(
        tmp_path, "repo x86_64 finbreak succeeded\n", OSC_EXCLUDED=str(excluded)
    )

    assert result.returncode != 0, result.stdout
    assert "Debian_13 (excluded)" in result.stdout, result.stdout


def test_FIBR0463_no_polls_is_a_timeout_not_a_crash(tmp_path):
    """With MAX_POLLS=0 the loop never ran, `pending` was never set, and
    `set -u` stopped the script with an unbound-variable error."""
    result = _status(tmp_path, "repo x86_64 finbreak succeeded\n", MAX_POLLS="0")

    assert result.returncode != 0, result.stdout
    assert "timed out" in result.stderr, result.stderr


def test_FIBR0463_a_failing_poll_says_why(tmp_path):
    """Each poll sent osc's error to /dev/null, so a run that could not reach
    OBS timed out without saying why."""
    result = _status(tmp_path, "repo x86_64 finbreak succeeded\n", OSC_FAIL_RESULTS="2")

    assert result.returncode != 0, result.stdout
    assert "results unreachable" in result.stdout + result.stderr


def test_FIBR0463_an_unreadable_source_stops_the_status(tmp_path):
    """Without the committed source's checksum there is nothing to match the
    builds against, so the status cannot call any of them current."""
    result = _status(tmp_path, "repo x86_64 finbreak succeeded\n", OSC_FAIL_API="1")

    assert result.returncode != 0, result.stdout
    assert "api unreachable" in result.stderr, result.stderr


def _status(
    tmp_path: Path, rows: str, **extra: str
) -> subprocess.CompletedProcess[str]:
    results = tmp_path / "results.txt"
    results.write_text(rows)
    env = _osc_env(
        tmp_path,
        OSC_RESULTS=str(results),
        **{"POLL_SECS": "0", "MAX_POLLS": "2", **extra},
    )
    return subprocess.run(
        ["sh", str(_OBS / "obs-status.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


# --------------------------------------------------------------------------- #
# INV-11 — the libxkbcommon pair comes from the host, never half from the payload
# --------------------------------------------------------------------------- #
def _spec_branch(spec: str, macro: str) -> str:
    """Every ``%if 0%{?<macro>}`` block's body in the spec, joined."""
    bodies = re.findall(rf"%if 0%\{{\?{macro}\}}\n(.*?)%endif", spec, re.S)
    assert bodies, f"no %if 0%{{?{macro}}} branch"
    return "\n".join(bodies)


def test_INV11_host_supplies_both_libxkbcommon_halves() -> None:
    """FIBR-0346: the recipes bundled libxkbcommon and left libxkbcommon-x11 to
    the host — the split pair FIBR-0208 measured segfaulting. Both halves must
    be runtime deps, and neither may stay in the payload."""
    spec = _read(_SPEC)
    rules = _read(_DEB_RULES)
    control = _read(_DEB_CONTROL)

    runtime = {
        "suse": _requires_lines(_spec_branch(spec, "suse_version")),
        "fedora": _requires_lines(_spec_branch(spec, "fedora")),
    }
    assert any("libxkbcommon0" in ln for ln in runtime["suse"]), runtime
    assert any("libxkbcommon-x11-0" in ln for ln in runtime["suse"]), runtime
    assert any(ln.split()[-1] == "libxkbcommon" for ln in runtime["fedora"]), runtime
    assert any("libxkbcommon-x11" in ln for ln in runtime["fedora"]), runtime

    depends = _pkg_names(_control_field(control, "Depends"))
    assert {"libxkbcommon0", "libxkbcommon-x11-0"} <= depends, depends

    # The payload drops whatever copy PyInstaller collected, BEFORE the staged
    # self-test runs, so that test proves the frozen app runs on the host's.
    for name, text, selftest in (
        ("finbreak.spec", spec, "--self-test"),
        ("debian/rules", rules, "--self-test"),
    ):
        drop = re.search(r"-name 'libxkbcommon\*\.so\*' -delete", text)
        assert drop, f"{name} does not remove the bundled libxkbcommon"
        assert drop.start() < text.index(selftest), f"{name}: removed after self-test"


# --------------------------------------------------------------------------- #
# INV-12 — no install scriptlet runs a bare macro the target may not define
# --------------------------------------------------------------------------- #
_SCRIPTLETS = ("pre", "post", "preun", "postun", "pretrans", "posttrans")
_SECTION = re.compile(
    r"^%(?:pre|post|preun|postun|pretrans|posttrans|prep|build|install|check|"
    r"files|changelog|description|package|triggerin|triggerun|filetriggerin)\b"
)
_CONDITIONAL = re.compile(r"^%(?:if|ifarch|ifnarch|ifos|ifnos|elif|else|endif)\b")


def _bare_macro_lines(spec: str) -> list[str]:
    """Each scriptlet line that is a bare ``%name`` call.

    A macro the target's rpm does not define is copied into the scriptlet
    unexpanded, and /bin/sh reads ``%name`` as a job spec: "fg: no job
    control", exit 1, and dnf reports the install as failed. ``%{?name}``
    expands to nothing when undefined, so it is safe; conditionals are rpm's.
    """
    found: list[str] = []
    current: str | None = None
    for line in spec.splitlines():
        if _SECTION.match(line):
            current = line.split()[0][1:]
            continue
        if current not in _SCRIPTLETS:
            continue
        stripped = line.strip()
        if not stripped.startswith("%") or _CONDITIONAL.match(stripped):
            continue
        if stripped.startswith("%{?"):
            continue
        found.append(f"%{current}: {stripped}")
    return found


def test_INV12_scriptlets_call_no_bare_macros() -> None:
    """FIBR-0443: %post/%postun called %icon_theme_cache_post and
    %desktop_database_post. Fedora 44 defines neither, so the built scriptlet
    held the literal text and `dnf install` ended "Transaction failed", although
    the package installed and ran. Current Fedora and openSUSE refresh the icon
    cache and desktop database through file triggers, so no scriptlet is owed.
    """
    # Precondition: the checker sees a bare macro inside a scriptlet, and
    # ignores the safe forms, so an empty result below is not a parse miss.
    sample = (
        "%post\n%if 0%{?fedora}\n%{?ok_macro}\n%bad_macro\n%endif\n%files\n%doc x\n"
    )
    assert _bare_macro_lines(sample) == ["%post: %bad_macro"]

    assert _bare_macro_lines(_read(_SPEC)) == []
