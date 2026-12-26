"""Dishka providers of the shared kernel.

Providers never call ``get_settings()`` themselves: ``Settings`` is injected as a dependency
so any container can be assembled with a custom settings instance in tests.
"""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterable
from typing import Any, NewType, Protocol, assert_never, runtime_checkable

import httpx
from dishka import Provider, Scope, provide
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import MediaFetchSettings, Settings
from app.shared_kernel.domain.media_fetch import MediaError, MediaFetcher
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.infrastructure.database import build_engine, build_session_factory
from app.shared_kernel.infrastructure.redis import build_redis
from app.shared_kernel.infrastructure.storage.minio import MinIOStorage, build_minio_client
from app.shared_kernel.infrastructure.storage.s3 import S3Storage, build_s3_client

__all__ = [
    "AuditArchiveStorage",
    "DatabaseProvider",
    "RedisProvider",
    "StorageClient",
    "StorageProvider",
]

# Explicit DI key of the raw ``boto3`` S3 client. ``botocore`` ships no type stubs, so the
# client has no importable type; a ``NewType`` gives dishka a dedicated key instead of ``Any``.
StorageClient = NewType("StorageClient", object)


@runtime_checkable
class AuditArchiveStorage(StorageService, Protocol):
    """DI key of the audit archive storage (``StorageService`` on the archive bucket).

    A sub-protocol rather than ``NewType``: mypy forbids ``NewType`` over a protocol. Any
    ``StorageService`` implementation satisfies it structurally, while dishka sees a
    distinct key, so the main ``StorageService`` binding is unaffected.
    """


class StorageProvider(Provider):
    """Bind ``StorageService`` to the backend chosen by ``STORAGE_BACKEND``.

    Both the raw ``boto3`` client (:data:`StorageClient`) and the storage service are
    application-scoped singletons: a client carries a connection pool and must not be
    re-created per request. The client is closed when the container is closed.
    """

    scope = Scope.APP

    @provide
    def provide_storage_client(self, settings: Settings) -> Iterable[StorageClient]:
        """Create the ``boto3`` client of the configured backend; close it on shutdown."""
        backend = settings.storage.backend
        match backend:
            case "minio":
                client = build_minio_client(settings)
            case "s3":
                client = build_s3_client(settings)
            case _:
                assert_never(backend)
        try:
            yield StorageClient(client)
        finally:
            client.close()

    @provide
    def provide_storage(self, settings: Settings, client: StorageClient) -> StorageService:
        """Return the ``StorageService`` implementation for the configured backend."""
        backend = settings.storage.backend
        match backend:
            case "minio":
                return MinIOStorage(client=client, settings=settings)
            case "s3":
                return S3Storage(client=client, settings=settings)
            case _:
                assert_never(backend)

    @provide
    def provide_audit_archive_storage(
        self, settings: Settings, client: StorageClient
    ) -> AuditArchiveStorage:
        """Second storage instance on the shared client, bound to the audit archive bucket.

        Bucket: ``MINIO_AUDIT_ARCHIVE_BUCKET`` (minio) / ``STORAGE_AUDIT_ARCHIVE_BUCKET`` (s3),
        falling back to the main bucket; keys are always prefixed with ``audit/``.
        """
        bucket = settings.storage.resolved_audit_archive_bucket(settings.minio)
        backend = settings.storage.backend
        match backend:
            case "minio":
                return MinIOStorage(client=client, settings=settings, bucket=bucket)
            case "s3":
                return S3Storage(client=client, settings=settings, bucket=bucket)
            case _:
                assert_never(backend)


class RedisProvider(Provider):
    """Application-wide ``redis.asyncio.Redis`` client (one connection pool per process).

    The client connects lazily on the first command; its pool is closed with ``aclose()``
    when the container is closed.
    """

    scope = Scope.APP

    @provide
    async def provide_redis(self, settings: Settings) -> AsyncIterable[Redis]:
        """Create the client (see :func:`build_redis`); close it on shutdown."""
        client = build_redis(settings)
        try:
            yield client
        finally:
            await client.aclose()


class DatabaseProvider(Provider):
    """Async SQLAlchemy engine, session factory and per-request session.

    The engine (connection pool) and the session factory are application singletons; the
    engine is disposed when the container is closed. A session lives for one REQUEST scope.
    """

    @provide(scope=Scope.APP)
    async def provide_engine(self, settings: Settings) -> AsyncIterable[AsyncEngine]:
        """Create the engine; dispose its pool on container shutdown."""
        engine = build_engine(settings)
        try:
            yield engine
        finally:
            await engine.dispose()

    @provide(scope=Scope.APP)
    def provide_session_factory(self, engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
        """Return the project session factory (``expire_on_commit=False``)."""
        return build_session_factory(engine)

    @provide(scope=Scope.REQUEST)
    async def provide_session(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> AsyncIterable[AsyncSession]:
        """Yield a session for one request and close it when the scope exits.

        Committing is the caller's job (unit of work): nothing is committed here. Closing
        the session (``AsyncSession.__aexit__`` -> ``close()``) rolls back any transaction
        still in progress and returns the connection to the pool - this is what discards
        uncommitted work after an exception, since dishka finalises generators without
        re-raising the error inside them.
        """
        async with factory() as session:
            yield session


# --- task-01g: the network client of the validating media downloader ------------------------


def make_httpx_fetch_url(client: httpx.AsyncClient) -> Callable[..., Awaitable[Any]]:
    """Return the ``fetch_url`` callback of ``MediaFetcher`` backed by httpx.

    One hop per call: no automatic redirect following (the fetcher validates every hop's
    scheme AND resolves/pins its host - SSRF filter + DNS-rebinding defence of review A1/B6).
    The connection is made to the validated ``ip`` while ``Host`` and TLS ``sni_hostname``
    keep the hostname; the body is read at most ``max_bytes``.
    """

    async def fetch_url(
        url: str, *, request_timeout: float, max_bytes: int, ip: str, host: str
    ) -> Any:
        parts = httpx.URL(url)
        pinned = parts.copy_with(host=ip)  # connect to the validated IP
        try:
            request = client.build_request(
                "GET", pinned, timeout=request_timeout, headers={"Host": parts.netloc.decode()}
            )
            response = await client.send(request, stream=True)
        except httpx.TimeoutException as error:
            raise TimeoutError(str(error)) from error
        except httpx.HTTPError as error:
            raise ConnectionError(str(error)) from error
        try:
            if 300 <= response.status_code < 400:
                return (
                    response.status_code,
                    dict(response.headers),
                    b"",
                    response.headers.get("location"),
                )
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise MediaError("media: too large", code="media_too_large")
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise MediaError("media: too large", code="media_too_large")
                chunks.append(chunk)
            return response.status_code, dict(response.headers), b"".join(chunks), None
        finally:
            await response.aclose()

    return fetch_url


class MediaFetcherProvider(Provider):
    """Builds the ``MediaFetcher`` with the httpx client and the ``MEDIA_*`` limits (review
    A6/B12: ``trust_env=False``, bounded pool, the client is closed with the provider)."""

    def __init__(self, settings: MediaFetchSettings) -> None:
        # dishka registers ``@provide`` factories and context vars in ``Provider.__init__``:
        # skipping it leaves the container unbuildable (``AttributeError: context_vars``).
        super().__init__()
        self._settings = settings
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            )
        return self._client

    @provide(scope=Scope.APP)
    async def provide_media_fetcher(
        self,
    ) -> AsyncIterator[MediaFetcher]:
        client = await self._get_client()
        try:
            yield MediaFetcher(
                make_httpx_fetch_url(client),
                timeout=self._settings.timeout,
                max_bytes=self._settings.max_bytes,
                max_redirects=self._settings.max_redirects,
                total_timeout=self._settings.total_timeout,
            )
        finally:
            self._client = None
            await client.aclose()
