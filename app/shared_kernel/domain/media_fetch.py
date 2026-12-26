"""Fetching media by a direct URL - the security contract of task-01g.

The domain layer owns every check; the network client (httpx) lives outside and is
injected as ``fetch_url`` plus a ``resolve`` (DNS) callable so the checks are testable.

``MediaFetcher.fetch``:

* validates the scheme of the FIRST url and of EVERY ``Location`` hop (relative
  locations are joined first), bounding the number of hops;
* resolves the host of every hop BEFORE the request and refuses non-public targets
  (loopback/private/link-local/multicast/reserved/unspecified, IPv4-mapped IPv6, hence
  ``169.254.169.254`` and friends) -> ``media_url_forbidden``; the adapter is told the
  validated IP so the connection is pinned to it (DNS rebinding) while SNI/Host keep
  the hostname;
* enforces the timeout, the size limit (``Content-Length`` AND the bytes read), the
  Content-Type allow-list and the magic bytes (the declared type must match the bytes).
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

from app.shared_kernel.domain.exceptions import DomainError

#: Allowed URL schemes for media downloads.
MEDIA_URL_SCHEMES: tuple[str, ...] = ("http", "https")
#: Content types allowed for fetched media (images + MP4 video).
DEFAULT_ALLOWED_CONTENT_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/gif", "video/mp4"}
)
#: Content types allowed for a CARD photo (product / subcategory): images only (review B13).
CARD_PHOTO_CONTENT_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/gif"}
)
#: Default limits of a media download (task-01g).
DEFAULT_MEDIA_TIMEOUT: float = 10.0
DEFAULT_MEDIA_MAX_BYTES: int = 20 * 1024 * 1024
DEFAULT_MEDIA_MAX_REDIRECTS: int = 3

#: MP4 brands accepted for ``ftyp`` (review A8/B2).
_MP4_BRANDS: frozenset[bytes] = frozenset(
    {b"mp4", b"isom", b"iso2", b"avc1", b"M4V ", b"MSNV", b"qt "}
)


class MediaError(DomainError):
    """A refused or failed media download; ``code`` is one of ``media_*``."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message, code=code)


class _Hop:
    """One validated hop: the URL to request, the pinned IP and the hostname for SNI/Host."""

    __slots__ = ("url", "host", "ip")

    def __init__(self, url: str, host: str, ip: str) -> None:
        self.url = url
        self.host = host
        self.ip = ip


@dataclass(frozen=True, slots=True)
class FetchedMedia:
    """A validated download: the bytes, the (magic-verified) content type and the extension."""

    data: bytes
    content_type: str
    ext: str


#: ``resolve(host) -> awaitable[list[str]]`` - the DNS resolver (injected, testable).
Resolver = Callable[[str], Awaitable[list[str]]]
#: ``fetch_url(url, *, request_timeout, max_bytes, ip, host) -> (status, headers, body, location)``.
FetchUrl = Callable[..., Awaitable[Any]]


async def default_resolver(host: str) -> list[str]:
    """``getaddrinfo`` based resolver (production)."""
    import socket

    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def is_safe_ip(ip: str) -> bool:
    """True for a PUBLIC unicast address; loopback/private/link-local/multicast/reserved/
    unspecified and IPv4-mapped IPv6 are refused (SSRF filter of review A1/B6)."""
    try:
        parsed = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    return not (
        parsed.is_private
        or parsed.is_loopback
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_reserved
        or parsed.is_unspecified
    )


async def resolve_public_host(host: str, resolver: Resolver) -> str:
    """The first PUBLIC address of ``host`` (every hop); ``media_url_forbidden`` otherwise."""
    try:
        ips = await resolver(host)
    except OSError as error:
        raise MediaError("media: host unreachable", code="media_unreachable") from error
    for ip in ips:
        if is_safe_ip(ip):
            return ip
    raise MediaError("media: forbidden host", code="media_url_forbidden")


def validate_media_url(url: str) -> str:
    """Only http/https; the scheme is normalized to lower case. ``media_url_scheme`` otherwise."""
    candidate = (url or "").strip()
    match = _SCHEME.match(candidate)
    scheme = (match.group(1) if match else candidate.split(":", 1)[0]).lower()
    if scheme not in MEDIA_URL_SCHEMES or not candidate.startswith(
        ("http://", "https://", "HTTP://", "HTTPS://")
    ):
        raise MediaError("media url: forbidden scheme", code="media_url_scheme")
    return f"{scheme}://{candidate[match.end() :]}" if match else candidate


def sniff_media(data: bytes) -> tuple[str, str] | None:
    """Magic bytes -> ``(content_type, ext)``; ``None`` when unknown (review A8)."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in _MP4_BRANDS:
        return "video/mp4", "mp4"
    return None


def escape_like(query: str) -> str:
    """Escape ``%``/``_`` for SQL ``ILIKE`` (review A10)."""
    return query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class MediaFetcher:
    """Validating downloader; every hop is scheme-checked, resolved and pinned (SSRF)."""

    def __init__(
        self,
        fetch_url: FetchUrl,
        *,
        timeout: float = DEFAULT_MEDIA_TIMEOUT,
        max_bytes: int = DEFAULT_MEDIA_MAX_BYTES,
        allowed_content_types: frozenset[str] = DEFAULT_ALLOWED_CONTENT_TYPES,
        max_redirects: int = DEFAULT_MEDIA_MAX_REDIRECTS,
        resolver: Resolver | None = None,
        total_timeout: float | None = None,
    ) -> None:
        self._fetch_url = fetch_url
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.allowed_content_types = allowed_content_types
        self.max_redirects = max_redirects
        self._resolve = resolver or default_resolver
        # the whole download (all hops + body) is bounded too (review A2/B4)
        self.total_timeout = total_timeout or timeout * 2

    async def fetch(
        self,
        url: str,
        *,
        allowed_content_types: frozenset[str] | None = None,
        max_bytes: int | None = None,
    ) -> FetchedMedia:
        current = validate_media_url(url)
        if allowed_content_types is not None:
            self.allowed_content_types = allowed_content_types
        if max_bytes is not None:
            self.max_bytes = max_bytes
        async with asyncio.timeout(self.total_timeout):
            return await self._fetch_hops(current)

    async def _fetch_hops(self, current: str) -> FetchedMedia:
        for _ in range(self.max_redirects + 1):
            hop = await self._hop(current)
            try:
                raw = await self._fetch_url(
                    hop.url,
                    request_timeout=self.timeout,
                    max_bytes=self.max_bytes,
                    ip=hop.ip,
                    host=hop.host,
                )
            except TimeoutError as error:  # the httpx adapter maps transport timeouts to it
                raise MediaError("media: timeout", code="media_timeout") from error
            except (ConnectionError, OSError) as error:
                raise MediaError("media: unreachable", code="media_unreachable") from error
            if isinstance(raw, FetchedMedia):  # test double / already-validated client
                return self._validate(200, {"content-type": raw.content_type}, raw.data)
            status, headers, body, location = raw
            if 300 <= int(status) < 400 and location:
                # relative Location -> absolute against the current URL (review A9/B5)
                current = urljoin(current, str(location))
                continue
            return self._validate(status, headers, body)
        raise MediaError("media: too many redirects", code="media_url_redirect")

    async def _hop(self, url: str) -> _Hop:
        parts = urlsplit(validate_media_url(url))
        host = parts.hostname or ""
        if not host:
            raise MediaError("media url: no host", code="media_url_scheme")
        ip = await resolve_public_host(host, self._resolve)
        return _Hop(url=url, host=host, ip=ip)

    def _validate(self, status: Any, headers: Any, body: bytes) -> FetchedMedia:
        try:
            if isinstance(status, int) and status >= 400:
                raise MediaError("media: http error", code="media_unreachable")
            if not body:
                raise MediaError("media: empty body", code="media_unreachable")
            if len(body) > self.max_bytes:
                raise MediaError("media: too large", code="media_too_large")
            header_ct = ""
            if isinstance(headers, dict):
                value = headers.get("content-type") or headers.get("Content-Type")
                header_ct = str(value or "").split(";")[0].strip().lower()
            if header_ct not in self.allowed_content_types:
                raise MediaError("media: content type", code="media_content_type")
            sniffed = sniff_media(body)
            if sniffed is None or sniffed[0] != header_ct:
                raise MediaError("media: magic bytes mismatch", code="media_magic")
            return FetchedMedia(data=body, content_type=sniffed[0], ext=sniffed[1])
        except TimeoutError as error:  # the httpx adapter maps transport timeouts to it
            raise MediaError("media: timeout", code="media_timeout") from error
        except (ConnectionError, OSError) as error:
            raise MediaError("media: unreachable", code="media_unreachable") from error


_SCHEME = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*)://")
