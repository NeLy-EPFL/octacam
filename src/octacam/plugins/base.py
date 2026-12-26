"""The plugin contract and the manager that calls it. Hooks must be thread-safe:
on_first_frame (at the countdown's t0: never block) and on_recording_stop run on
the monitor thread, the start and preview hooks off the controller lock.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import APIRouter

    from octacam.config import OctacamConfig
    from octacam.controller import RecordingController
    from octacam.process import ProcessSteps

log = logging.getLogger("octacam")

NO_TRIGGER_PLUGIN = (
    'trigger_source is "managed", but no plugin that sends the trigger is loaded: add '
    'a [[plugins]] entry with name = "triggerbox" to octacam_config.toml, or choose '
    "another trigger source"
)


class Plugin:
    """The hooks the core calls, all no-ops by default. A hook's `params` is
    this plugin's slice of the start request, or None.
    """

    name: str = "plugin"
    # Drives the managed trigger. A recording counts frames against its
    # trigger_train; on_preview_stop runs before the record grab starts, so
    # on_recording_start arms idle cameras.
    generates_trigger: ClassVar[bool] = False
    web_dir: ClassVar[Path | None] = None  # serves <name>.js (+ <name>.css)
    # `octacam process` steps for recordings whose config enables the plugin
    # (no instance, no hardware): see process.ProcessSteps.
    process_steps: ClassVar[type[ProcessSteps] | None] = None
    controller: RecordingController | None = None  # set by PluginManager.attach

    def broadcast(self, topic: str, payload: dict, /) -> None:
        """Push `payload` to every GUI client as `topic`; a no-op until attached."""

    # Every option the plugin reads, here or while processing, with the keys of its
    # tables ({"cameras": ["pin", "pulse_us"], "baud": ()}): any other key is warned
    # about. None: not checked.
    known_options: ClassVar[Mapping[str, Iterable[str]] | None] = None

    # Options a user can set for themselves (`[users.MD.<name>]`), as
    # {option: "label shown when adding a user"}: paths like their own data
    # folder. The rest of the options stay the rig's.
    user_options: ClassVar[dict[str, str]] = {}

    def on_user(self, options: dict) -> None:
        """The chosen user's own options (a `user_options` subset, {} when they
        set none or no user is chosen): what this plugin uses from now on.
        """

    @classmethod
    def doctor(
        cls, options: dict, config: OctacamConfig, config_dir: Path | None
    ) -> list[tuple[str, str]]:
        """`octacam doctor`'s checks of this plugin's configuration, as
        `(status, text)` with status "ok", "info", "warn" or "error". Never
        touches the hardware (a running session may own it).
        """
        return []

    @classmethod
    def from_options(cls, options: dict) -> Plugin:
        """The plugin a `[plugins.options]` table configures; raises if it can't."""
        return cls()

    def setup(self) -> None:
        pass

    def teardown(self) -> None:
        pass

    def is_ready(self) -> bool:
        return True

    def status(self) -> dict:
        return {}

    def on_recording_start(self, params: dict | None) -> None:
        pass

    def on_first_frame(self, params: dict | None) -> None:
        pass

    def on_recording_stop(self, aborted: bool) -> None:
        """The cameras have stopped: switch off what the take runs on. The take's
        videos and summary are not written yet, and the folder may not answer, so
        never wait for it here: the plugins after this one still have to stop.
        Called once, and once more after an `on_recording_start` that outlasted the
        take.
        """

    def take_files(self) -> dict[str, str]:
        """The plugin's own files about the take that just stopped, as
        `{name: text}`. octacam writes them into its `octacam_recording` folder,
        before `octacam process` may read them. No I/O here.
        """
        return {}

    def default_start_params(
        self, fps: float, duration_s: float, *, fixed_duration: bool = False
    ) -> dict | None:
        """The slice headless `octacam record` starts with, as the GUI sends its
        tab's: a plugin that arms a board at record start needs one.
        *fixed_duration*: the operator set the duration (`--duration`), so a
        plugin that can end the take itself (`take_ceiling_s`) should not.
        """
        return None

    def take_ceiling_s(self, params: dict | None) -> float | None:
        """For a take this plugin ends itself (`controller.finish_recording`),
        the longest it may run: it replaces the set duration as the deadline.
        None: the duration applies. Pure: called under the controller lock.
        """
        return None

    def snapshot_options(self, params: dict | None) -> dict | None:
        """The `[[plugins]]` options reproducing this plugin's live state in the
        config snapshot, None when the configured ones do. No I/O: under the lock.
        """
        return None

    def on_preview_start(self, params: dict | None) -> None:
        pass

    def on_preview_stop(self) -> None:
        pass

    def trigger_train(self, params: dict | None) -> dict | None:
        """The exact `{"period_ns", "count"}` on_recording_start emits for
        these params. Pure: called under the controller lock.
        """
        return None

    def trigger_refusal(self, params: dict | None) -> str | None:
        """Why this plugin cannot trigger a managed take with these params, and what
        to do about it, or None: the take is then not started. Pure: called under
        the controller lock.
        """
        return None if self.is_ready() else f"{self.name} is not ready: see its tab"

    def prime_trigger(self, params: dict | None, pulses: int) -> bool:
        """Emit `pulses` sacrificial camera pulses, lights dark, and return once
        they are out; True if it did. Off the lock, before on_recording_start.
        """
        return False

    def api_router(self) -> APIRouter | None:
        return None

    def on_ws_message(self, message: dict, client_id: int) -> bool:
        """True if the message was this plugin's; `client_id` names the socket."""
        return False

    def on_ws_disconnect(self, client_id: int) -> None:
        pass


class PluginManager:
    """The active plugins, called in load order (teardown in reverse); a hook
    that raises is logged and skipped, never fatal.
    """

    def __init__(self, plugins: list[Plugin] | None = None):
        self.plugins: list[Plugin] = list(plugins or [])

    def attach(
        self,
        *,
        controller: RecordingController | None = None,
        broadcast: Callable[[str, dict], None] | None = None,
    ) -> None:
        for plugin in self.plugins:
            if controller is not None:
                plugin.controller = controller
            if broadcast is not None:
                plugin.broadcast = broadcast

    @staticmethod
    def _slice(plugin: Plugin, params: dict | None) -> dict | None:
        slice_ = (params or {}).get(plugin.name)
        return slice_ if isinstance(slice_, dict) else None

    @staticmethod
    def _call(
        plugin: Plugin, hook: Callable[..., Any], *args, default=None, **kwargs
    ) -> Any:
        try:
            return hook(*args, **kwargs)
        except Exception:
            log.exception("Plugin %s.%s failed", plugin.name, hook.__name__)
            return default

    def setup_all(self) -> None:
        for plugin in self.plugins:
            self._call(plugin, plugin.setup)

    def teardown_all(self) -> None:
        for plugin in reversed(self.plugins):
            self._call(plugin, plugin.teardown)

    def on_preview_start(self, params: dict | None) -> None:
        for plugin in self.plugins:
            self._call(plugin, plugin.on_preview_start, self._slice(plugin, params))

    def on_preview_stop(self) -> None:
        for plugin in self.plugins:
            self._call(plugin, plugin.on_preview_stop)

    def on_recording_start(
        self, params: dict | None, stopped: Callable[[], bool] = lambda: False
    ) -> None:
        """Start each plugin, but none after `stopped()`: the one before may have
        hung until the take was over.
        """
        for plugin in self.plugins:
            if stopped():
                return
            self._call(plugin, plugin.on_recording_start, self._slice(plugin, params))

    def on_first_frame(self, params: dict | None) -> None:
        for plugin in self.plugins:
            self._call(plugin, plugin.on_first_frame, self._slice(plugin, params))

    def on_recording_stop(self, aborted: bool) -> None:
        for plugin in self.plugins:
            self._call(plugin, plugin.on_recording_stop, aborted)

    def take_files(self) -> dict[str, str]:
        files: dict[str, str] = {}
        for plugin in self.plugins:
            files |= self._call(plugin, plugin.take_files, default={})
        return files

    def on_ws_message(self, message: dict, client_id: int) -> None:
        """Offer a message to each plugin until one claims it; a raising hook
        claims it, so a bad message reaches no further plugin.
        """
        for plugin in self.plugins:
            if self._call(
                plugin, plugin.on_ws_message, message, client_id, default=True
            ):
                return

    def on_user(self, options_by_plugin: dict[str, dict]) -> None:
        """Hand each plugin the chosen user's options for it."""
        for plugin in self.plugins:
            options = options_by_plugin.get(plugin.name, {})
            self._call(plugin, plugin.on_user, dict(options))

    def on_ws_disconnect(self, client_id: int) -> None:
        for plugin in self.plugins:
            self._call(plugin, plugin.on_ws_disconnect, client_id)

    def trigger_plugin(self) -> Plugin | None:
        return next((p for p in self.plugins if p.generates_trigger), None)

    def trigger_train(self, params: dict | None) -> dict | None:
        plugin = self.trigger_plugin()
        if plugin is None:
            return None
        return self._call(plugin, plugin.trigger_train, self._slice(plugin, params))

    def trigger_refusal(self, params: dict | None) -> str | None:
        """Why no plugin can trigger a managed take (`Plugin.trigger_refusal`)."""
        plugin = self.trigger_plugin()
        if plugin is None:
            return NO_TRIGGER_PLUGIN
        return self._call(plugin, plugin.trigger_refusal, self._slice(plugin, params))

    def prime_trigger(self, params: dict | None, pulses: int) -> bool:
        plugin = self.trigger_plugin()
        if plugin is None:
            return False
        slice_ = self._slice(plugin, params)
        return bool(self._call(plugin, plugin.prime_trigger, slice_, pulses))

    def take_ceiling(self, params: dict | None) -> tuple[str, float] | None:
        """The first plugin that ends this take itself, with its ceiling in
        seconds (see `Plugin.take_ceiling_s`); None when the duration applies.
        """
        for plugin in self.plugins:
            ceiling = self._call(
                plugin, plugin.take_ceiling_s, self._slice(plugin, params)
            )
            if ceiling:
                return plugin.name, float(ceiling)
        return None

    def default_start_params(
        self, fps: float, duration_s: float, *, fixed_duration: bool = False
    ) -> dict:
        """Each plugin's non-None headless start slice, keyed by name as the GUI
        sends them.
        """
        params: dict = {}
        for plugin in self.plugins:
            slice_ = self._call(
                plugin,
                plugin.default_start_params,
                fps,
                duration_s,
                fixed_duration=fixed_duration,
            )
            if slice_ is not None:
                params[plugin.name] = slice_
        return params

    def snapshot_options(self, params: dict | None) -> dict[str, dict]:
        """Every plugin's snapshot options by name, `{}` when its config
        reproduces it.
        """
        result: dict[str, dict] = {}
        for plugin in self.plugins:
            slice_ = self._slice(plugin, params)
            result[plugin.name] = dict(
                self._call(plugin, plugin.snapshot_options, slice_) or {}
            )
        return result

    def status(self) -> dict:
        """The status of each plugin, with its `is_ready()` as `ready`.

        `ready` wins over a "ready" key; a failing `status()` drops only the details.
        """
        result: dict = {}
        for plugin in self.plugins:
            ready = self._call(plugin, plugin.is_ready)
            if ready is None:  # is_ready raised
                result[plugin.name] = {"ready": False}
                continue
            extra = self._call(plugin, plugin.status, default={})
            result[plugin.name] = {**extra, "ready": ready}
        return result
