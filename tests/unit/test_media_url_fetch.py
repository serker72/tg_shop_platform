"""Загрузка медиа по прямой ссылке: проверки безопасности (task-01g, Этап A).

Контракт Этапа B (зафиксирован здесь):

* ``app/shared_kernel/domain/media_fetch.py``:
  ``validate_media_url(url) -> str`` — нормализованный URL; только http/https, иначе
  ``MediaError`` с кодом ``media_url_scheme``;
  ``FetchedMedia(data: bytes, content_type: str, ext: str)``;
  ``MediaFetcher(fetch_url, *, timeout, max_bytes, allowed_content_types, max_redirects).fetch(ur
  — скачивает через инъекцию ``fetch_url`` (httpx-обёртка), проверяет redirect-ы
  (недопустимая схема / больше ``max_redirects`` → ``media_url_redirect``), таймаут
  (``media_timeout``), размер (``media_too_large``), Content-Type из белого списка
  (``media_content_type``), magic-байты (``media_magic``), недоступность (``media_unreachable``).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.shared_kernel.domain.media_fetch import (
    FetchedMedia,
    MediaError,
    MediaFetcher,
    validate_media_url,
)

#: Any host resolves to this PUBLIC address unless a test passes its own resolver - the
#: tests must never depend on the real DNS (a search-domain of the host may resolve an
#: arbitrary name such as ``x`` to a private address -> the SSRF filter fires before the
#: scheme check and the expected error code differs).
_PUBLIC_IP = "93.184.216.34"


async def _public_resolver(host: str) -> list[str]:
    return [_PUBLIC_IP]


def _fetcher(result: Any = None, *, error: Exception | None = None, **kw: Any) -> MediaFetcher:
    calls: list[str] = []

    async def fetch_url(url: str, **opts: Any) -> Any:
        calls.append(url)
        if error is not None:
            raise error
        return result

    kw.setdefault("resolver", _public_resolver)
    fetcher = MediaFetcher(fetch_url, timeout=5, max_bytes=1024, **kw)
    fetcher.calls = calls  # type: ignore[attr-defined]
    return fetcher


# --- validate_media_url ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "url", ["https://example.com/a.jpg", "http://example.com:8080/v.mp4", "HTTPS://EXAMPLE.COM/x"]
)
def test_validate_media_url_accepts_http_schemes(url: str) -> None:
    assert validate_media_url(url).startswith(("http://", "https://"))


@pytest.mark.parametrize(
    "url", ["ftp://example.com/a.jpg", "file:///etc/passwd", "javascript:alert(1)", "a.jpg", ""]
)
def test_validate_media_url_rejects_other_schemes(url: str) -> None:
    with pytest.raises(MediaError) as caught:
        validate_media_url(url)
    assert caught.value.code == "media_url_scheme"


# --- fetch ----------------------------------------------------------------------------------


async def test_fetch_rejects_redirect_to_a_forbidden_scheme() -> None:
    """Every hop is scheme-checked: a Location to ftp/file is refused."""
    for bad in ("ftp://x/a.jpg", "file:///tmp/a.jpg"):
        fetcher = _fetcher((302, {"location": bad}, b"", bad))
        with pytest.raises(MediaError) as caught:
            await fetcher.fetch("https://example.com/a.jpg")
        assert caught.value.code in {"media_url_scheme", "media_url_redirect"}


async def test_fetch_rejects_too_many_redirects() -> None:
    """More than ``max_redirects`` hops -> ``media_url_redirect``."""
    hops = ["https://example.com/r1", "https://example.com/r2", "https://example.com/r3"]
    calls: list[str] = []

    async def fetch_url(url: str, **opts: Any) -> Any:
        calls.append(url)
        if len(calls) <= len(hops):
            return 302, {"location": hops[len(calls) - 1]}, b"", hops[len(calls) - 1]
        return 200, {"content-type": "image/jpeg"}, b"\xff\xd8\xff\xe0", None

    async def resolver(h: str) -> list[str]:
        return ["93.184.216.34"]

    fetcher = MediaFetcher(fetch_url, timeout=5, max_bytes=1024, max_redirects=2, resolver=resolver)
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch("https://example.com/a.jpg")
    assert caught.value.code == "media_url_redirect"


async def test_fetch_rejects_timeout() -> None:
    # the httpx adapter maps transport timeouts to TimeoutError (the domain stays httpx-free)
    fetcher = _fetcher(error=TimeoutError("slow"))
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch("https://example.com/a.jpg")
    assert caught.value.code == "media_timeout"


async def test_fetch_rejects_oversized_payload() -> None:
    fetcher = _fetcher(FetchedMedia(data=b"x" * 2048, content_type="image/jpeg", ext="jpg"))
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch("https://example.com/a.jpg")
    assert caught.value.code == "media_too_large"


async def test_fetch_rejects_content_type_outside_the_allowlist() -> None:
    fetcher = _fetcher(
        FetchedMedia(data=b"\xff\xd8\xff", content_type="application/x-sh", ext="sh")
    )
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch("https://example.com/a.sh")
    assert caught.value.code == "media_content_type"


async def test_fetch_rejects_bytes_that_do_not_match_the_magic() -> None:
    # JPEG declared, HTML inside
    fetcher = _fetcher(FetchedMedia(data=b"<html>", content_type="image/jpeg", ext="jpg"))
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch("https://example.com/a.jpg")
    assert caught.value.code == "media_magic"


async def test_fetch_accepts_a_real_jpeg() -> None:
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 10
    fetcher = _fetcher(FetchedMedia(data=jpeg, content_type="image/jpeg", ext="jpg"))
    media = await fetcher.fetch("https://example.com/a.jpg")
    assert media.content_type == "image/jpeg" and media.ext == "jpg"
    assert media.data == jpeg


async def test_fetch_maps_network_errors_to_unreachable() -> None:
    fetcher = _fetcher(error=ConnectionError("down"))
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch("https://example.com/a.jpg")
    assert caught.value.code == "media_unreachable"


# --- review 1A: SSRF filter, DNS resolution on every hop, IP pinning -----------------------------


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "localhost",
        "10.0.0.5",
        "192.168.1.1",
        "169.254.169.254",
        "[::1]",
        "[::ffff:127.0.0.1]",
        "0.0.0" + ".0",  # noqa: S104 - a literal here is a test vector, not a bind
        "224.0.0.1",
    ],
)
async def test_fetch_refuses_non_public_hosts_before_any_request(host: str) -> None:
    """Every non-public target is refused BEFORE the network call (media_url_forbidden)."""
    calls: list[str] = []

    async def fetch_url(url: str, **opts: Any) -> Any:
        calls.append(url)
        return 200, {"content-type": "image/jpeg"}, b"\xff\xd8\xff\xe0", None

    async def resolver(h: str) -> list[str]:
        return [h.strip("[]")]

    fetcher = MediaFetcher(fetch_url, resolver=resolver)
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch(f"https://{host}/a.jpg")
    assert caught.value.code in {"media_url_forbidden", "media_unreachable"}
    assert calls == []


async def test_fetch_refuses_a_dns_name_resolving_to_a_private_ip() -> None:
    """A public-looking name whose A record is private is refused (media_url_forbidden)."""
    calls: list[str] = []

    async def fetch_url(url: str, **opts: Any) -> Any:
        calls.append(url)
        return 200, {"content-type": "image/jpeg"}, b"\xff\xd8\xff\xe0", None

    async def resolver(h: str) -> list[str]:
        return ["10.1.2.3"]

    fetcher = MediaFetcher(fetch_url, resolver=resolver)
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch("https://cdn.example.com/a.jpg")
    assert caught.value.code == "media_url_forbidden"
    assert calls == []


async def test_fetch_refuses_a_redirect_to_a_private_address() -> None:
    """A Location pointing to a private host is refused on the hop (no request to it)."""
    calls: list[str] = []

    async def fetch_url(url: str, *, ip: str, host: str, **opts: Any) -> Any:
        calls.append(url)
        if len(calls) == 1:
            return 302, {}, b"", "http://169.254.169.254/latest/meta-data"
        return 200, {"content-type": "image/jpeg"}, b"\xff\xd8\xff\xe0", None

    async def resolver(h: str) -> list[str]:
        table = {"cdn.example.com": ["93.184.216.34"], "169.254.169.254": ["169.254.169.254"]}
        return table[h]

    fetcher = MediaFetcher(fetch_url, resolver=resolver)
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch("https://cdn.example.com/a.jpg")
    assert caught.value.code == "media_url_forbidden"
    assert len(calls) == 1


async def test_fetch_pins_the_connection_to_the_validated_ip() -> None:
    """The adapter receives the validated IP (first public address) and the hostname for SNI."""
    seen: list[dict[str, str]] = []

    async def fetch_url(url: str, *, ip: str, host: str, **opts: Any) -> Any:
        seen.append({"url": url, "ip": ip, "host": host})
        return 200, {"content-type": "image/jpeg"}, b"\xff\xd8\xff\xe0", None

    async def resolver(h: str) -> list[str]:
        return ["127.0.0.1", "93.184.216.34"]

    fetcher = MediaFetcher(fetch_url, resolver=resolver)
    media = await fetcher.fetch("https://cdn.example.com/a.jpg")
    assert media.content_type == "image/jpeg"
    assert seen == [
        {"url": "https://cdn.example.com/a.jpg", "ip": "93.184.216.34", "host": "cdn.example.com"}
    ]


async def test_fetch_joins_a_relative_location_before_validation() -> None:
    """A relative ``Location`` is resolved against the current URL (review A9/B5)."""
    calls: list[str] = []

    async def fetch_url(url: str, **opts: Any) -> Any:
        calls.append(url)
        if len(calls) == 1:
            return 302, {}, b"", "/img/real.jpg"
        return 200, {"content-type": "image/png"}, b"\x89PNG\r\n\x1a\n", None

    async def resolver(h: str) -> list[str]:
        return ["93.184.216.34"]

    fetcher = MediaFetcher(fetch_url, resolver=resolver)
    media = await fetcher.fetch("https://cdn.example.com/a.jpg")
    assert media.content_type == "image/png"
    assert calls == ["https://cdn.example.com/a.jpg", "https://cdn.example.com/img/real.jpg"]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", ("image/webp", "webp")),
        (b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00", ("video/mp4", "mp4")),
        (b"\x00\x00\x00\x1cftypM4V \x00\x00\x00\x00", ("video/mp4", "mp4")),
    ],
)
async def test_fetch_accepts_webp_and_mp4_with_known_brands(
    data: bytes, expected: tuple[str, str]
) -> None:
    """WebP = RIFF....WEBP; MP4 = ftyp + an allowed brand (review A8/B2)."""

    async def fetch_url(url: str, **opts: Any) -> Any:
        return 200, {"content-type": expected[0]}, data, None

    async def resolver(h: str) -> list[str]:
        return ["93.184.216.34"]

    media = await MediaFetcher(fetch_url, resolver=resolver).fetch("https://x.example/a")
    assert (media.content_type, media.ext) == expected


async def test_fetch_refuses_a_wav_disguised_as_jpeg() -> None:
    """RIFF without WEBP (WAV) is ``media_magic`` (review A8/B3)."""

    async def fetch_url(url: str, **opts: Any) -> Any:
        return 200, {"content-type": "image/jpeg"}, b"RIFF\x00\x00\x00\x00WAVEfmt ", None

    async def resolver(h: str) -> list[str]:
        return ["93.184.216.34"]

    with pytest.raises(MediaError) as caught:
        await MediaFetcher(fetch_url, resolver=resolver).fetch("https://x.example/a.wav")
    assert caught.value.code == "media_magic"
