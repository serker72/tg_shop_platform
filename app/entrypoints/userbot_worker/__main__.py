"""Userbot worker process entrypoint: ``python -m app.entrypoints.userbot_worker``."""

import asyncio

from app.core.process import run_service
from app.entrypoints.userbot_worker.app import userbot_worker_component


def main() -> None:
    asyncio.run(
        run_service(
            "userbot_worker",
            components=(userbot_worker_component,),
            # Non-critical heartbeat: a missing beat degrades metrics, never readiness.
            heartbeats={"userbot_worker": False},
        )
    )


if __name__ == "__main__":
    main()
