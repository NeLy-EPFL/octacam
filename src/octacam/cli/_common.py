"""What the commands share: the stderr console, the plugin and config-dir
options, opening the rig, and the camera enumeration doctor and the wizard read.
"""

import functools
import logging
import os
import shlex
import socket
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from typer.exceptions import TyperException

from octacam.config import ConfigError

if TYPE_CHECKING:
    from rich.console import Console

    from octacam.cameras import CameraSystem
    from octacam.config import OctacamConfig
    from octacam.plugins.serial import SerialPlugin

log = logging.getLogger("octacam")


@functools.cache
def stderr_console() -> Console:
    """The one stderr Console, shared by the logger and every progress bar so log
    lines render above a live bar instead of corrupting it.
    """
    from rich.console import Console

    class StderrConsole(Console):
        def on_broken_pipe(self) -> None:
            """An error, which the logger ignores. rich exits here instead, in the
            middle of a take and on whichever thread logged.
            """
            raise BrokenPipeError

    return StderrConsole(stderr=True)


def log_as_job() -> None:
    """Log as a detached job from here on: each message on one line, however long,
    with its date and time, in the colors `octacam jobs attach` shows.
    """
    from rich.console import Console
    from rich.logging import RichHandler
    from rich.text import Text

    class JobLogHandler(RichHandler):
        def render(self, *, record, traceback, message_renderable):
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
            level = self.get_level_text(record)
            return Text.assemble(
                (when, "log.time"), " ", level, " ", message_renderable
            )

    # Far wider than any path: the log is a file, and rich would wrap it.
    console = Console(stderr=True, width=10_000)
    log.handlers.clear()
    log.addHandler(JobLogHandler(console=console, markup=False))


#: `-v/--verbose`, which every command takes.
Verbose = Annotated[
    bool,
    typer.Option("--verbose", "-v", help="Debug messages, and a traceback on errors."),
]

#: `--user`, for the commands that record: whose data it is (the rig config's
#: `[users]`), else the last user on this machine.
User = Annotated[
    str | None,
    typer.Option(
        "--user",
        "-u",
        help="Who records: initials from the rig config's [users] (their "
        "transfer destination and plugin folders). Default: the last user on "
        "this machine. See `octacam users list`.",
        show_default=False,
    ),
]


def positive(value: float | None) -> float | None:
    """Typer callback: refuse a rate or duration that is not above 0."""
    if value is not None and value <= 0:
        raise typer.BadParameter("must be greater than 0")
    return value


def check_backend(name: str | None) -> None:
    """Exit naming the backends when *name* is not one of them."""
    from octacam.cameras.registry import BACKENDS, is_auto

    if name and not is_auto(name) and name.strip().lower() not in BACKENDS:
        raise typer.BadParameter(
            f"unknown backend {name!r}; expected 'auto' or one of "
            f"{', '.join(BACKENDS)}",
            param_hint="'--backend'",
        )


def check_user(config, user: str | None) -> None:
    """Exit naming the rig's users when *user* is not one of them."""
    if user and user not in config.users:
        known = ", ".join(sorted(config.users)) or "none yet: `octacam users add`"
        raise typer.BadParameter(f"unknown user {user!r} (users: {known})")


#: `--set KEY=VALUE`, repeatable, for the commands that read a rig config.
Sets = Annotated[
    list[str] | None,
    typer.Option(
        "--set",
        metavar="KEY=VALUE",
        help=(
            "Override one config key for this launch by its dotted path, "
            "`table.key=value`; repeatable. The value is read as TOML (a list may "
            "drop its brackets), and `none` restores the default."
        ),
        show_default=False,
    ),
]


def command[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Wrap a command: `--verbose` logging, and errors as one line.

    A usage error stays Typer's (exit 2) and a config error is left to `main`
    (exit 2). Any other error prints `error: ...` and exits 1, with its traceback
    under `--verbose`; Ctrl-C exits 130.
    """

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        verbose = bool(kwargs.get("verbose"))
        if verbose:
            logging.getLogger("octacam").setLevel(logging.DEBUG)
        try:
            return fn(*args, **kwargs)
        except TyperException, typer.Exit, typer.Abort, ConfigError:
            raise
        except KeyboardInterrupt:
            if verbose:
                traceback.print_exc()
            typer.echo("interrupted", err=True)
            raise typer.Exit(130) from None
        except Exception as exc:
            if verbose:
                raise
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from None

    return wrapper


def with_sets(config: OctacamConfig, sets: list[str] | None) -> OctacamConfig:
    """`config` with the `--set` overrides applied; a bad one is a usage error."""
    if not sets:
        return config
    from octacam.config import apply_overrides

    try:
        return apply_overrides(config, sets)
    except ConfigError as exc:
        raise typer.BadParameter(str(exc), param_hint="'--set'") from None


def _known_plugins(names: list[str] | None) -> list[str] | None:
    from octacam.plugins import PLUGIN_NAMES, canonical_name

    for name in names or []:
        if canonical_name(name) not in PLUGIN_NAMES:
            raise typer.BadParameter(
                f"unknown plugin {name!r}; expected one of {', '.join(PLUGIN_NAMES)}"
            )
    return names


EnabledPlugins = Annotated[
    list[str] | None,
    typer.Option(
        "--plugin",
        metavar="<name>",
        callback=_known_plugins,
        help="Enable a plugin (repeatable); adds to the config's `plugins` "
        "(e.g. --plugin flywheel). See `octacam doctor`.",
    ),
]


NoPlugins = Annotated[
    bool,
    typer.Option(
        "--no-plugins",
        help="Disable all plugins for this launch, ignoring the config.",
    ),
]


def resolve_enabled(enabled_plugins, no_plugins):
    """build_plugins' `enabled`: None to use the config, [] for --no-plugins,
    else the --plugin names to add to the config's selection.
    """
    if no_plugins:
        return []
    return list(enabled_plugins) if enabled_plugins else None


def resolve_config_arg(config_dir: Path) -> Path:
    """The config dir `config_dir` names: a recording folder resolves to its config
    snapshot, so `octacam gui <recording>` relaunches what it ran with. Every
    command that opens a rig calls this once; a redirect is logged.
    """
    from octacam.config import resolve_config_dir

    resolved = resolve_config_dir(config_dir)
    if resolved != config_dir:
        log.info(
            "%s is a recording folder; using its config snapshot in %s",
            config_dir,
            resolved,
        )
    return resolved


def in_ssh_session() -> bool:
    """True when this shell was started over SSH."""
    return any(
        os.environ.get(var) for var in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
    )


def browser_skip_reason(no_browser: bool) -> str | None:
    """Why auto-opening the browser should be skipped, or None to open it.

    Over SSH the browser would open on the rig, not the user's machine; the
    no-display check catches SSH setups that strip the SSH_* variables.
    """
    if no_browser:
        return "--no-browser was passed"
    if in_ssh_session():
        return "running over SSH \N{EM DASH} open the GUI on your local machine instead"
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        return "no local display detected (headless session)"
    return None


#: How many ports after the default a page tries before giving up.
PORT_TRIES = 20


def pick_port(host: str, port: int | None, default: int) -> int:
    """The port to serve on: `port` if it is free, else exit; with no `port`,
    `default` or the next free one after it.
    """
    if port is not None:
        if not port_available(host, port):
            sys.exit(
                f"Port {port} is already in use on {host}. Choose a free one with "
                "--port, or leave it out to take the next free port."
            )
        return port
    for candidate in range(default, default + PORT_TRIES):
        if port_available(host, candidate):
            if candidate != default:
                log.info("Port %d is in use; serving on %d.", default, candidate)
            return candidate
    sys.exit(
        f"Ports {default}-{default + PORT_TRIES - 1} are all in use on {host}. "
        "Choose a free one with --port."
    )


def port_available(host: str, port: int) -> bool:
    """Return False if a server is already bound to `host:port`.

    gui checks it before touching hardware: its init thread opens the cameras
    and arms the plugins before uvicorn binds. SO_REUSEADDR mirrors uvicorn, so
    a socket lingering in TIME_WAIT (which uvicorn could rebind) is not reported
    as in use; a listening server is.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def warn_if_transcoding() -> None:
    """Warn (best-effort) when an `octacam process` is transcoding on this
    machine: it competes with live capture for the CPU.
    """
    from octacam import session_cache

    try:
        count = session_cache.transcode_running()
    except Exception:
        log.debug("Could not check for running transcodes", exc_info=True)
        return
    if count:
        log.warning(
            "%d octacam process run%s transcoding on this machine. They pause while "
            "these cameras are in use \N{EM DASH} detached and foreground alike "
            "\N{EM DASH} and go on when they are free; only a video encoded on the GPU "
            "is finished first. Use `octacam process --ignore-capture` to opt out.",
            count,
            " is" if count == 1 else "s are",
        )


def warn_of_interrupted_takes() -> None:
    """Name (best-effort) the takes octacam died during whose videos wait to be
    transcoded: no session's `process` hint lists them.
    """
    from octacam import session_cache

    try:
        folders = session_cache.interrupted_folders()
    except Exception:
        log.debug("Could not look for interrupted takes", exc_info=True)
        return
    for folder in folders:
        log.warning(
            "octacam died while recording %s, and what it recorded is not transcoded "
            "yet. Run: octacam process %s",
            folder,
            shlex.quote(str(folder)),
        )


def camera_open_error(e: Exception) -> str:
    """The operator's message for a rig whose cameras did not open (*e* is a
    BackendError or BackendUnavailable).
    """
    from octacam.cameras import BackendUnavailable
    from octacam.cameras.base import ParameterFileError

    if isinstance(e, (BackendUnavailable, ParameterFileError)):
        return str(e)
    return (
        f"Could not open the cameras: {e}. They may already be in use by another "
        "octacam instance on this rig, or disconnected \N{EM DASH} only one process "
        "can open "
        "them at a time."
    )


def rig_in_use(config_dir: Path, holder: str) -> str:
    """The message for a rig another octacam (process *holder*) has."""
    return (
        f"Another octacam (pid {holder}) is already running for this config "
        f"({config_dir}). Open its GUI in a browser, or stop it first."
    )


def lock_rig(ctx: typer.Context, config_dir: Path) -> None:
    """Own the rig until the command ends, or exit naming who does: opening its trigger
    board would cut a take the other one records.
    """
    from octacam import locks

    try:
        ctx.with_resource(locks.instance_lock(config_dir))
    except locks.RigInUse as e:
        sys.exit(rig_in_use(config_dir, e.holder))


def open_rig(
    config: OctacamConfig, config_dir: Path, backend: str | None = None
) -> CameraSystem:
    """`CameraSystem.for_config`, exiting with the reason when the cameras
    do not open.
    """
    from octacam.cameras import BackendError, BackendUnavailable, CameraSystem

    try:
        return CameraSystem.for_config(config, config_dir, backend)
    except (BackendError, BackendUnavailable) as e:
        sys.exit(camera_open_error(e))


def enumerate_backend(name: str) -> list[tuple[str, str | None]]:
    """`[(serial, model|None), ...]` for a backend without opening any camera.

    `"auto"` (or an empty selector) sweeps the available backend cascade and
    returns each camera once, claimed by the highest-priority tier that sees it
    (so a Basler served by the vendor tier is not also listed under the pycameleon
    floor) -- mirroring how `CameraSystem` opens them. Basler goes through
    the pylon TL factory directly so model names come along; every other backend
    labels its cameras through its spec's `read_model` (None without one).
    Enumeration never opens/grabs a device, so this is safe alongside a live
    session.
    """
    from octacam.cameras import select_backend
    from octacam.cameras.registry import is_auto

    if is_auto(name):
        return [(serial, model) for serial, _backend, model in cascade_assignment()]
    if name.strip().lower() == "basler":
        from octacam.cameras.basler import tl_factory

        devices = tl_factory().EnumerateDevices()
        return [(str(d.GetSerialNumber()), str(d.GetModelName())) for d in devices]
    spec = select_backend(name)
    read_model = spec.read_model

    def _model(handle) -> str | None:
        if read_model is None:
            return None
        try:
            return read_model(handle)
        except Exception:  # a model read must never fail enumeration
            return None

    return [(str(serial), _model(handle)) for serial, handle in spec.enumerate(None)]


def cascade_assignment() -> list[tuple[str, str, str | None]]:
    """`[(serial, backend, model|None), ...]`: the tier `CameraSystem`
    would open each camera through under `auto`. A failing tier is skipped.
    """
    from octacam.cameras.registry import available_backends

    claimed: dict[str, tuple[str, str | None]] = {}
    order: list[str] = []
    for backend in available_backends():
        try:
            cams = enumerate_backend(backend)
        except Exception:
            continue
        for serial, model in cams:
            if serial in claimed:
                continue
            claimed[serial] = (backend, model)
            order.append(serial)
    return [(serial, claimed[serial][0], claimed[serial][1]) for serial in order]


def serial_plugin(name: str) -> type[SerialPlugin] | None:
    """The class of the serial-hardware plugin *name* (one with board firmware),
    or None for any other name and for a module that fails to import.
    """
    from octacam.plugins import plugin_class
    from octacam.plugins.serial import SerialPlugin

    try:
        cls = plugin_class(name)
    except Exception:
        return None
    return cls if issubclass(cls, SerialPlugin) else None
