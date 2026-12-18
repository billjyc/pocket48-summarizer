from __future__ import annotations

import asyncio
import logging
import signal
from pathlib import Path

from . import logsafe
from .config import Settings
from .db import Database
from .errors import ConfigurationError
from .mobile.api import create_mobile_service
from .repository import JobRepository
from .services import build_services

log = logging.getLogger(__name__)


def _write_ready(path: Path, value: str) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(path)


def _remove_ready(path: Path, value: str) -> None:
    try:
        if path.read_text(encoding="utf-8") == value:
            path.unlink(missing_ok=True)
    except OSError:
        pass


async def _run_mobile_worker(settings: Settings) -> None:
    """Run MobileWorker only, using the same configuration path as the API."""
    if not settings.mobile_api_enabled:
        raise ConfigurationError(
            "MOBILE_API_ENABLED must be true to start the mobile worker"
        )
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    try:
        service = create_mobile_service(settings, database)
    except ValueError as exc:
        raise ConfigurationError(
            f"Invalid mobile worker configuration: {exc}"
        ) from exc
    worker = service.worker
    if worker is None:
        raise ConfigurationError(
            "MobileWorker requires MOBILE_OSS_VERIFIED=true with verified OSS configuration"
        )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop_event.set)

    ready_path = settings.mobile_worker_ready_path
    ready_value = str(Path.cwd().resolve())
    ready_written = False
    stop_waiter: asyncio.Task | None = None
    worker_waiter: asyncio.Task | None = None
    try:
        await worker.start()
        if not stop_event.is_set():
            _write_ready(ready_path, ready_value)
            ready_written = True
            stop_waiter = asyncio.create_task(stop_event.wait())
            worker_waiter = asyncio.create_task(worker.wait())
            done, _ = await asyncio.wait(
                {stop_waiter, worker_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if worker_waiter in done:
                await worker_waiter
                raise RuntimeError("MobileWorker task exited unexpectedly")
    finally:
        if ready_written:
            _remove_ready(ready_path, ready_value)
        await worker.stop()
        for waiter in (stop_waiter, worker_waiter):
            if waiter is not None and not waiter.done():
                waiter.cancel()
        pending = [
            waiter
            for waiter in (stop_waiter, worker_waiter)
            if waiter is not None
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def _run_legacy_worker(settings: Settings, *, start_mobile: bool) -> None:
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = JobRepository(database)
    services = build_services(
        settings,
        repository,
        include_clipper=False,
    )
    if services.worker is None:
        raise RuntimeError("Worker service was not configured")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop_event.set)

    if start_mobile:
        services.configure_mobile(settings)
    await services.worker.start()
    if start_mobile and services.mobile and services.mobile.worker:
        await services.mobile.worker.start()
    if services.annual_report_worker is not None:
        await services.annual_report_worker.start()
    if services.flip_report_worker is not None:
        await services.flip_report_worker.start()
    ready_value = str(Path.cwd().resolve())
    ready_written = False
    stop_waiter: asyncio.Task | None = None
    worker_waiter: asyncio.Task | None = None
    try:
        _write_ready(settings.worker_ready_path, ready_value)
        ready_written = True
        stop_waiter = asyncio.create_task(stop_event.wait())
        worker_waiter = asyncio.create_task(services.worker.wait())
        done, _ = await asyncio.wait(
            {stop_waiter, worker_waiter},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if worker_waiter in done:
            await worker_waiter
            raise RuntimeError("Worker task exited unexpectedly")
    finally:
        if ready_written:
            _remove_ready(settings.worker_ready_path, ready_value)
        await services.close()
        for waiter in (stop_waiter, worker_waiter):
            if waiter is not None and not waiter.done():
                waiter.cancel()
        pending = [
            waiter
            for waiter in (stop_waiter, worker_waiter)
            if waiter is not None
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def run_worker(
    settings: Settings | None = None, *, mode: str | None = None
) -> None:
    settings = settings or Settings()
    selected = mode or settings.worker_mode
    if selected == "mobile":
        await _run_mobile_worker(settings)
        return
    await _run_legacy_worker(settings, start_mobile=selected == "all")


def _execute(run) -> None:
    logsafe.install(logging.INFO)
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        return
    except Exception as exc:
        detail = getattr(exc, "code", None) or str(exc) or "unknown error"
        log.error("Worker startup failed: %s: %s", type(exc).__name__, detail)
        raise SystemExit(1) from exc


def main() -> None:
    _execute(lambda: run_worker())


def main_mobile() -> None:
    _execute(lambda: run_worker(mode="mobile"))


if __name__ == "__main__":
    main()
