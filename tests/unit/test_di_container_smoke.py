"""DI smoke test: the service container of ``run_service`` assembles and closes.

``build_app_providers`` is the one provider list every long-running service is wired
from, so this is the only test that assembles the real graph. It guards the wiring as a
whole: a provider whose ``__init__`` skips ``super().__init__()`` (dishka then lacks
``context_vars``/``factories``) or a provider that needs a live connection merely to be
listed fails here, not as a crash-loop of every bot container after ``make agent-up``.

Nothing connects anywhere: the engine, Redis, storage and httpx clients are created on
the first ``container.get(...)`` of their provider. Only ``MediaFetcher`` is resolved (an
httpx client, no network) to check the one provider constructed with arguments end to end.
"""

from __future__ import annotations

from dishka import AsyncContainer, Provider, make_async_container

from app.core.config import Settings
from app.core.process import build_app_providers
from app.shared_kernel.domain.media_fetch import MediaFetcher

#: Every provider of the service graph, in wiring order (a new provider must be listed here).
EXPECTED_PROVIDERS: tuple[str, ...] = (
    "DatabaseProvider",
    "RedisProvider",
    "StorageProvider",
    "MediaFetcherProvider",
    "LoggingProvider",
    "MasterBotLogsProvider",
    "ObservabilityProvider",
    "IamProvider",
    "BotManagerProvider",
    "MailingsProvider",
    "CatalogProvider",
    "BillingProvider",
    "UserbotProvider",
    "OrdersProvider",
    "SystemProvider",
)


def _build_container(settings: Settings) -> AsyncContainer:
    return make_async_container(*build_app_providers(settings), context={Settings: settings})


def test_app_providers_are_the_service_graph(settings: Settings) -> None:
    providers = build_app_providers(settings)

    assert tuple(type(provider).__name__ for provider in providers) == EXPECTED_PROVIDERS
    assert all(isinstance(provider, Provider) for provider in providers)
    # dishka registers ``@provide`` factories and context variables in ``Provider.__init__``:
    # a custom ``__init__`` without ``super().__init__()`` leaves a provider without them.
    assert all(hasattr(provider, "context_vars") for provider in providers)


async def test_app_container_assembles_and_closes(settings: Settings) -> None:
    container = _build_container(settings)
    try:
        assert isinstance(container, AsyncContainer)
    finally:
        await container.close()


async def test_media_fetcher_resolves_without_network(settings: Settings) -> None:
    container = _build_container(settings)
    try:
        fetcher = await container.get(MediaFetcher)
    finally:
        await container.close()

    assert fetcher is not None
