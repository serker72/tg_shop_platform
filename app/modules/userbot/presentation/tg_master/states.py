from aiogram.fsm.state import State, StatesGroup


class UserbotSG(StatesGroup):
    tenants = State()
    sessions = State()
    session_card = State()
    phone_input = State()
    code_input = State()
    password_input = State()
    mailings = State()
    mailing_card = State()
    edit_text = State()
    edit_chats = State()
    edit_schedule = State()
    create_chats = State()
    create_text = State()
    create_media = State()
    create_schedule = State()
    preview = State()
    confirm_delete_session = State()
    confirm_delete_mailing = State()


class UserbotPlatformSG(StatesGroup):
    menu = State()
    id_input = State()
    hash_input = State()


__all__ = ["UserbotPlatformSG", "UserbotSG"]
