"""Dialog states of the billing settings (task-09 + task-01a/b)."""

from aiogram.fsm.state import State, StatesGroup

__all__ = ["AdjustmentSG", "BillingSG", "BinancePlatformSG", "BinanceOpsSG"]


class BillingSG(StatesGroup):
    providers = State()
    menu = State()
    url_input = State()
    store_input = State()
    key_input = State()
    secret_input = State()
    fee_input = State()
    #: task-01d: quick top-up presets of the shop (client bot).
    quick_amounts = State()


class BinancePlatformSG(StatesGroup):
    """Platform Binance credentials - superuser only (task-01b, decision 4a)."""

    menu = State()
    key_input = State()
    secret_input = State()
    rub_input = State()
    eur_input = State()


class AdjustmentSG(StatesGroup):
    """Owner-only manual balance correction (follow-up W2)."""

    tenants = State()
    customer_input = State()
    direction = State()
    amount_input = State()
    reason_input = State()
    payment_input = State()
    confirm = State()
    result = State()


class BinanceOpsSG(StatesGroup):
    """Owner-only Binance operations (task-01c, decision 6a)."""

    menu = State()
    allowlist = State()
    allowlist_input = State()
    allowlist_entry = State()
    withdraw_coin = State()
    withdraw_address = State()
    withdraw_amount = State()
    withdraw_confirm = State()
    redeem_list = State()
    redeem_confirm = State()
    redeem_all_confirm = State()
    convert_coin = State()
    convert_amount = State()
    convert_confirm = State()
    balances = State()
    result = State()
