"""The web GUI's FastAPI app: the per-area routers (system, record, cameras,
save, ws), the static and plugin mounts, and the lifespan's background loops.

The HTTP handlers are sync `def`: FastAPI runs them in its thread pool, so
blocking SDK, serial and filesystem calls never stall the WebSocket's loop.
"""

import asyncio
import contextlib
import ipaddress
import logging
import os
import signal
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.websockets import WebSocketClose

import octacam
from octacam import config_writer
from octacam.config import OctacamConfig
from octacam.controller import RecordingController
from octacam.web import cameras, record, save, system, users, ws
from octacam.web.hub import Hub
from octacam.web.preview import preview_loop
from octacam.web.state import AppState

log = logging.getLogger("octacam")

STATIC_DIR = Path(__file__).parent / "static"


class _NoCacheStaticFiles(StaticFiles):
    """Static files with `Cache-Control: no-cache`: the assets are unversioned,
    so a reload must revalidate (ETags still make an unchanged file a cheap 304).
    """

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


NOT_OWN_PAGE = (
    "octacam answers only its own page, opened at the address it printed. To reach it "
    "under another name (a shared tunnel, a proxy), start `octacam gui` with --host."
)


def is_loopback(host: str) -> bool:
    """Whether a `Host` header names this machine to itself."""
    try:
        name = urlsplit(f"//{host}").hostname or ""
        return name == "localhost" or ipaddress.ip_address(name).is_loopback
    except ValueError:  # another name, or no host at all
        return False


class _OwnPagesOnly:
    """ASGI middleware refusing what another web page sends. A browser lets any
    page POST here and open the WebSocket (so stop a take, or watch the cameras),
    but names that page in `Origin`; without one it is no page (curl, a script).
    `loopback`: the server is bound to this machine alone, so another `Host` is a
    foreign domain name pointed at it (or a tunnel or proxy, which needs `--host`).
    """

    def __init__(self, app, loopback: bool):
        self.app = app
        self.loopback = loopback
        self._told: set[tuple[str, str | None]] = set()  # the refusals logged

    def _is_own(self, host: str, origin: str | None) -> bool:
        if origin is not None and origin.lower().split("://")[-1] != host:
            return False
        return not self.loopback or is_loopback(host)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] in ("http", "websocket"):
            headers = Headers(scope=scope)
            host, origin = headers.get("host", "").lower(), headers.get("origin")
            if not self._is_own(host, origin):
                if (host, origin) not in self._told and len(self._told) < 20:
                    self._told.add((host, origin))
                    log.warning(
                        "Refused a request for %r from the page %r: %s",
                        host,
                        origin or "(none)",
                        NOT_OWN_PAGE,
                    )
                refuse = (
                    PlainTextResponse(NOT_OWN_PAGE, 403)
                    if scope["type"] == "http"
                    else WebSocketClose(1008)
                )
                await refuse(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _default_shutdown() -> None:
    """SIGINT ourselves: uvicorn shuts down gracefully, then cli.gui's `finally`
    releases the hardware.
    """
    os.kill(os.getpid(), signal.SIGINT)


def create_app(
    controller: RecordingController,
    config: OctacamConfig,
    shutdown_callback: Callable[[], None] = _default_shutdown,
    user: str | None = None,
    sets: Sequence[str] = (),
    loopback: bool = False,
) -> FastAPI:
    """The GUI's app for `controller`, serving the plugins it was built with
    and saving to its config dir. *user* (`--user`) is chosen at start, else
    the last user of this rig on this machine. *sets*: the launch's `--set`
    overrides, already in *config*, which a save and choosing a user keep.
    *loopback*: the server listens on this machine alone (see `_OwnPagesOnly`).
    """
    config_dir = str(controller.config_dir or "")
    hub = Hub()
    plugins = controller.plugins
    plugins.attach(broadcast=hub.publish)
    # Resolved once, so the mounts and /api/system agree on which plugins have a UI.
    plugin_web: dict[str, Path] = {}
    for p in plugins.plugins:
        if p.web_dir is None:
            continue
        if not p.web_dir.is_dir():
            log.warning(
                "Plugin %r: web_dir %s does not exist; skipping", p.name, p.web_dir
            )
            continue
        plugin_web[p.name] = p.web_dir
    state = AppState(
        controller,
        hub,
        config,
        config_dir,
        raw_config=config_writer.load_raw_config(config_dir) if config_dir else {},
        plugin_web=plugin_web,
        sets=tuple(sets),
    )
    users.choose_initial_user(state, user)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        hub.loop = asyncio.get_running_loop()
        controller.add_listener(hub.publish)
        interval = max(state.config.gui.display_refresh_interval_ms, 10) / 1000
        tasks = [
            asyncio.create_task(preview_loop(hub, controller, interval)),
            asyncio.create_task(ws.telemetry_loop(hub, controller)),
            asyncio.create_task(ws.jobs_loop(state)),
        ]
        yield
        for task in tasks:
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*tasks)
        state.remember_folder()

    app = FastAPI(title="octacam", version=octacam.__version__, lifespan=lifespan)
    app.state.app_state = state  # read by cli.gui
    app.add_middleware(_OwnPagesOnly, loopback=loopback)
    # GUI load never waits on the PyPI check.
    threading.Thread(
        target=state.refresh_update_notice,
        name="octacam-update-check",
        daemon=True,
    ).start()

    app.include_router(system.router(state, shutdown_callback))
    app.include_router(record.router(state))
    app.include_router(cameras.router(state))
    app.include_router(save.router(state))
    app.include_router(users.router(state))
    app.include_router(ws.router(state))
    # Plugin REST routes, registered before the "/" catch-all.
    for plugin in plugins.plugins:
        router = plugin.api_router()
        if router is not None:
            app.include_router(router)

    # Before the "/" catch-all, whose html=True fallback would answer a /plugins/
    # path with index.html (not runnable as a module). No html=True here, so a
    # missing plugin asset 404s.
    for name, adir in state.plugin_web.items():
        app.mount(
            f"/plugins/{name}",
            _NoCacheStaticFiles(directory=adir),
            name=f"plugin-{name}",
        )

    if STATIC_DIR.is_dir():
        app.mount(
            "/", _NoCacheStaticFiles(directory=STATIC_DIR, html=True), name="static"
        )

    return app
