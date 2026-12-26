"""What the GUI's routers share: the session state and the strict request base."""

import dataclasses
import datetime
import logging
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

import octacam
from octacam import process_jobs, updates, users
from octacam.config import (
    ConfigError,
    OctacamConfig,
    apply_overrides,
    find_config_file,
    next_take_name,
    outdated_date,
    override_keys,
    parse_config,
)
from octacam.controller import RecordingController
from octacam.transform import DisplayTransform
from octacam.users import load_memory, save_memory
from octacam.web.hub import Hub
from octacam.writer import FORMATS

if TYPE_CHECKING:
    from octacam.cameras.base import Camera
    from octacam.config import CameraConfig

log = logging.getLogger("octacam")


class StrictModel(BaseModel):
    """A request body that rejects unknown fields (422)."""

    model_config = ConfigDict(extra="forbid")


def require_config_dir(config_dir: str | Path | None) -> Path:
    """`config_dir` as a Path; 400 when the session has none."""
    if not config_dir:
        raise HTTPException(400, "No config directory is set for this session")
    return Path(config_dir)


def saved_transform(config: CameraConfig | None) -> dict[str, float]:
    """The display transform the active config holds for a camera."""
    return {
        "scale_x": config.scale_x if config else 1.0,
        "scale_y": config.scale_y if config else 1.0,
        "rotation_deg": config.rotation_deg if config else 0.0,
    }


def live_transform(camera: Camera, config: CameraConfig | None) -> dict[str, float]:
    """The display transform `camera`'s recordings bake in now, in config terms.
    The camera knows only flips and quarter turns: the size of a scale and an
    angle between those stay the config's, or the next save would rewrite them.
    """
    saved, live = saved_transform(config), camera.display_transform
    if live == DisplayTransform.from_scale_rotation(**saved):
        return saved
    return {
        "scale_x": (abs(saved["scale_x"]) or 1.0) * (-1 if live.flip_h else 1),
        "scale_y": (abs(saved["scale_y"]) or 1.0) * (-1 if live.flip_v else 1),
        "rotation_deg": float(live.rotation_deg),
    }


@dataclasses.dataclass(eq=False)
class AppState:
    """One GUI session; cli.gui reads it as `app.state.app_state`.

    `config` is live (a save of the active config replaces it); `raw_config`
    is the parsed TOML a save patches, so [gui], [[plugins]] and the save-dir
    template survive it. `plugin_web` maps each plugin with a web UI to its
    assets dir.
    """

    controller: RecordingController
    hub: Hub
    config: OctacamConfig
    config_dir: str
    raw_config: dict
    plugin_web: dict[str, Path]
    # The launch's --set overrides: a save and choosing a user keep them.
    sets: tuple[str, ...] = ()
    # Names this server run: a page left open from another one, whose cameras and
    # rig may differ, sees it change and reloads.
    session: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex)
    # The update banner's notice; None until the background check returns.
    update_notice: updates.UpdateNotice | None = None
    # Set by POST /api/shutdown ("Shut down & process"); cli.gui's teardown then
    # starts a detached processing job.
    process_after: bool = False
    # Detached `octacam process` jobs on this machine, for the GUI's
    # background-processing notice (see refresh_jobs).
    jobs: dict = dataclasses.field(default_factory=lambda: {"live": [], "ended": []})
    _jobs_seen: set[str] = dataclasses.field(default_factory=set)
    # Around each read and write of the remembered users (octacam.users).
    memory_lock: threading.RLock = dataclasses.field(default_factory=threading.RLock)
    _folder_seen: tuple[str, str] | None = None
    _folder_day: str = ""  # the day that folder counts for

    @property
    def pinned(self) -> frozenset[str]:
        """The config keys `sets` gives."""
        return override_keys(self.sets)

    def adopt_config(self, raw: dict) -> None:
        """Make the active config just saved from `raw` live, under the launch's
        overrides: the next save patches it, and the cameras get its display
        transforms (which recordings bake in) and its ROI centering.
        """
        self.raw_config = raw
        try:
            saved = parse_config(find_config_file(self.config_dir))
            self.config = apply_overrides(saved, self.sets)
        except ConfigError as e:
            # Unexpected (written from a validated document); the save succeeded.
            log.error("Saved config did not parse back; keeping the live one: %s", e)
            return
        self.controller.camera_system.apply_display_config(self.config.cameras)

    def start_at_free_take(self) -> None:
        """At launch and for another user: move on to the first take not recorded yet,
        unless the launch's --set names the folder.
        """
        if not self.pinned & {"record.directory", "record.relative_directory"}:
            self.controller.start_at_free_take()

    def remember_folder(self) -> None:
        """Store the user's recording folder name whenever it changed (an edit, the
        next take's number), for their return or a relaunch today. A session that
        runs past midnight stays the day's it began on: its folder must not come back
        the next morning.
        """
        with self.memory_lock:
            settings = self.controller.get_settings()
            current = (settings.user, settings.relative_directory)
            if not (self.config_dir and self.config.users and current[1]):
                return
            if current != self._folder_seen:
                today = users.today()
                if self._folder_seen is None or not self._goes_on(*current, today):
                    self._folder_day = today
                self._folder_seen = current
                memory = load_memory(self.config_dir)
                memory.set_folder(*current, self._folder_day)
                save_memory(self.config_dir, memory)

    def _goes_on(self, user: str, name: str, today: str) -> bool:
        """Whether *name* is the remembered folder's next take, or still holds the
        date of the day that one is from.
        """
        if self._folder_seen is None or user != self._folder_seen[0]:
            return False
        days = [datetime.date.fromisoformat(d) for d in (self._folder_day, today)]
        return name == next_take_name(self._folder_seen[1]) or bool(
            outdated_date(name, *days)
        )

    def camera_configs(self) -> dict[str, CameraConfig]:
        """The active config's cameras by serial."""
        return {c.serial_number: c for c in self.config.cameras}

    def refresh_jobs(self) -> bool:
        """Re-read the detached processing jobs into `jobs`; True when it
        changed. A job that is live while this GUI is open pauses, at the latest at
        its next step boundary (the session marks capture-active); this only makes that
        visible. A job seen live during this session that has since ended is
        listed under `ended`, so the GUI can say so. Fail-soft; never raises.
        """
        try:
            all_jobs = process_jobs.list_jobs()
        except Exception:
            log.debug("job status read failed", exc_info=True)
            return False
        live = [j for j in all_jobs if not process_jobs.is_finished(j)]
        self._jobs_seen.update(j.job_id for j in live)
        jobs = {
            "live": [process_jobs.notice_dict(j) for j in live],
            "ended": [
                {
                    "job_id": j.job_id,
                    "state": j.state,
                    "error": j.error,
                    "warning_count": j.warning_count,
                    "warnings": j.warnings[:5],
                }
                for j in all_jobs
                if j.job_id in self._jobs_seen and process_jobs.is_finished(j)
            ],
        }
        changed = jobs != self.jobs
        self.jobs = jobs
        return changed

    def refresh_update_notice(self) -> None:
        """Set `update_notice` from a PyPI check. Fail-soft; never raises."""
        try:
            self.update_notice = updates.check()
        except Exception:
            log.debug("update check failed", exc_info=True)

    def system_descriptor(self) -> dict:
        """The /api/system payload and WS `system` message; `ready` is False
        (no cameras) until the init thread attaches them and pushes a fresh one.
        """
        controller = self.controller
        config_by_serial = self.camera_configs()
        cameras = []
        for index, camera in enumerate(controller.camera_system):
            camera_config = config_by_serial.get(camera.serial_number)
            cameras.append(
                {
                    "index": index,
                    "serial": camera.serial_number,
                    "name": camera.name,
                    "width": camera.width,
                    "height": camera.height,
                    "layout": {
                        key: getattr(camera_config, key) if camera_config else -1.0
                        for key in (
                            "window_x",
                            "window_y",
                            "window_width",
                            "window_height",
                        )
                    },
                    # What is recorded now, and what a relaunch starts with.
                    "transform": live_transform(camera, camera_config),
                    "saved_transform": saved_transform(camera_config),
                    # So a save covers cameras whose Camera tab was never opened.
                    "center_x": camera.center_x,
                    "center_y": camera.center_y,
                }
            )
        # Where app.js imports each plugin's UI bundle from.
        plugins_status = controller.plugins.status()
        for name, adir in self.plugin_web.items():
            entry = plugins_status.get(name)
            if entry is None:
                continue
            web = {"module": f"/plugins/{name}/{name}.js"}
            if (adir / f"{name}.css").is_file():
                web["css"] = f"/plugins/{name}/{name}.css"
            entry["web"] = web
        return {
            "session": self.session,
            "version": octacam.__version__,
            "update": self.update_notice.as_dict() if self.update_notice else None,
            # Detached `octacam process` jobs (refresh_jobs), also pushed live
            # as WS "jobs".
            "jobs": self.jobs,
            "ready": controller.ready,
            # Why the init opened no camera, instead of an endless placeholder.
            "init_error": controller.init_error,
            # Configured cameras that did not open: an incomplete rig must say so.
            "missing_cameras": [
                {"serial": serial, "reason": reason}
                for serial, reason in sorted(controller.camera_system.missing.items())
            ],
            "config_dir": self.config_dir,
            "plugins": plugins_status,
            # A loaded plugin can drive the trigger: offer "managed".
            "managed_trigger_available": controller.managed_trigger_available,
            "display_refresh_interval_ms": self.config.gui.display_refresh_interval_ms,
            "theme": self.config.gui.theme,
            "formats": [
                {"save_method": save_method, "label": video_format.label}
                for save_method, video_format in FORMATS.items()
            ],
            "cameras": cameras,
        }

    def broadcast_system(self) -> None:
        """Push a fresh descriptor to every browser."""
        self.hub.publish("system", self.system_descriptor())
