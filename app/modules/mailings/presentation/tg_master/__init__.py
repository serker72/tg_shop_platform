"""Master Bot dialogs of the mailings module (tenant-scoped, task 13b)."""

from app.modules.mailings.presentation.tg_master.buttons import buttons_dialog
from app.modules.mailings.presentation.tg_master.mailings import mailings_dialog
from app.modules.mailings.presentation.tg_master.states import MailingButtonsSG, MailingsSG

__all__ = ["MailingButtonsSG", "MailingsSG", "buttons_dialog", "mailings_dialog"]
