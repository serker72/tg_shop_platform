"""Customer mailings of a shop (task 13b, R-II.19 / S-II.18).

Button templates, mailing constructor with a frozen buttons snapshot, atomic launch via
the shared transactional outbox (queue ``bot.mailings``) and delivery by ``bot_worker``.
"""
