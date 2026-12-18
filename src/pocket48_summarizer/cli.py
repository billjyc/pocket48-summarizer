from __future__ import annotations

import logging

import uvicorn

from . import logsafe
from .app import create_app
from .config import Settings


def main() -> None:
    logsafe.install(logging.INFO)
    settings = Settings()
    uvicorn.run(
        create_app(settings),
        host=settings.app_host,
        port=settings.app_port,
        limit_concurrency=settings.web_concurrency_limit,
        log_level="info",
    )


if __name__ == "__main__":
    main()
