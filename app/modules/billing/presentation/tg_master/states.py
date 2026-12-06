"""Dialog states of the billing settings (task-09 + task-01a/b)."""

from aiogram.fsm.state import State, StatesGroup

__all__ = ["BillingSG", "BinancePlatformSG"]


class BillingSG(StatesGroup):
    menu = State()
    url_input = State()
    store_input = State()
    key_input = State()
    secret_input = State()
    fee_input = State()


class BinancePlatformSG(StatesGroup):
    """Platform Binance credentials - superuser only (task-01b, decision 4a)."""

    menu = State()
    key_input = State()
    secret_input = State()
    rub_input = State()
    eur_input = State()
