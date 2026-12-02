"""Master bot process entrypoint: ``python -m app.entrypoints.master_bot``."""

import asyncio

from app.core.process import run_service
from app.entrypoints.master_bot.app import TELEGRAM_READINESS, master_bot_component
from app.modules.bot_manager.worker import WORKER_HEARTBEAT


def main() -> None:
    asyncio.run(
        run_service(
            "master_bot",
            components=(master_bot_component,),
            # Q20: a missing worker beat degrades readiness, never fails it.
            heartbeats={WORKER_HEARTBEAT: False},
            # Not ready until getMe succeeded (Telegram/proxy reachable).
            readiness=(TELEGRAM_READINESS,),
        )
    )


if __name__ == "__main__":
    main()
