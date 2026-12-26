"""Users and readiness routes: the rig's users (pick, add, suggested paths)
and the Record tab's "Ready?" checks.
"""

from __future__ import annotations

import dataclasses
import functools
import os
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import Field, field_validator

from octacam import users as users_mod
from octacam.config import USER_INITIALS_RE, RecordingSettings
from octacam.disk_space import free_bytes, nearest_existing
from octacam.web.background import Scans, answer_or_504
from octacam.web.state import AppState, StrictModel


class SelectUserRequest(StrictModel):
    initials: str = ""  # "" for no user


class NewUserRequest(StrictModel):
    initials: str
    name: str = ""
    transfer_directory: str = ""
    plugins: dict[str, dict[str, str]] = Field(default_factory=dict)

    @field_validator("initials")
    @classmethod
    def _initials(cls, value: str) -> str:
        value = value.strip().upper()
        if not USER_INITIALS_RE.match(value):
            raise ValueError("initials are 2 to 4 capital letters, like MD")
        return value


# What reads a disk or a share (a check, or the scan of the NAS for people not set
# up as users yet) runs in the background and is kept this long. A request waits
# for it at most this long; the strip then says that a check still runs, and names
# it once it has not answered for HUNG_AFTER_S.
READY_CACHE_S = 20.0
CHECK_WAIT_S = 1.0
DISCOVER_WAIT_S = 1.0
HUNG_AFTER_S = 5.0


def router(state: AppState) -> APIRouter:
    api = APIRouter()
    controller = state.controller
    scans = Scans(READY_CACHE_S)
    found: list[str] = []

    def discovered(*, fresh: bool = False) -> list[str]:
        """The NAS's initials folders not set up as users: the last list (empty
        before the first) while a scan runs or when it fails.
        """
        users = state.config.users
        scan = scans.get(
            "discover", lambda: users_mod.discover_initials(users), fresh=fresh
        )
        try:
            found[:] = scan.future.result(DISCOVER_WAIT_S)
        except Exception:  # a scan must never kill the GUI
            pass
        return list(found)

    def user_options() -> dict[str, dict[str, str]]:
        return {
            p.name: dict(p.user_options)
            for p in controller.plugins.plugins
            if p.user_options
        }

    def listing() -> dict:
        settings = controller.get_settings()
        return {
            "users": [
                {
                    "initials": initials,
                    "name": user.name,
                    "transfer_directory": user.transfer_directory,
                    "plugins": user.plugins,
                }
                for initials, user in sorted(state.config.users.items())
            ],
            "active": settings.user,
            "discovered": discovered(),
            "user_options": user_options(),
        }

    def choose(initials: str) -> dict:
        if not state.config_dir:
            raise HTTPException(400, "No config directory is set for this session")
        with state.memory_lock:
            state.remember_folder()  # theirs comes back when they return
            memory = users_mod.load_memory(state.config_dir)
            try:
                changes = users_mod.settings_for_user(
                    state.config,
                    initials,
                    _folder_name(state, memory, initials),
                    pinned=state.pinned,
                )
                controller.update_settings(**changes)
            except RuntimeError as e:
                raise HTTPException(409, str(e)) from None
            except ValueError as e:
                raise HTTPException(422, str(e)) from None
            user = state.config.users.get(initials)
            controller.plugins.on_user(user.plugins if user else {})
            memory.last_user = initials
            users_mod.save_memory(state.config_dir, memory)
        state.start_at_free_take()
        settings = dataclasses.asdict(controller.get_settings())
        state.hub.publish("settings", settings)
        return settings

    @api.get("/api/users")
    def get_users():
        return listing()

    @api.post("/api/users/select")
    def select_user(payload: SelectUserRequest):
        settings = choose(payload.initials)
        return {**listing(), "settings": settings}

    @api.get("/api/users/suggest")
    def suggest(initials: str):
        """Probable folders for a new user, each with whether it exists."""
        initials = initials.strip().upper()
        users = state.config.users

        def suggestion() -> dict:
            guess = users_mod.suggest_paths(users, initials)
            return {
                "transfer_directory": guess["transfer_directory"],
                "transfer_status": users_mod.path_status(guess["transfer_directory"]),
                "plugins": {
                    plugin: {
                        option: {"path": path, "status": users_mod.path_status(path)}
                        for option, path in options.items()
                    }
                    for plugin, options in guess["plugins"].items()
                },
            }

        return answer_or_504("The other users' folder", suggestion)

    @api.get("/api/paths/status")
    def path_status(path: str):
        status = answer_or_504(path, lambda: users_mod.path_status(path))
        return {"path": path, "status": status}

    @api.post("/api/users")
    def add_user(payload: NewUserRequest):
        """Add a user to the rig config (appended; nothing else in the file is
        rewritten), then choose them.
        """
        if not state.config_dir:
            raise HTTPException(400, "No config directory is set for this session")
        known = user_options()
        plugins = {
            plugin: {k: v for k, v in options.items() if k in known.get(plugin, {})}
            for plugin, options in payload.plugins.items()
        }
        try:
            written = users_mod.add_user(
                state.config_dir,
                payload.initials,
                name=payload.name.strip(),
                transfer_directory=payload.transfer_directory.strip(),
                plugins=plugins,
            )
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        # Into the live config, not the file as parsed: that would drop the
        # session's `--set` overrides.
        state.config = state.config.model_copy(
            update={
                "users": {
                    **state.config.users,
                    payload.initials: written.users[payload.initials],
                }
            }
        )
        discovered(fresh=True)  # they are set up now
        # A later Save of the camera settings rewrites the file from this
        # copy: it must hold the new user too.
        from octacam.config_writer import load_raw_config

        state.raw_config = load_raw_config(state.config_dir)
        settings = choose(payload.initials)
        return {**listing(), "settings": settings}

    @api.get("/api/ready")
    def ready(refresh: bool = False):
        """Whether the rig is ready to record: `checks`, each `{status, label,
        detail}` with status "ok", "info", "warn" or "error", and `pending` while
        one still runs. Never touches the hardware.
        """
        checks = _rig_checks(state)
        scanned = [
            (label, scans.get((label, key), fn, fresh=refresh))
            for label, key, fn in _slow_checks(state)
        ]
        deadline = time.monotonic() + CHECK_WAIT_S
        pending = False
        for label, scan in scanned:
            try:
                left = max(0.0, deadline - time.monotonic())
                checks += scan.future.result(left)
            except TimeoutError:
                pending = True
                waited = time.monotonic() - scan.began_at
                checks.append(
                    _check("info", label, "checking\N{HORIZONTAL ELLIPSIS}")
                    if waited < HUNG_AFTER_S
                    else _check(
                        "warn",
                        label,
                        f"no answer for {waited:.0f} s: is its disk or share hung?",
                    )
                )
        return {"checks": checks, "pending": pending}

    return api


def _folder_name(
    state: AppState, memory: users_mod.UserMemory, initials: str
) -> str | None:
    """The recording folder name *initials* gets: theirs of today, else the config's
    template expanded now. None keeps the one set: the launch's `--set`, or an
    explicit folder with no base directory.
    """
    if (
        "record.relative_directory" in state.pinned
        or not state.controller.get_settings().record_directory
    ):
        return None
    template = RecordingSettings.from_config(state.config).relative_directory
    return memory.folder(initials) or template


def choose_initial_user(state: AppState, user: str | None) -> None:
    """At startup: *user* (`--user`), else the last user on this machine when
    the rig still has them. An unknown *user* is a ValueError.
    """
    if not state.config_dir:
        return
    memory = users_mod.load_memory(state.config_dir)
    initials = user or (
        memory.last_user if memory.last_user in state.config.users else ""
    )
    if not initials:
        return
    changes = users_mod.settings_for_user(
        state.config,
        initials,
        _folder_name(state, memory, initials),
        pinned=state.pinned,
    )
    state.controller.update_settings(**changes)
    state.controller.plugins.on_user(state.config.users[initials].plugins)
    memory.last_user = initials
    users_mod.save_memory(state.config_dir, memory)


def _check(status: str, label: str, detail: str = "") -> dict:
    return {"status": status, "label": label, "detail": detail}


def _rig_checks(state: AppState) -> list[dict]:
    """The checks that only read this program's own state."""
    controller = state.controller
    checks: list[dict] = []

    if controller.init_error:
        checks.append(_check("error", "Cameras", controller.init_error))
    elif not controller.ready:
        checks.append(_check("info", "Cameras", "opening\N{HORIZONTAL ELLIPSIS}"))
    else:
        n = len(controller.camera_system.cameras)
        wanted = len(state.config.cameras)
        checks.append(
            _check(
                "ok" if not wanted or n >= wanted else "warn",
                "Cameras",
                f"{n} open" + (f" of {wanted} configured" if wanted else ""),
            )
        )

    for plugin in controller.plugins.plugins:
        try:
            ok = plugin.is_ready()
        except Exception:
            ok = False
        checks.append(
            _check(
                "ok" if ok else "error",
                plugin.name,
                "connected" if ok else f"not connected: see its tab ({plugin.name})",
            )
        )
    return checks


def _slow_checks(
    state: AppState,
) -> list[tuple[str, str, Callable[[], list[dict]]]]:
    """The checks that read disks and shares, as `(label, what it depends on,
    check)`: each may hang, so the route runs them in the background.
    """
    from octacam import plugins as plugins_mod

    settings = state.controller.get_settings()
    record_dir = settings.record_directory or settings.save_dir
    transfer_dir = settings.transfer_directory
    checks: list[tuple[str, str, Callable[[], list[dict]]]] = [
        (
            "Recording disk",
            record_dir,
            functools.partial(_recording_disk, Path(record_dir)),
        ),
        (
            "Transfer destination",
            transfer_dir,
            functools.partial(_transfer_destination, transfer_dir),
        ),
    ]
    user = state.config.users.get(settings.user)
    config_dir = Path(state.config_dir) if state.config_dir else None
    for entry in state.config.plugins:
        name = plugins_mod.canonical_name(entry.name)
        options = {**entry.options, **(user.plugins.get(name, {}) if user else {})}

        def doctor(name=name, options=options) -> list[dict]:
            try:
                found = plugins_mod.plugin_class(name).doctor(
                    options, state.config, config_dir
                )
            except Exception as e:
                found = [("warn", f"{name}: its checks failed ({e})")]
            return [_check(status, name, text) for status, text in found]

        checks.append((name, repr(options), doctor))
    return checks


def _recording_disk(record_dir: Path) -> list[dict]:
    try:
        probe = nearest_existing(record_dir)
        if probe is None or not os.access(probe, os.W_OK):
            raise OSError("cannot be created or written")
        free_gb = free_bytes(record_dir) / 1e9
    except OSError as e:
        return [_check("error", "Recording disk", f"{record_dir}: {e}")]
    return [
        _check(
            "ok" if free_gb >= 50 else "warn",
            "Recording disk",
            f"{free_gb:.0f} GB free in {record_dir}",
        )
    ]


def _transfer_destination(directory: str) -> list[dict]:
    if not directory:
        return [_check("info", "Transfer destination", "none set")]
    status = users_mod.path_status(directory)
    return [
        _check(
            {"ok": "ok", "readonly": "error"}.get(status, "warn"),
            "Transfer destination",
            directory
            + {"ok": "", "readonly": " (not writable)"}.get(
                status, " (not reachable: is it mounted?)"
            ),
        )
    ]
