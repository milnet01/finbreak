"""The updater's sole networked module (FIBR-0054 D9/D12 — INV-10/INV-12).

This is the **one** file under ``src/finbreak/`` permitted to import ``urllib``;
``test_INV8_no_network_imports_under_src`` allowlists exactly this relative path.
It exposes only reads of the GitHub Releases API and one asset stream to disk —
all over the default-TLS ``https://`` endpoint, all bounded by a byte cap and a
socket timeout (INV-10) so a hostile or broken server cannot exhaust disk, and
one that goes silent cannot hang the launch check. All higher-level policy (opt-in
gate, version compare, signature verify) lives in ``update.py``; this module just
moves bytes.
"""

from __future__ import annotations

import contextlib
import functools
import json
import ssl
import time
import urllib.request
from collections.abc import Callable, Iterator
from email.message import Message
from pathlib import Path
from typing import IO, Any, Protocol

import certifi

_API_URL_TEMPLATE = "https://api.github.com/repos/{owner}/{repo}/releases/latest"
# The newest page of releases (FIBR-0152). 30 is GitHub's default page size and
# covers any realistic upgrade gap while keeping the response bounded.
_RELEASES_URL_TEMPLATE = (
    "https://api.github.com/repos/{owner}/{repo}/releases?per_page=30"
)
_USER_AGENT = "finbreak-updater"
_ACCEPT_GITHUB_JSON = "application/vnd.github+json"
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
# Total-time bounds (FIBR-0392). The socket timeout is per read, so a server
# sending a byte just inside it could hold a request open indefinitely. A
# 200 MiB asset finishes inside the download bound at about 117 KB/s or faster.
# Each bound starts before the connect, but is checked only between body reads,
# so the header phase has no total-time bound: a server trickling its headers
# stays inside the per-read socket timeout. Nothing can cut that short here:
# there is no socket to close before urlopen returns, and `socket` is banned.
_DOWNLOAD_DEADLINE_S = 30 * 60
_JSON_DEADLINE_S = 2 * 60


class DownloadWriteError(OSError):
    """Saving downloaded bytes to disk failed (a full disk, say): the local
    machine's fault, not the connection's, so the caller can say so."""


@contextlib.contextmanager
def _disk_errors() -> Iterator[None]:
    """Re-raise an ``OSError`` from a file operation as ``DownloadWriteError``,
    keeping its ``errno``. Wrap only file calls: a network read raises
    ``OSError`` too, and must stay the connection's."""
    try:
        yield
    except OSError as exc:
        raise DownloadWriteError(exc.errno, exc.strerror, exc.filename) from exc


@functools.lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    """A TLS context that verifies against the **bundled** certifi CA set rather
    than the host's system store.

    The frozen AppImage runs on any Linux distro, whose CA bundle may sit at a
    path the frozen OpenSSL was not built for — the v0.1.0 no-update-prompt bug:
    built on Debian (certs at ``/usr/lib/ssl/…``), run on openSUSE (certs at
    ``/var/lib/ca-certificates/…``), so the default context found no CAs, the
    HTTPS check raised ``SSLCertVerificationError``, and INV-11 swallowed it
    silently. Shipping our own CA set (certifi) makes verification independent of
    the host's cert layout, so the check works on every distro.
    """
    return ssl.create_default_context(cafile=certifi.where())


def _require_https(url: str) -> None:
    """Refuse any non-``https://`` URL (INV-10). A defence in depth: even if the
    API response were tampered to point an asset at ``http://`` or ``file://``,
    we never open it — and it closes bandit's B310 permitted-scheme concern."""
    if not url.startswith("https://"):
        raise ValueError(f"refusing a non-https update URL: {url!r}")


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-assert the https-only invariant (INV-10) on EVERY redirect hop.

    ``_require_https`` only guards the *first* URL we open; urllib's default
    redirect handler would otherwise transparently follow a 3xx to ``http://``
    (or ``ftp://``), silently downgrading the fetch to plaintext. We reject any
    non-https redirect target. Integrity is still guaranteed by the Ed25519 check
    on the asset; this closes the confidentiality gap for the *unsigned* API JSON.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Any,  # http.client.HTTPMessage; `http` is banned here (INV-12)
        newurl: str,
    ) -> urllib.request.Request | None:
        _require_https(newurl)  # raises before the redirect is followed
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@functools.lru_cache(maxsize=1)
def _install_opener() -> None:
    """Install a process-wide opener that verifies TLS against the bundled
    certifi CA set AND enforces https on redirects (``_HttpsOnlyRedirectHandler``).

    Installed globally rather than passed per call because
    ``urllib.request.urlopen(..., context=...)`` builds a throwaway opener with
    the DEFAULT redirect handler — there is no per-call hook to inject our
    https-only guard. ``update_fetch`` is the app's sole network surface (INV-12),
    so a process-wide opener is contained. Callers then use plain
    ``urlopen(request, timeout=...)`` (no ``context=``) so this opener is used.
    Idempotent via ``lru_cache``.
    """
    urllib.request.install_opener(
        urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=_ssl_context()),
            _HttpsOnlyRedirectHandler(),
        )
    )


def _get_json(url: str, *, timeout: float, max_bytes: int) -> Any:
    """GET *url* and return its parsed JSON body.

    Read under *max_bytes* (a response exceeding it raises ``ValueError`` rather
    than being parsed) with a *timeout*-second socket deadline (INV-10)."""
    _require_https(url)
    _install_opener()  # https-only redirects + bundled-certifi TLS (INV-10)
    request = urllib.request.Request(
        url, headers={"User-Agent": _USER_AGENT, "Accept": _ACCEPT_GITHUB_JSON}
    )
    deadline = time.monotonic() + _JSON_DEADLINE_S
    parts: list[bytes] = []
    size = 0
    with urllib.request.urlopen(  # nosec B310  # nosemgrep: dynamic-urllib-use-detected
        request, timeout=timeout
    ) as response:
        while size <= max_bytes:
            chunk = response.read(min(_DOWNLOAD_CHUNK_BYTES, max_bytes + 1 - size))
            if not chunk:
                break
            parts.append(chunk)
            size += len(chunk)
            if time.monotonic() > deadline:
                raise ValueError(
                    f"release API response took longer than {_JSON_DEADLINE_S} s"
                )
    raw = b"".join(parts)
    if len(raw) > max_bytes:
        raise ValueError("release API response exceeds the size cap")
    return json.loads(raw.decode("utf-8"))


def fetch_latest_release(
    owner: str, repo: str, *, timeout: float, max_bytes: int
) -> dict[str, Any]:
    """GET ``/repos/{owner}/{repo}/releases/latest`` and return the parsed JSON.

    ``/releases/latest`` excludes prereleases (D11) — this is the endpoint the
    offer decision rests on."""
    url = _API_URL_TEMPLATE.format(owner=owner, repo=repo)
    release: dict[str, Any] = _get_json(url, timeout=timeout, max_bytes=max_bytes)
    return release


def fetch_releases(
    owner: str, repo: str, *, timeout: float, max_bytes: int
) -> list[dict[str, Any]]:
    """GET ``/repos/{owner}/{repo}/releases`` — the newest page, newest first.

    Feeds the accumulated "what's new" text for a user several versions behind
    (FIBR-0152). Unlike ``/releases/latest`` this endpoint DOES include drafts and
    prereleases, so filtering them is the caller's job. Same host, same cap +
    timeout discipline, same module — no new network surface (INV-12)."""
    url = _RELEASES_URL_TEMPLATE.format(owner=owner, repo=repo)
    releases: list[dict[str, Any]] = _get_json(
        url, timeout=timeout, max_bytes=max_bytes
    )
    return releases


class _HasHeaders(Protocol):
    # http.client.HTTPResponse's shape, named without importing `http` (INV-12).
    headers: Message


def _content_length(response: _HasHeaders) -> int:
    """The body size the server advertises, or ``0`` when the header is absent or
    not a plain decimal count (FIBR-0108). Zero is the caller's "size unknown"
    signal — it keeps the progress bar indeterminate rather than inventing a
    denominator. Never trusted for allocation: the byte cap still governs."""
    raw = response.headers.get("Content-Length")
    if raw is None:
        return 0
    text = str(raw).strip()
    return int(text) if text.isascii() and text.isdigit() else 0


def download(
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    timeout: float,
    on_progress: Callable[[int, int], None] | None = None,
) -> None:
    """Stream *url* to *dest*, aborting (temp deleted, ``ValueError``) once the
    running total exceeds *max_bytes* (INV-10). Any failure deletes the partial
    temp so a broken download never orphans bytes on the ``$APPIMAGE`` fs.

    *on_progress*, if given, is called after each chunk with
    ``(received_bytes, total_bytes)`` — *total_bytes* being the advertised
    Content-Length, or ``0`` when the server doesn't say (FIBR-0108).

    A failure to write *dest* raises ``DownloadWriteError``."""
    _require_https(url)
    _install_opener()  # https-only redirects + bundled-certifi TLS (INV-10)
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    received = 0
    deadline = time.monotonic() + _DOWNLOAD_DEADLINE_S
    try:
        with urllib.request.urlopen(  # nosec B310  # nosemgrep: dynamic-urllib-use-detected
            request, timeout=timeout
        ) as response:
            with _disk_errors():
                handle = open(dest, "wb")
            try:
                total = _content_length(response)
                if total > max_bytes:
                    raise ValueError("download exceeds the size cap")
                while True:
                    chunk = response.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > max_bytes:
                        raise ValueError("download exceeds the size cap")
                    with _disk_errors():
                        handle.write(chunk)
                    if on_progress is not None:
                        on_progress(received, total)
                    if time.monotonic() > deadline:
                        raise ValueError(
                            f"download took longer than {_DOWNLOAD_DEADLINE_S} s"
                        )
            except BaseException:
                with contextlib.suppress(OSError):  # keep the first fault
                    handle.close()
                raise
            with _disk_errors():  # close writes the last buffered bytes
                handle.close()
            # A body that ended short of what the server advertised is a DROPPED
            # connection, and saying so here is the whole point: left to run on,
            # the truncated bytes reached the signature check and failed it, so a
            # flaky network raised the tampering alarm. That misdiagnoses the
            # fault and, worse, teaches the user to dismiss the one alarm that
            # matters (FIBR-0327). `total` is 0 when the server said nothing, and
            # then there is nothing to compare against.
            if total and received != total:
                raise ValueError(f"download ended early: {received} of {total} bytes")
    except BaseException:
        with contextlib.suppress(OSError):  # never in place of the real reason
            Path(dest).unlink(missing_ok=True)
        raise
