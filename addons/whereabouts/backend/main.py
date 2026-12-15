"""Entrypoint: dual listeners (UI on 8099, ingestion on 8125) + finalisation worker.

Run with `python -m backend.main`. Both listeners share one async runtime (engine, session
factory, WebSocket broadcaster, device state cache, zone sync), so the ingestion listener is
never separately routable to the UI and vice versa.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import threading

import uvicorn

from .config import load_settings
from .db import run_migrations
from .ingest_api import create_ingest_app
from .recovery import recover_trips
from .runtime import Runtime
from .ui_api import create_ui_app
from .worker import worker_loop

log = logging.getLogger("whereabouts")


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)


async def _serve(rt: Runtime) -> None:
    settings = rt.settings
    ui_app = create_ui_app(rt)
    ingest_app = create_ingest_app(rt)
    ui_server = uvicorn.Server(
        uvicorn.Config(
            ui_app,
            host=settings.host,
            port=settings.ui_port,
            log_level="info",
            access_log=False,
            # The UI listener's only access control is the HA Ingress source allow-list
            # (backend.ui_api.IngressSourceGuard). Trusting X-Forwarded-For would let a
            # local process spoof 172.30.32.2, so the real socket peer is always used.
            proxy_headers=False,
        )
    )
    ingest_server = uvicorn.Server(
        uvicorn.Config(
            ingest_app,
            host=settings.host,
            port=settings.ingest_port,
            log_level="info",
            access_log=False,
        )
    )
    stop_event = asyncio.Event()

    def _request_stop(*_args) -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except (NotImplementedError, RuntimeError):  # Windows
            pass
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _request_stop)
            except (ValueError, AttributeError, OSError):  # pragma: no cover
                pass

    worker_task = asyncio.create_task(worker_loop(rt), name="finalisation-worker")
    servers = [
        asyncio.create_task(ui_server.serve(), name="ui-listener"),
        asyncio.create_task(ingest_server.serve(), name="ingest-listener"),
    ]
    try:
        # Stop when a signal arrives or either listener dies unexpectedly (also blocks
        # indefinitely when there is no signal handler, e.g. under some Windows shells).
        watchers = [asyncio.create_task(stop_event.wait(), name="stop-watch")]
        watchers += [asyncio.create_task(_watch(server_task)) for server_task in servers]
        await asyncio.wait(watchers, return_when=asyncio.FIRST_COMPLETED)
        for watcher in watchers:
            watcher.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
    finally:
        ui_server.should_exit = True
        ingest_server.should_exit = True
        worker_task.cancel()
        for task in servers:
            task.cancel()
        await asyncio.gather(worker_task, *servers, return_exceptions=True)


async def _watch(task: asyncio.Task) -> None:
    try:
        await task
    except asyncio.CancelledError:  # pragma: no cover
        raise
    except Exception:  # pragma: no cover
        return
    log.warning("listener %s exited", task.get_name())


def main() -> None:
    configure_logging()
    settings = load_settings()
    log.info(
        "Whereabouts starting (db=%s ui=%s ingest=%s)",
        settings.db_path,
        settings.ui_port,
        settings.ingest_port,
    )
    run_migrations(settings.db_path)
    rt = Runtime(settings)
    try:
        asyncio.run(_run(rt))
    except KeyboardInterrupt:  # pragma: no cover
        pass


async def _run(rt: Runtime) -> None:
    await rt.start_valhalla()
    await rt.start_zone_sync()
    await recover_trips(rt)
    try:
        await _serve(rt)
    finally:
        await rt.close()


if __name__ == "__main__":
    main()
