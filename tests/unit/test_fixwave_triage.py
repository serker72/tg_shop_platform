"""Fix-wave III triage (acceptance review): unit tests of the confirmed TP findings.

Catalog (ONE override price of a placement, the create wizard after a currency change,
read access of the one-price window, the ``FOR SHARE`` currency read of the creation), the
stock line of ``stock.view_own``, the global moderation log, the mailing media caps.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.core.i18n import gettext as _
from app.entrypoints.bot_worker import tenant_logs as consumer
from app.modules.catalog.presentation.tg_master import catalog as cat
from app.modules.system import service as system_service
from app.modules.system.service import SystemSettingsService
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.domain.storage import StorageUnavailableError
from app.shared_kernel.presentation.telegram_text import utf16_len
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_catalog_service import TENANT, make_service
from tests.unit.test_catalog_single_price_dialog import (
    SinglePriceCatalog,
    _env,
    _to_create_prices,
)
from tests.unit.test_dialog_catalog import (
    FakeCatalog,
    _open_catalog,
    _placement,
    _product,
    _row,
    _snapshot,
)
from tests.unit.test_dialog_items import FakeItems, _unit
from tests.unit.test_dialog_stock_availability import _stock_value
from tests.unit.test_tenant_log_consumer import _channel, _message, _register
from tests.unit.test_tenant_log_moderation_mailing_media import (
    _STARTED,
    ACTOR,
    _FakePerm,
    _LogSpy,
    _mailing_envelope,
    _Result,
)
from tests.unit.test_tenant_log_wiring import FakeSession, Recorder

pytestmark = pytest.mark.req("R-III.1")

CURRENCIES = ("RUB", "USD", "EUR")
_NAV = {"Назад", "В меню"}
TENANT_LOG = UUID("11111111-1111-1111-1111-111111111111")


# --- catalog: ONE override price of ONE placement ------------------------------------------


def _placement_env(*, overrides: dict[str, Any] | None = None) -> tuple[Env, FakeCatalog, Any, Any]:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    sub = _row(tenant.id, name_i18n={"ru": "Романы"})
    fake.subcategories[sub.id] = sub
    placement = _placement(tenant.id, product.id, sub.id)
    for field, value in (overrides or {}).items():
        setattr(placement, field, value)
    fake.placements[placement.id] = placement
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    return env, fake, tenant, placement


async def _open_placement_prices(env: Env, tenant: Any) -> None:
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*Романы.*", regex=True)
    await env.press("Цены (override)")


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_placement_price_choice_then_one_price_saves_only_that_currency(
    currency: str,
) -> None:
    """Full cycle: «Цены (override)» -> currency choice (3 buttons, the current overrides, the
    shop heading) -> one price -> only the chosen override column is written -> the override
    price list."""
    env, fake, tenant, placement = _placement_env(overrides={"price_override_rub": Decimal("5")})
    await _open_placement_prices(env, tenant)
    buttons = env.buttons()
    for code in CURRENCIES:
        assert sum(code in b for b in buttons) == 1, (code, buttons)
    assert _NAV <= set(buttons)
    text = env.text()
    assert "<b>Магазин: Shop</b>" in text and "5" in text and text.count("—") == 2
    assert "три цены" not in text

    button = next(b for b in buttons if b.startswith(f"{currency} "))
    await env.press(button)
    text = env.text()
    assert currency in text and "-" in text and "<b>Магазин: Shop</b>" in text
    assert "три цены" not in text

    for bad in ("0", "-5", "abc", "1.2.3"):  # refused, nothing is written, the window stays
        await env.send(bad)
        assert fake.update_calls == []
        assert currency in env.text()
    assert "Некорректная цена" in env.text()  # the refusal is shown to the administrator

    await env.send(" 33 ")
    assert fake.update_calls == [{f"price_{currency.lower()}": Decimal("33")}]
    assert getattr(placement, f"price_override_{currency.lower()}") == Decimal("33")
    for other in set(CURRENCIES) - {currency}:
        # the other override columns are not touched (the pre-set RUB override stays)
        expected = Decimal("5") if other == "RUB" else None
        assert getattr(placement, f"price_override_{other.lower()}") == expected
    # back in the override price list of the placement, not on the card
    text = env.text()
    assert "Цены размещения (override). Выберите валюту" in text
    assert f"{currency}: 33" in text
    assert "Размещение:" not in text


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_placement_price_dash_resets_only_the_chosen_currency(currency: str) -> None:
    """«-» resets the override of the chosen currency only."""
    overrides = {"price_override_rub": Decimal("5"), "price_override_usd": Decimal("6")}
    env, fake, tenant, placement = _placement_env(overrides=overrides)
    await _open_placement_prices(env, tenant)
    await env.press(next(b for b in env.buttons() if b.startswith(currency)))
    await env.send("-")
    assert fake.update_calls == [{f"clear_price_{currency.lower()}": True}]
    for code in CURRENCIES:
        expected = None if code == currency else overrides.get(f"price_override_{code.lower()}")
        assert getattr(placement, f"price_override_{code.lower()}") == expected
    text = env.text()
    assert "Цены размещения (override). Выберите валюту" in text
    assert f"{currency}: —" in text
    assert "Размещение:" not in text


async def test_placement_price_back_returns_to_currency_choice_and_card() -> None:
    """«Назад»: price -> currency choice -> placement card; nothing is written."""
    env, fake, tenant, _ = _placement_env()
    await _open_placement_prices(env, tenant)
    await env.press(".*EUR.*", regex=True)
    assert "EUR" in env.text()
    await env.press("Назад")  # price -> currency choice
    for code in CURRENCIES:
        assert sum(code in b for b in env.buttons()) == 1
    await env.press("Назад")  # currency choice -> card
    assert "Размещение:" in env.text()
    assert fake.update_calls == []


def test_three_price_widgets_are_gone() -> None:
    """The three-price input of the placement overrides no longer exists."""
    assert not hasattr(cat, "_prices_factory") and not hasattr(cat, "_apply_prices_inner")
    assert not hasattr(cat, "prices_getter") and not hasattr(cat, "_three_prices_error")
    assert not hasattr(cat, "_prices_window") and not hasattr(cat, "_override_prices_factory")


# --- catalog: the create wizard and the read access ---------------------------------------


async def test_create_price_window_returns_to_price_step_when_currency_changed() -> None:
    """The shop currency changed between the prompt and the save: nothing is written, the
    price is asked again in the NEW currency (not the name step)."""
    tenant = _tenant("Shop", "shop-1")
    fake = SinglePriceCatalog(tenant.id, "RUB")
    env = _env(fake, tenant)
    await _to_create_prices(env, tenant)
    assert "RUB" in env.text()
    fake.currency = "USD"  # the shop currency was switched meanwhile
    env.settings[tenant.id].currency = "USD"
    await env.send("10")
    assert fake.create_calls == []
    assert "USD" in env.text() and "Введите цену" in env.text()
    assert "Введите название товара" not in env.text()
    await env.send("12")
    assert len(fake.create_calls) == 1
    assert fake.create_calls[0]["price_usd"] == Decimal("12")
    assert fake.create_calls[0]["price_rub"] is None
    assert "Товар: Новый товар" in env.text()


async def test_single_price_getter_denies_without_read_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No read access -> the one-price window is the «Нет доступа.» screen (like the currency
    choice getter), never an unhandled ``DomainError``."""

    async def denied(*args: Any, **kwargs: Any) -> str:
        raise DomainError("No access", code="permission_denied")

    monkeypatch.setattr(cat, "_shop_currency", denied)
    manager = SimpleNamespace(dialog_data={"price_mode": "create"}, middleware_data={})
    data = await cat.single_price_getter(manager)
    assert _("Нет доступа.") in data["text"]


async def test_create_product_locks_the_shop_currency_for_share() -> None:
    """The shop currency is read FOR SHARE inside the write transaction (the money-path
    pattern): the statement carries the read lock and precedes the product insert."""
    service = make_service()
    created: list[str] = []

    async def create(*args: Any, **kwargs: Any) -> Any:
        created.append("create")
        return SimpleNamespace(
            id=uuid4(),
            tenant_id=TENANT,
            name_i18n={"ru": "Товар"},
            description_i18n=None,
            media=None,
            is_unlimited=False,
            price_rub=Decimal("10"),
            price_usd=None,
            price_eur=None,
        )

    casted = cast(Any, service)
    casted.products.create.side_effect = create
    await service.create_product(501, TENANT, name="Товар", price_rub=Decimal("10"))
    stmt = cast(Any, casted.session.scalar.await_args_list[0].args[0])
    assert stmt._for_update_arg is not None and stmt._for_update_arg.read is True
    sql = str(stmt.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "tenant_settings" in sql and "FOR SHARE" in sql
    assert created == ["create"]


# --- catalog: the stock line of ``stock.view_own`` -----------------------------------------


async def test_card_stock_own_units_line_is_marked() -> None:
    """Only ``stock.view_own``: «В наличии: X / Y (ваши)» (a new text)."""
    tenant = _tenant("Shop", "shop-1")
    product = _product(tenant.id, "Товар")
    units = [_unit(tenant.id, product.id, description=f"u{i}") for i in range(3)]
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    catalog.products[product.id] = product
    for unit in units:
        items.units[unit.id] = unit
    items.own_only = True
    base = _snapshot(tenant)
    snapshot = replace(
        base,
        role_permissions={
            **base.role_permissions,
            "stock.view_own": frozenset({"admin"}),
            "stock.view": frozenset(),
        },
    )
    env = Env(snapshot, tenants=[tenant], catalog_service=catalog, items_service=items)
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(".*Shop.*", regex=True)
    await env.press(".*Каталог.*", regex=True)
    await env.press("Товары")
    await env.press(".*Товар.*", regex=True)
    assert _stock_value(env.text()) == "3 / 3 (ваши)"


# --- system: the global moderation log ---------------------------------------------------------


class _TenantsSession(FakeSession):
    """``execute`` answers the tenants query with ``(id, name)`` rows and the actor query
    with one ``(username, telegram_id)`` row; ``rollbacks`` counts the log rollbacks."""

    def __init__(self, tenants: list[Any]) -> None:
        super().__init__()
        self._tenants = [(t.id, t.name) for t in tenants]
        self.rollbacks = 0

    async def execute(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        rows = self._tenants if "tenants.name" in str(stmt) else [("owner", ACTOR)]
        return _Result(rows)

    async def rollback(self) -> None:
        self.rollbacks += 1


class _FailingRecorder(Recorder):
    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self.error = error

    async def publish(self, session: Any, **kwargs: Any) -> bool:
        if self.error is not None:
            raise self.error
        return await super().publish(session, **kwargs)


def _global_service(rec: Recorder, tenants: list[Any]) -> tuple[SystemSettingsService, AsyncMock]:
    service = SystemSettingsService(cast(Any, _TenantsSession(tenants)), _FakePerm())  # type: ignore[arg-type]
    cast(Any, service)._tenant_log = rec
    change = AsyncMock(return_value=SimpleNamespace(global_requires_moderation=True))
    cast(Any, service)._change = change
    cast(Any, service)._publish = AsyncMock()
    return service, change


async def test_global_moderation_log_with_zero_shops_publishes_nothing() -> None:
    rec = Recorder()
    service, change = _global_service(rec, [])
    await service.set_global_requires_moderation(ACTOR, True)
    assert change.await_count == 1 and rec.calls == []
    session = cast(_TenantsSession, service._session)
    assert session.commits == 0 and session.rollbacks == 0


async def test_global_moderation_log_failure_is_a_warning_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing event append: the log transaction is rolled back, ONE warning
    ``global_moderation_log_failed``; the switch succeeds and the setting stays stored."""
    rec = _FailingRecorder(error=RuntimeError("outbox down"))
    tenants = [SimpleNamespace(id=uuid4(), name="A"), SimpleNamespace(id=uuid4(), name="B")]
    service, change = _global_service(rec, tenants)
    spy = _LogSpy()
    monkeypatch.setattr(system_service, "_log", spy)
    await service.set_global_requires_moderation(ACTOR, True)  # no exception
    assert change.await_count == 1
    assert spy.has("warning", "global_moderation_log_failed")
    session = cast(_TenantsSession, service._session)
    assert session.rollbacks == 1 and session.commits == 0


async def test_global_moderation_log_select_failure_never_breaks_the_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure of the tenant / actor SELECT of the log append (inside the guard): no
    exception reaches the administrator, the rollback is attempted (its own failure is
    suppressed too), ONE warning ``global_moderation_log_failed``."""

    class _SelectFailingSession(_TenantsSession):
        def __init__(self, tenants: list[Any], *, fails_on: str, rollback_error: bool) -> None:
            super().__init__(tenants)
            self._fails_on = fails_on
            self._rollback_error = rollback_error

        async def execute(self, stmt: Any) -> Any:
            if self._fails_on in str(stmt):
                raise RuntimeError(f"{self._fails_on} unavailable")
            return await super().execute(stmt)

        async def rollback(self) -> None:
            self.rollbacks += 1
            if self._rollback_error:
                raise RuntimeError("connection closed")

    tenant = SimpleNamespace(id=uuid4(), name="A")
    for fails_on, rollback_error in (("tenants.name", False), ("telegram_user_id", True)):
        # The actor SELECT is reached only when the tenant SELECT returned a shop.
        session = _SelectFailingSession([tenant], fails_on=fails_on, rollback_error=rollback_error)
        service = SystemSettingsService(cast(Any, session), _FakePerm())  # type: ignore[arg-type]
        cast(Any, service)._tenant_log = Recorder()
        change = AsyncMock(return_value=SimpleNamespace(global_requires_moderation=True))
        cast(Any, service)._change = change
        cast(Any, service)._publish = AsyncMock()
        spy = _LogSpy()
        monkeypatch.setattr(system_service, "_log", spy)
        await service.set_global_requires_moderation(ACTOR, True)  # no exception
        assert change.await_count == 1
        assert spy.has("warning", "global_moderation_log_failed")
        assert session.rollbacks == 1 and session.commits == 0
        assert cast(Recorder, service._tenant_log).calls == []


async def test_global_moderation_log_reads_only_id_and_name() -> None:
    """The tenants query selects ``id`` / ``name`` of the active, not deleted shops only and
    the payload carries the name."""
    rec = Recorder()
    first, second = SimpleNamespace(id=uuid4(), name="A"), SimpleNamespace(id=uuid4(), name="B")
    service, _ = _global_service(rec, [first, second])
    await service.set_global_requires_moderation(ACTOR, True)
    assert sorted((c["tenant_id"], c["payload"]["shop_name"]) for c in rec.calls) == sorted(
        [(first.id, "A"), (second.id, "B")]
    )
    sql = str(cast(Any, service)._session.statements[0].compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "tenants.id, tenants.name" in sql and "tenants.slug" not in sql
    assert "tenants.is_active IS true" in sql and "tenants.is_deleted IS false" in sql


# --- bot worker: mailing media caps ------------------------------------------------------------


def _storage(data: bytes | None = b"", *, error: Exception | None = None) -> Any:
    storage = AsyncMock()

    async def get(key: str) -> bytes:
        if error is not None:
            raise error
        return data or b""

    storage.get.side_effect = get
    return storage


async def test_mailing_media_storage_outage_warns_and_sends_text_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A storage timeout / outage (``StorageUnavailableError``) is a warning
    ``tenant_log_media_unavailable`` + the text without the media; the event is not failed."""
    storage = _storage(error=StorageUnavailableError(_STARTED["media_ref"]))
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT_LOG] = _channel()
    spy = _LogSpy()
    monkeypatch.setattr(consumer, "_log", spy)
    await h.handle(_mailing_envelope(dict(_STARTED)), _message())
    assert spy.has("warning", "tenant_log_media_unavailable")
    h.bot.send_message.assert_awaited_once()
    h.bot.send_photo.assert_not_awaited()


async def test_mailing_media_over_20mb_warns_and_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cap of ONE mailing media file (bot-worker memory): a bigger file is a warning
    ``tenant_log_media_too_large`` and no media; the limit itself is accepted."""
    limit = consumer.TENANT_LOG_MEDIA_MAX_BYTES
    assert limit == 20 * 1024 * 1024
    spy = _LogSpy()
    monkeypatch.setattr(consumer, "_log", spy)
    payload = dict(_STARTED)
    assert await consumer.load_mailing_media(_storage(b"x" * (limit + 1)), payload) == []
    assert spy.has("warning", "tenant_log_media_too_large")
    assert len(await consumer.load_mailing_media(_storage(b"x" * limit), payload)) == 1


async def test_mailing_media_caption_exactly_1024_utf16_units_stays_a_caption() -> None:
    """The caption boundary is 1024 UTF-16 code units: 512 surrogate pairs fit (one caption),
    one more unit does not (text first, then the media without a caption)."""
    media = await consumer.load_mailing_media(_storage(b"img"), dict(_STARTED))
    assert len(media) == 1
    emoji = "\U0001f600"  # 2 UTF-16 code units
    assert utf16_len(emoji * 512) == 1024
    plan = consumer.build_plan(emoji * 512, media)
    assert plan.caption == emoji * 512 and plan.texts == []
    plan = consumer.build_plan(emoji * 512 + "a", media)
    assert plan.caption is None and plan.texts


def test_mailing_media_animation_and_document_use_their_senders() -> None:
    """``animation`` / ``document`` of a ``mailing_started`` event go through their own sender."""
    assert consumer._MEDIA_SENDERS["animation"] == "send_animation"
    assert consumer._MEDIA_SENDERS["document"] == "send_document"
