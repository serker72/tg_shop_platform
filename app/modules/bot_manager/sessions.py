"""Re-export of the shared bot session factory (task 13b, T5-a).

The implementation lives in ``app.shared_kernel.infrastructure.telegram_session`` so
other modules (mailings delivery in ``bot_worker``) reuse it without importing a foreign
module (shared-kernel rule). This module stays as the historical import path of
``bot_manager`` and its tests.
"""

from __future__ import annotations

from app.core.proxy_url import mask_proxy_url
from app.shared_kernel.infrastructure.telegram_session import (
    BOT_SESSION_CONNECTION_LIMIT,
    build_bot_session,
)

__all__ = ["BOT_SESSION_CONNECTION_LIMIT", "build_bot_session", "mask_proxy_url"]
