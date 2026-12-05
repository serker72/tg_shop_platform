"""Dialog states of the BTCPay settings (task-09)."""

from aiogram.fsm.state import State, StatesGroup

__all__ = ["BillingSG"]


class BillingSG(StatesGroup):
    menu = State()
    url_input = State()
    store_input = State()
    key_input = State()
    secret_input = State()
    fee_input = State()
