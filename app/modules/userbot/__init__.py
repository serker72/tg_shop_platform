"""Userbot external group notifications (milestone III, task-03).

Bounded context: tenant Telethon sessions (1:1 dedicated userbot proxy), group
mailings with frequency/jitter scheduling, platform-level Telegram api
credentials. Delivery runs only in the isolated ``userbot_worker`` entrypoint.
"""
