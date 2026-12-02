from aiogram.fsm.state import State, StatesGroup


class BotsSG(StatesGroup):
    list = State()
    add_instruction = State()
    add_token = State()
    card = State()
    replace_token = State()
    confirm = State()


class ProxiesSG(StatesGroup):
    types = State()
    list = State()
    card = State()
    add_purpose = State()  # Legacy state name persisted by aiogram-dialog in Redis.
    add_label = State()
    add_capacity = State()
    add_url = State()
    edit_purpose = State()
    edit_capacity = State()
    confirm = State()


__all__ = ["BotsSG", "ProxiesSG"]
