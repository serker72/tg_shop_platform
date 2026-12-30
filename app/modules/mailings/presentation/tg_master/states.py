from aiogram.fsm.state import State, StatesGroup


class MailingButtonsSG(StatesGroup):
    list = State()
    create_label = State()
    create_type = State()
    create_target = State()
    card = State()
    confirm_delete = State()


class MailingsSG(StatesGroup):
    menu = State()
    send_menu = State()
    list = State()
    report = State()
    create_text = State()
    create_media = State()
    create_buttons = State()
    create_bot = State()
    preview = State()
    confirm_delete = State()


__all__ = ["MailingButtonsSG", "MailingsSG"]
