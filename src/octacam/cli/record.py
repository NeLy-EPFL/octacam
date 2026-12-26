"""`octacam record`: one headless take."""

import contextlib
import logging
import sys
import time
from pathlib import Path
from typing import Annotated

import typer

from octacam.cli._common import (
    EnabledPlugins,
    NoPlugins,
    Sets,
    User,
    Verbose,
    check_user,
    command,
    lock_rig,
    open_rig,
    positive,
    resolve_config_arg,
    resolve_enabled,
    stderr_console,
    warn_if_transcoding,
    with_sets,
)
from octacam.cli._signals import hold_signals, stop_after_hangup, stop_on_signals
from octacam.cli.flash import preflight_firmware

log = logging.getLogger("octacam")


def _say_who_records(
    name: str,
    initials: str,
    settings,
    user: str | None,
    plugin_options: dict[str, dict] | None = None,
) -> None:
    """Log whose take this is and where its data goes, the user's plugin
    options (their 2P share) included: a warning when the user is the last one
    remembered on this machine rather than `--user`, so a different person at
    the keyboard notices before their data lands in someone else's folders.
    """
    who = f"{initials} ({name})" if name else initials
    where = (
        f"saving to {settings.save_dir}, transfer to "
        f"{settings.transfer_directory or '(none)'}"
    )
    for plugin, options in sorted((plugin_options or {}).items()):
        shown = ", ".join(f"{k} {v}" for k, v in sorted(options.items()))
        if shown:
            where += f", {plugin} {shown}"
    if user:
        log.info("Recording as %s: %s", who, where)
    else:
        log.warning(
            "Recording as %s, the last user on this machine (pass --user to "
            "record as someone else): %s",
            who,
            where,
        )


def _confirm_gate(question: str, *, force: bool, forced: str, refused: str) -> None:
    """Ask *question* on a terminal and exit 1 unless it is confirmed. --force goes on
    with a warning (*forced*); without a terminal to ask on, exit 1 saying *refused*.
    """
    if force:
        log.warning(forced)
    elif sys.stdin.isatty() and sys.stderr.isatty():
        if not typer.confirm(question):
            raise typer.Exit(1)
    else:
        sys.exit(refused)


def _drive_record_progress(controller, duration_s: float) -> None:
    """Show progress until the recording is no longer active: a bar on a TTY,
    else a log heartbeat every 2 s. The caller then joins the monitor.
    """
    poll = 0.1
    if not sys.stderr.isatty():
        next_beat = 0.0
        while controller.recording_active:
            now = time.monotonic()
            if now >= next_beat:
                snap = controller.snapshot()
                frames = sum(c["frames"] for c in snap["cameras"])
                log.info("Recording (%s): %d frames captured", snap["state"], frames)
                next_beat = now + 2.0
            time.sleep(poll)
        return

    from rich.progress import BarColumn, Progress, TextColumn, TimeRemainingColumn

    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TimeRemainingColumn(),
        console=stderr_console(),
        transient=True,
    )
    task = progress.add_task(
        "Waiting for the first frame\N{HORIZONTAL ELLIPSIS}", total=duration_s
    )
    # A terminal that went away must not end the take. Only the bar's own errors are
    # ignored: one raised in its exit would replace the KeyboardInterrupt of a signal.
    with contextlib.suppress(OSError):
        progress.start()
    try:
        while controller.recording_active:
            snap = controller.snapshot()
            state = snap["state"]
            frames = sum(c["frames"] for c in snap["cameras"])
            if state == "recording" and snap.get("elapsed_ms") is not None:
                # A plugin ends this take: elapsed time against its ceiling.
                progress.update(
                    task,
                    total=snap.get("duration_limit_s") or duration_s,
                    completed=snap["elapsed_ms"] / 1000.0,
                    description=(
                        f"Recording until {snap.get('ended_by_plugin')} ends it "
                        f"\N{EM DASH} {frames} frames"
                    ),
                )
            elif state == "recording" and snap.get("remaining_ms") is not None:
                elapsed = max(0.0, duration_s - snap["remaining_ms"] / 1000.0)
                progress.update(
                    task,
                    completed=elapsed,
                    description=f"Recording \N{EM DASH} {frames} frames",
                )
            elif state == "waiting":
                progress.update(
                    task,
                    description=(
                        "Waiting for the first frame / external trigger"
                        "\N{HORIZONTAL ELLIPSIS}"
                    ),
                )
            elif state == "finishing":
                progress.update(
                    task, description=f"Finishing \N{EM DASH} {frames} frames"
                )
            time.sleep(poll)
        progress.update(task, completed=duration_s)
    finally:
        with contextlib.suppress(OSError):
            progress.stop()


@command
def record(
    ctx: typer.Context,
    config_dir: Annotated[
        Path,
        typer.Argument(
            exists=True,
            file_okay=False,
            dir_okay=True,
            help="The rig's config directory (`octacam_config.toml` and its camera "
            "files), or a recording folder, whose config snapshot it uses.",
        ),
    ] = Path("."),
    fps: Annotated[
        float | None,
        typer.Option(
            "--fps",
            "-f",
            help="Frame rate (default: the config's `record.fps`).",
            callback=positive,
        ),
    ] = None,
    duration: Annotated[
        float | None,
        typer.Option(
            "--duration",
            "-d",
            help="Recording duration in seconds (default: the config's "
            "`record.duration` and `record.duration_unit`). Given here, it is "
            "exact: a plugin that would end the take itself does not.",
            callback=positive,
        ),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            "-o",
            help="Save directory, overriding the config's templated "
            "`record.directory` and `record.relative_directory`.",
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Before recording, reflash without asking a serial plugin's board "
            "that runs another build of its firmware, or one with an older protocol "
            "(a newer protocol, a blank or a foreign board is only warned about).",
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-F",
            help="Overwrite a take in the save directory, and record with cameras "
            "missing, without asking. Without a terminal to ask on, both are refused.",
        ),
    ] = False,
    enabled_plugins: EnabledPlugins = None,
    no_plugins: NoPlugins = False,
    sets: Sets = None,
    user: User = None,
    verbose: Verbose = False,
) -> None:
    """Record videos headlessly from the cameras in `config_dir`.

    Encoding, save method, transform, and the save-directory template all come
    from the config's [record] section. `--set` overrides any config key for this
    take; `--fps`, `--duration` and `--out` cover the day-to-day ones and win over
    `--set`.
    """
    from octacam import session_cache
    from octacam.config import RecordingSettings, load_config_dir, override_keys
    from octacam.controller import RecordingController
    from octacam.disk_space import answers
    from octacam.plugins import build_plugins
    from octacam.recording_format import holds_take
    from octacam.users import recording_user, settings_for_user

    config_dir = resolve_config_arg(config_dir)
    lock_rig(ctx, config_dir)
    config = with_sets(load_config_dir(config_dir), sets)

    check_user(config, user)
    settings = RecordingSettings.from_config(config, fps=fps)
    initials = recording_user(config, config_dir, user)
    if initials:
        settings = settings.updated(
            **settings_for_user(config, initials, pinned=override_keys(sets))
        )
    if duration is not None:
        settings.duration_s = duration
    if out is not None:
        # Bypasses the template; the summary's relative_directory falls back to
        # the folder name.
        settings = settings.with_save_dir(str(out))
    if not answers(settings.save_dir):
        sys.exit(
            f"The recording folder does not answer: {settings.save_dir} (is its "
            "network connection down?)"
        )
    pinned = override_keys(sets) & {"record.directory", "record.relative_directory"}
    if out is None and not pinned:
        settings = settings.first_free_take(session_cache.is_taken)

    if initials:
        _say_who_records(
            config.users[initials].name,
            initials,
            settings,
            user,
            config.users[initials].plugins,
        )

    warn_if_transcoding()

    controller: RecordingController | None = None
    stop_on_signals()
    stop_after_hangup(lambda: controller is not None and controller.take_will_end)
    system = open_rig(config, config_dir)
    # Until the controller owns the cameras, every exit closes them.
    try:
        log.info(
            "Opened %d of %d configured camera(s)",
            len(system),
            len(system.requested_serial_numbers) or len(system),
        )
        if system.incomplete:
            # (CameraSystem logged INCOMPLETE RIG.) Nothing downstream can tell a
            # short take from a smaller rig, so recording one is an explicit
            # choice, like overwriting a take.
            _confirm_gate(
                f"Only {len(system)} of {len(system.requested_serial_numbers)} "
                "configured cameras opened. Record anyway?",
                force=force,
                forced="Recording with an incomplete rig (--force).",
                refused=(
                    f"Only {len(system)} of {len(system.requested_serial_numbers)} "
                    "configured cameras opened; not recording (--force records anyway)"
                ),
            )
        if holds_take(settings.save_dir):
            _confirm_gate(
                f"The save directory already holds a take, which will be overwritten:\n"
                f"  {settings.save_dir}\nContinue?",
                force=force,
                forced=f"Overwriting the take in {settings.save_dir}",
                refused=f"{settings.save_dir} already holds a take; not recording "
                "(--force overwrites it)",
            )

        plugins = build_plugins(config, resolve_enabled(enabled_plugins, no_plugins))
        if initials:
            plugins.on_user(config.users[initials].plugins)
        plugins.setup_all()

        # Wrong firmware would record against the wrong protocol, or get no
        # triggers at all.
        preflight_firmware(plugins, assume_yes=yes)

        # A one-take session, so `octacam process --last session` finds it too.
        controller = RecordingController(
            system,
            settings,
            plugins,
            auto_preview=False,
            session_id=session_cache.new_session_id(),
            record_kind="record",
            config_dir=config_dir,
        )
    except BaseException:
        system.close()
        raise
    # The capture marker pauses `octacam process` until the cameras are closed. It
    # is entered inside the try, so a failure there still tears down, and released
    # by the with, after close().
    with contextlib.ExitStack() as capture:
        try:
            capture.enter_context(session_cache.mark_capture_active("recording"))
            log.info(
                "Recording %d camera(s) at %g fps for %g s to %s",
                len(system),
                settings.fps,
                settings.duration_s,
                settings.save_dir,
            )
            # No GUI posts plugin_params here: without a start slice triggerbox
            # never arms and its cameras wait forever for a trigger.
            plugin_params = plugins.default_start_params(
                settings.fps, settings.duration_s, fixed_duration=duration is not None
            )
            result = controller.start_recording(
                confirm_overwrite=True, plugin_params=plugin_params or None
            )
            if not result.ok:
                hint = (
                    " (if another device triggers the cameras, add --no-plugins)"
                    if settings.trigger_source == "external"
                    and controller.get_settings().trigger_source == "managed"
                    else ""
                )
                sys.exit(f"Failed to start recording: {result.message}{hint}")
            _drive_record_progress(controller, settings.duration_s)
            controller.join()
        finally:
            hold_signals()
            # close() joins the monitor (which writes the summary and timestamps),
            # then closes the cameras; system.close() would race the monitor on a
            # Ctrl-C and lose them.
            controller.close()
            plugins.teardown_all()

    # stdout lists just the videos (scriptable); the info folder goes to stderr.
    from octacam.recording_format import recording_info_dir

    extension = settings.video_format().extension
    for camera in system:
        typer.echo(f"{Path(settings.save_dir) / camera.name}.{extension}")
    log.info(
        "Recording summary and config snapshot: %s",
        recording_info_dir(settings.save_dir),
    )

    # 0 frames (usually a trigger that never fired) fails the exit code.
    empty = [c.name for c in system if c.take is None or c.take.frames == 0]
    if empty:
        sys.exit(
            f"{len(empty)} camera(s) recorded 0 frames ({', '.join(empty)}); "
            "the recording is incomplete (no trigger, or no frames delivered)."
        )
