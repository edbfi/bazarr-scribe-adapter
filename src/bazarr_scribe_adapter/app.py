"""Litestar application and the existing python -m operator entry point."""

import asyncio
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from litestar import Litestar
from litestar_granian import GranianPlugin

from bazarr_scribe_adapter.automation.service import run
from bazarr_scribe_adapter.cli import main
from bazarr_scribe_adapter.gateway.routes import (
    asr,
    detect_language,
    empty_error,
    healthz,
    status,
    unsupported_options,
)
from bazarr_scribe_adapter.settings import configure_logging, load_settings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_ = os.umask(0o077)


@asynccontextmanager
async def lifespan(_app: Litestar) -> AsyncGenerator[None]:
    configure_logging()
    config = load_settings()
    if not config.instances:
        yield
        return
    async with asyncio.TaskGroup() as tasks:
        worker = tasks.create_task(run(config))
        try:
            yield
        finally:
            _ = worker.cancel()


app = Litestar(
    lifespan=[lifespan],
    route_handlers=[unsupported_options, status, healthz, detect_language, asr],
    plugins=[GranianPlugin()],
    exception_handlers={404: empty_error, 405: empty_error},
    openapi_config=None,
    logging_config=None,
)


if __name__ == "__main__":
    main()
