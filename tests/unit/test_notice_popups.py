"""BF2 P2: every outcome of a button press pops up (an alert for a refusal, a toast for a
success); a text input keeps the notice as its only channel. The popups are recorded by the
shared ``PopupRecorderBot`` of the Master Bot harness."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

from app.core.i18n import gettext
from tests.unit._master_bot_env import SUPER, VIEWER, Env, PopupRecorderBot, _tenant


async def _open_card(shop: Any) -> tuple[Env, PopupRecorderBot, SimpleNamespace]:
    bot = PopupRecorderBot()
    control = SimpleNamespace(count_for_tenant=AsyncMock(return_value=0), stop_tenant=AsyncMock())
    env = Env(SUPER, [shop], bot=bot, bot_control_service=control)
    await env.start()
    await env.press("Магазины")
    return env, bot, control


async def test_forged_card_button_of_a_deleted_shop_alerts() -> None:
    """«Лог-каналы» is hidden for a deleted shop; a forged ``callback_data`` gets the notice and
    a modal alert."""
    shop = _tenant("Shop A", "shop-a", deleted=True)
    env, bot, _control = await _open_card(shop)
    await env.press("Удалённые")
    await env.press(f"{shop.name} ({shop.slug})")
    # task-01b: «Восстановить»/«Лог-каналы» live in «⚙️ Управление» of the deleted shop card.
    assert "Управление" in env.buttons() and "Лог-каналы" not in env.buttons()
    await env.press(".*Управление.*", regex=True)
    assert "Восстановить" in env.buttons()
    await env.forge("t_manage_back", "t_manage_back", "t_log_channels")
    assert bot.popups == [("Нет доступа.", True)]
    assert "Нет доступа." in env.text()


async def test_text_input_success_sends_nothing_and_buttons_toast() -> None:
    shop = cast(Any, _tenant("Shop A", "shop-a"))
    env, bot, control = await _open_card(shop)
    await env.press(f"{shop.name} ({shop.slug})")
    await env.press(".*Управление.*", regex=True)  # task-01b: inside «⚙️ Управление»
    await env.press("Имя")
    await env.send("Shop B")
    assert shop.name == "Shop B" and bot.popups == []  # a valid text input: no popup, no reply
    assert bot.replies == []
    await env.press(".*Управление.*", regex=True)  # task-01b: inside «⚙️ Управление»
    await env.press("Настройки")
    await env.press(r".*Магазин открыт", regex=True)  # a Select row: mutate -> a toast
    assert bot.popups == [("Готово.", False)] and "Готово." in env.text()
    await env.press("Назад")  # settings -> «⚙️ Управление» (review F10)
    await env.press("Деактивировать")
    await env.press("Да")
    control.stop_tenant.assert_awaited_once()  # the shop bots are stopped together with the shop
    assert bot.popups == [("Готово.", False), ("Готово.", False)]  # the toggle and the deactivate
    assert shop.is_active is False and "Готово." in env.text()


async def test_main_menu_forged_section_is_an_alert() -> None:
    """The main menu re-checks the section rights (``when`` only hides a button): a forged
    hidden section gets a modal alert, the menu stays (BF2 addendum, entrypoint scope)."""
    from app.entrypoints.master_bot import menu
    from app.entrypoints.master_bot.texts import Texts

    visible = menu.visible_sections(VIEWER)
    shown = next(s for s in menu._SECTION_DIALOGS if visible.get(s))
    hidden = next(s for s in menu._SECTION_DIALOGS if not visible.get(s))
    bot = PopupRecorderBot()
    env = Env(VIEWER, bot=bot)
    await env.start()
    await env.forge(shown, shown, hidden)
    assert bot.popups == [(Texts.no_access(), True)]


STOP_WARNING = gettext(
    "Магазин деактивирован, но остановка ботов не подтверждена — "
    "боты будут остановлены воркером автоматически."
)


async def test_warning_after_mutate_alerts_once_with_its_own_text() -> None:
    """A1/A2: «Готово.» + a warning appended to the notice -> ONE popup, and it carries the
    added warning text only (a compound notice would be cut at 200 characters)."""
    shop = cast(Any, _tenant("Shop A", "shop-a"))
    env, bot, control = await _open_card(shop)
    control.stop_tenant.side_effect = RuntimeError("bot worker down")
    await env.press(f"{shop.name} ({shop.slug})")
    await env.press(".*Управление.*", regex=True)  # task-01b: inside «⚙️ Управление»
    await env.press("Деактивировать")
    await env.press("Да")
    assert bot.popups == [(STOP_WARNING, True)]
    assert f"Готово.\n{STOP_WARNING}" in env.text()  # the window keeps the whole notice
