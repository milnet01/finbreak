"""UpdateService — the opt-in self-updater's orchestration (FIBR-0054/FIBR-0131).

Owns the plaintext-INI opt-in / skip prefs (D4), the launch check
(``check_for_update``, INV-1/2/3/8/11), and the signature-verified download
(``download_and_verify``, INV-4/5/10). All network access is delegated to the
injected ``update_fetch`` module (the sole networked file, D9/D12); the install
hand-off is delegated to the injected ``Installer`` (D6) — an ``AppImageInstaller``
on Linux, a ``WindowsInstaller`` on a frozen Windows build. The picker matches the
active installer's ``asset_suffix()`` (FIBR-0131 D2). The version grammar (D13) is
the small, dependency-free helper below.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from PySide6.QtCore import QSettings

from finbreak import __version__
from finbreak.errors import (
    UpdateDownloadError,
    UpdateError,
    UpdateVerificationError,
)
from finbreak.services import update_fetch, update_key
from finbreak.services.update_installer import Installer

log = logging.getLogger(__name__)

# The GitHub repo the check reads (D9/D11). /releases/latest excludes prereleases.
_GITHUB_OWNER = "milnet01"
_GITHUB_REPO = "finbreak"

# Resource caps (INV-10) — an AppImage is ~tens of MB; the API JSON is small; a
# raw Ed25519 signature is 64 bytes. A stalled connection times out, not hangs.
_MAX_UPDATE_BYTES = 200 * 1024 * 1024
_MAX_API_BYTES = 1024 * 1024
# A page of 30 releases carries 30 bodies, so it needs more headroom than the
# single-release JSON (FIBR-0152) — still a hard cap, not an open door.
_MAX_RELEASES_BYTES = 4 * 1024 * 1024
_MAX_SIG_BYTES = 4096
# The release's SHA256SUMS lists one line per artifact (FIBR-0169).
_MAX_MANIFEST_BYTES = 64 * 1024
_TIMEOUT_S = 30

# The plaintext window.ini keys (D4) — non-sensitive, read before unlock.
_KEY_ENABLED = "check_for_updates"
_KEY_SKIPPED = "skipped_update_version"


@dataclass(frozen=True)
class UpdateInfo:
    """A newer, signed, non-skipped release the user may install (INV-3)."""

    version: str
    asset_url: str  # the platform binary asset (.AppImage on Linux, .exe on Windows)
    sig_url: str
    notes: str  # the release body (markdown), shown inline in the update prompt
    # The release's signed SHA256SUMS and its .sig (FIBR-0169). Required with no
    # default: an empty one is never read as "skip the manifest check".
    manifest_url: str
    manifest_sig_url: str


# --------------------------------------------------------------------------- #
# D13 — version grammar + comparison (fail-safe, dependency-free)
# --------------------------------------------------------------------------- #
def _parse_version(text: str) -> tuple[int, ...] | None:
    """Parse ``N(.N)*`` (optional leading ``v``/``V``) into an int tuple, or
    ``None`` if any segment is not a plain ASCII decimal integer (D13).

    ``segment.isdigit()`` — **not** ``int()`` — is the guard: ``int()`` quietly
    accepts ``"1_0"``, ``" 1"``, ``"+1"`` and unicode digits, all of which must
    make the parse fail so the caller treats the version as unusable (INV-3).
    """
    if text[:1] in ("v", "V"):
        text = text[1:]
    if not text:
        return None
    out: list[int] = []
    for segment in text.split("."):
        if not (segment.isascii() and segment.isdigit()):
            return None
        out.append(int(segment))
    return tuple(out)


def _version_gt(latest: tuple[int, ...], current: tuple[int, ...]) -> bool:
    """True iff *latest* is strictly greater than *current*, zero-padding the
    shorter tuple so ``(0, 1)`` and ``(0, 1, 0)`` compare **equal** (D13)."""
    width = max(len(latest), len(current))
    padded_latest = latest + (0,) * (width - len(latest))
    padded_current = current + (0,) * (width - len(current))
    return padded_latest > padded_current


# --------------------------------------------------------------------------- #
# D14 / FIBR-0131 D2 — asset-selection predicate (installer-driven suffix)
# --------------------------------------------------------------------------- #
def _select_assets(assets: list[dict[str, Any]], suffix: str) -> tuple[str, str] | None:
    """From a release's ``assets[]`` return ``(asset_url, sig_url)`` — the lone
    asset whose name ends in *suffix* (``-x86_64.AppImage`` on Linux,
    ``-x86_64.exe`` on Windows — the active installer's ``asset_suffix()``) plus the
    asset named exactly that + ``.sig`` — or ``None`` if either is absent or the
    suffix matches more than one asset (fail safe, INV-3/D14/FIBR-0131 INV-2)."""
    matches = [a for a in assets if a.get("name", "").endswith(suffix)]
    if len(matches) != 1:
        return None
    asset = matches[0]
    sig_name = asset["name"] + ".sig"
    sigs = [a for a in assets if a.get("name") == sig_name]
    if len(sigs) != 1:
        return None
    asset_url = asset.get("browser_download_url")
    sig_url = sigs[0].get("browser_download_url")
    if not asset_url or not sig_url:
        return None
    return asset_url, sig_url


def _select_manifest(assets: list[dict[str, Any]]) -> tuple[str, str] | None:
    """The release's signed ``SHA256SUMS`` and ``SHA256SUMS.sig`` URLs, or
    ``None`` unless each is present exactly once with a URL (FIBR-0169 INV-1)."""
    urls = []
    for name in ("SHA256SUMS", "SHA256SUMS.sig"):
        found = [a for a in assets if a.get("name") == name]
        if len(found) != 1 or not found[0].get("browser_download_url"):
            return None
        urls.append(found[0]["browser_download_url"])
    return urls[0], urls[1]


# A counting SHA256SUMS line: gen-checksums.sh's `<sha256>  <name>` form. Any
# other line is ignored, so a later release may add one (FIBR-0169 § 4.3).
_MANIFEST_LINE = re.compile(r"([0-9a-f]{64})  (.+)")


def _verify_manifest(
    manifest: bytes, signature: bytes, expected_name: str, data: bytes
) -> None:
    """Refuse *data* unless the release key signed *manifest* and it names
    *expected_name* on exactly one line whose hash is *data*'s (FIBR-0169
    INV-2/INV-3/INV-4). The per-file ``.sig`` binds bytes only; this binds the
    version and the platform, which the name carries."""
    try:
        update_key.public_key().verify(signature, manifest)
    except InvalidSignature as exc:
        raise UpdateVerificationError(
            "the release manifest's signature did not verify"
        ) from exc
    hashes = [
        match.group(1)
        for line in manifest.decode("utf-8", "replace").splitlines()
        if (match := _MANIFEST_LINE.fullmatch(line)) and match.group(2) == expected_name
    ]
    if len(hashes) != 1:
        raise UpdateVerificationError(
            f"the release manifest lists {expected_name} {len(hashes)} times, not once"
        )
    if hashlib.sha256(data).hexdigest() != hashes[0]:
        raise UpdateVerificationError("the update does not match the release manifest")


def _version_string(tag: str) -> str:
    """The bare version string of a tag — a single leading ``v``/``V`` stripped
    (the form stored as the skipped version + shown in the prompt)."""
    return tag[1:] if tag[:1] in ("v", "V") else tag


def _accumulated_notes(
    releases: list[dict[str, Any]], current: tuple[int, ...], offered: tuple[int, ...]
) -> str:
    """Every release body newer than *current* and no newer than *offered*, newest
    first, headed by its version (FIBR-0152).

    Someone three versions behind is about to install all three, so the prompt owes
    them all three sets of notes — not just the newest release's body. Drafts and
    prereleases are dropped: they are not what ``/releases/latest`` offered, so they
    are not what the user is getting. Returns ``""`` when nothing qualifies, which
    is the caller's signal to fall back to the single offered body.
    """
    entries: list[tuple[tuple[int, ...], str]] = []
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        tag = release.get("tag_name") or ""
        parsed = _parse_version(tag)
        if parsed is None or not _version_gt(parsed, current):
            continue
        if _version_gt(parsed, offered):
            continue
        body = (release.get("body") or "").strip()
        if body:
            entries.append((parsed, f"## {_version_string(tag)}\n\n{body}"))
    entries.sort(key=lambda entry: entry[0], reverse=True)
    return "\n\n---\n\n".join(text for _, text in entries)


def _stage_temp(directory: Path, suffix: str) -> Path:
    """An empty temp file next to the running binary (same filesystem/directory as
    ``target_path()``, so the eventual swap is a local same-dir move — INV-5).
    Named so a dropped download is greppable."""
    fd, name = tempfile.mkstemp(dir=directory, prefix="finbreak-update-", suffix=suffix)
    os.close(fd)
    return Path(name)


def _unlink(path: Path | None) -> None:
    """Best-effort remove a maybe-unstaged temp (``None`` if ``mkstemp`` itself
    never ran, so a staging failure orphans nothing — INV-5). A file that will not
    go is left for a later start's sweep: raising here would replace the reason
    the update failed, a tampering alarm included (FIBR-0550)."""
    if path is not None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


# The suffixes of the proof files staged beside the binary, in the order
# download_and_verify unpacks them. The clean-up matches the same ones.
_STAGED_PROOF_SUFFIXES = (".sig", ".sums", ".sums.sig")
_STALE_AFTER_S = 3600  # well past the swap helper's ~60 s wait (FIBR-0131 D7)


def remove_stale_staged_updates(
    installer: Installer | None, now: float | None = None
) -> None:
    """Delete staged update files a failed update left beside the binary
    (FIBR-0131 INV-10). Only ``_stage_temp``'s own names — the prefix, mkstemp's
    eight random characters, one of the suffixes it writes — older than an hour,
    never the running binary. Best-effort: nothing here raises."""
    if installer is None:
        return
    target = installer.target_path()
    suffixes = "|".join(
        re.escape(s)
        for s in (Path(installer.asset_suffix()).suffix, *_STAGED_PROOF_SUFFIXES)
    )
    staged = re.compile(rf"finbreak-update-[a-z0-9_]{{8}}(?:{suffixes})")
    cutoff = (time.time() if now is None else now) - _STALE_AFTER_S
    try:
        entries = list(os.scandir(target.parent))
    except OSError as exc:
        log.debug("stale-update clean-up: cannot list %s: %s", target.parent, exc)
        return
    for entry in entries:
        path = Path(entry.path)
        try:
            if (
                staged.fullmatch(entry.name)
                and path != target
                and entry.is_file(follow_symlinks=False)
                and entry.stat(follow_symlinks=False).st_mtime < cutoff
            ):
                path.unlink()
        except OSError as exc:
            log.debug("stale-update clean-up: skipped %s: %s", path, exc)


class UpdateService:
    """Orchestrates the opt-in check + the signature-verified download.

    Holds **no** vault/auth reference — the check runs on the plaintext INI +
    the injected fetcher alone, so it works while locked (INV-2). Network I/O is
    the injected *fetcher* (default ``update_fetch``); the install hand-off is the
    injected *installer* (``None`` where this package cannot update itself — the
    shell then never calls in).
    """

    def __init__(
        self,
        settings_path: Path,
        installer: Installer | None,
        *,
        # The module, or a test double of it. A double must raise
        # update_fetch.DownloadWriteError when saving the bytes fails.
        fetcher: Any = update_fetch,
        current_version: str = __version__,
    ) -> None:
        self._settings_path = settings_path
        self._installer = installer
        self._fetcher = fetcher
        self._current_version = current_version

    # --- plaintext-INI prefs (D4) ------------------------------------------- #
    def _settings(self) -> QSettings:
        return QSettings(str(self._settings_path), QSettings.Format.IniFormat)

    def is_enabled(self) -> bool:
        value = self._settings().value(_KEY_ENABLED)
        # Off unless the flag is exactly "true": absent (fresh install) / "false" /
        # any malformed value all read as off (INV-1).
        return isinstance(value, str) and value.lower() == "true"

    def set_enabled(self, enabled: bool) -> None:
        settings = self._settings()
        settings.setValue(_KEY_ENABLED, "true" if enabled else "false")
        settings.sync()

    def is_skipped(self, version: str) -> bool:
        skipped: object = self._settings().value(_KEY_SKIPPED)
        return skipped == version

    def skip_version(self, version: str) -> None:
        settings = self._settings()
        settings.setValue(_KEY_SKIPPED, version)
        settings.sync()

    # --- the launch check (INV-1/2/3/8/11) ---------------------------------- #
    def check_for_update(self, *, force: bool = False) -> UpdateInfo | None:
        """Return a newer, signed, non-skipped release to offer, or ``None``.

        With no installer the feature is inert (FIBR-0131 INV-2), so this returns
        ``None`` up front — before the opt-in gate and before any fetch — since
        nothing is installable on this platform. Otherwise the opt-in gate is
        checked, so a disabled service never calls the fetcher on the silent startup
        path (INV-1). A *forced* check (the manual Help → Check-for-updates action —
        an explicit click is its own consent) bypasses only that gate; every other
        guard (version compare, skip, the installer-driven asset predicate) still
        applies. Every failure — malformed version, network error, missing asset,
        not-newer, skipped — yields ``None`` and never propagates (INV-3/INV-11)."""
        if self._installer is None or not self._installer.can_self_update():
            return None
        if not force and not self.is_enabled():
            return None
        try:
            current = _parse_version(self._current_version)
            if current is None:
                return None
            release = self._fetcher.fetch_latest_release(
                _GITHUB_OWNER,
                _GITHUB_REPO,
                timeout=_TIMEOUT_S,
                max_bytes=_MAX_API_BYTES,
            )
            tag = release.get("tag_name") or ""
            latest = _parse_version(tag)
            if latest is None or not _version_gt(latest, current):
                return None
            version = _version_string(tag)
            if self.is_skipped(version):
                return None
            urls = _select_assets(
                release.get("assets") or [], self._installer.asset_suffix()
            )
            manifest = _select_manifest(release.get("assets") or [])
            if urls is None or manifest is None:
                return None
            asset_url, sig_url = urls
            return UpdateInfo(
                version=version,
                asset_url=asset_url,
                sig_url=sig_url,
                notes=self._notes_since(current, latest, release),
                manifest_url=manifest[0],
                manifest_sig_url=manifest[1],
            )
        except Exception as exc:  # DNS/HTTP/JSON/anything — stay silent + safe
            log.debug("update check failed: %r", exc)
            return None

    def _notes_since(
        self,
        current: tuple[int, ...],
        offered: tuple[int, ...],
        offered_release: dict[str, Any],
    ) -> str:
        """The bodies of every release between the running version and the offered
        one — or just the offered release's body (FIBR-0152).

        A second, best-effort GET against the same host under the same caps. The
        *offer* decision is already made and never depends on it, so any failure
        degrades to the single body the prompt used to show rather than costing the
        user the update. No new module and no new host, so the one-networked-file
        confinement (INV-12) is unchanged; the notes stay verbatim release data,
        never ``tr()``-wrapped.
        """
        try:
            releases = self._fetcher.fetch_releases(
                _GITHUB_OWNER,
                _GITHUB_REPO,
                timeout=_TIMEOUT_S,
                max_bytes=_MAX_RELEASES_BYTES,
            )
            accumulated = _accumulated_notes(releases, current, offered)
        except Exception as exc:  # the offer stands; only the notes are poorer
            log.debug("release-notes accumulation failed: %r", exc)
            accumulated = ""
        return accumulated or (offered_release.get("body") or "")

    # --- the signature-verified download (INV-4/5/10) ----------------------- #
    def download_and_verify(
        self, info: UpdateInfo, *, on_progress: Callable[[int, int], None] | None = None
    ) -> Path:
        """Download the platform binary asset + its ``.sig``, and the release's
        signed ``SHA256SUMS`` + ``.sig``, into the running binary's directory
        (``target_path().parent``). Verify the Ed25519 signature over the
        **exact** downloaded bytes against the committed public key, then that the
        signed manifest names this version and platform with those bytes' hash
        (FIBR-0169). Return a fresh temp holding those **verified** bytes,
        re-written from memory so the file the installer swaps in is the file we
        checked
        (FIBR-0170); on **any** failure delete the temps and raise —
        ``UpdateVerificationError`` for a bad signature, ``UpdateDownloadError``
        for an oversize / timed-out / dropped download, ``UpdateError`` for a
        staging or disk failure (INV-4/INV-10/INV-11).

        *on_progress* rides through to the **asset** download only — the ``.sig``
        is 64 bytes, so a second bar for it would only flicker (FIBR-0108)."""
        if self._installer is None:
            raise UpdateError("self-update is not supported on this platform")
        directory = self._installer.target_path().parent
        # The staged temp carries the platform's own file extension (.exe / .AppImage,
        # derived from the installer's asset suffix) so a Windows download isn't a
        # misleadingly-named *.AppImage temp (FIBR-0131 D2).
        asset_ext = Path(self._installer.asset_suffix()).suffix
        sig_ext, sums_ext, sums_sig_ext = _STAGED_PROOF_SUFFIXES
        # Stage inside the try so a mkstemp failure (read-only / full target dir) is
        # caught, cleaned up, and re-raised as UpdateError like any other failure —
        # not leaked as a raw OSError with the first temp orphaned.
        asset_tmp: Path | None = None
        sig_tmp: Path | None = None
        sums_tmp: Path | None = None
        sums_sig_tmp: Path | None = None
        verified_tmp: Path | None = None
        # While True a failure is the connection's, unless it is a
        # DownloadWriteError: that one is the disk's.
        fetching = False
        try:
            asset_tmp = _stage_temp(directory, asset_ext)
            sig_tmp = _stage_temp(directory, sig_ext)
            sums_tmp = _stage_temp(directory, sums_ext)
            sums_sig_tmp = _stage_temp(directory, sums_sig_ext)
            fetching = True
            self._fetcher.download(
                info.asset_url,
                asset_tmp,
                max_bytes=_MAX_UPDATE_BYTES,
                timeout=_TIMEOUT_S,
                on_progress=on_progress,
            )
            self._fetcher.download(
                info.sig_url, sig_tmp, max_bytes=_MAX_SIG_BYTES, timeout=_TIMEOUT_S
            )
            # The signed manifest is part of the fetch (FIBR-0169 § 4.2 step 1).
            self._fetcher.download(
                info.manifest_url,
                sums_tmp,
                max_bytes=_MAX_MANIFEST_BYTES,
                timeout=_TIMEOUT_S,
            )
            self._fetcher.download(
                info.manifest_sig_url,
                sums_sig_tmp,
                max_bytes=_MAX_SIG_BYTES,
                timeout=_TIMEOUT_S,
            )
            fetching = False
            data = asset_tmp.read_bytes()
            signature = sig_tmp.read_bytes()
            try:
                update_key.public_key().verify(signature, data)
            except InvalidSignature as exc:
                raise UpdateVerificationError(
                    "the update's signature did not verify"
                ) from exc
            _verify_manifest(
                sums_tmp.read_bytes(),
                sums_sig_tmp.read_bytes(),
                f"finbreak-{info.version}{self._installer.asset_suffix()}",
                data,
            )
            for spent in (sig_tmp, sums_tmp, sums_sig_tmp):
                _unlink(spent)  # only the verified binary is installed
            # Hand the installer the bytes we VERIFIED, not the file we re-read
            # them from (FIBR-0170). The download temp has sat on disk since the
            # transfer began; writing the in-memory buffer to a fresh mkstemp
            # (0600, O_EXCL) right before the hand-off shrinks the window in which
            # a same-user attacker could swap the payload from "the whole
            # download" to the moment before the installer's os.replace().
            verified_tmp = _stage_temp(directory, asset_ext)
            # Flushed here because on Windows the rename into place happens after
            # finbreak has exited: a power cut must not leave a truncated program.
            with verified_tmp.open("wb") as staged:
                staged.write(data)
                staged.flush()
                os.fsync(staged.fileno())
            _unlink(asset_tmp)
            return verified_tmp
        except UpdateVerificationError:
            for tmp in (asset_tmp, sig_tmp, sums_tmp, sums_sig_tmp):
                _unlink(tmp)
            raise
        except Exception as exc:  # staging / oversize / timeout / dropped / disk
            for tmp in (asset_tmp, sig_tmp, sums_tmp, sums_sig_tmp):
                _unlink(tmp)
            _unlink(verified_tmp)  # a failed re-write orphans nothing (INV-5)
            # Saving the bytes is the disk's fault even mid-fetch (INV-5's ENOSPC).
            disk = isinstance(exc, update_fetch.DownloadWriteError)
            error = UpdateDownloadError if fetching and not disk else UpdateError
            raise error(f"could not download the update: {exc}") from exc
