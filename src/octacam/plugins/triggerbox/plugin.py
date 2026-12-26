"""triggerbox rig trigger + light-controller plugin (opt-in).

Drives the Nano ESP32 running `arduino/triggerbox` on the EPFL
common-trigger-circuit board: camera-trigger lines plus three interchangeable
CCS light channels, each off, strobe, continuous or a pulse train on its own
clock, and dim outputs (a pin held at a PWM level, whatever the run state).
Pins are chosen at run time, so rewiring needs only the config::

    [[plugins]]
    name = "triggerbox"

    [plugins.options]
    device = "auto"            # a udev symlink, /dev/ttyACM0, COM3 or "auto"
    baud = 115200
    auto_flash = false         # headless: reflash a stale board without asking
    strobe_guard_us = 100      # added to the longest exposure by an auto duty
    cameras = [ { pin = "D13", pulse_us = 500 } ]
    lights = [
      { channel = 1, mode = "strobe", duty_mode = "auto" },
      { channel = 2, mode = "strobe", duty_mode = "manual", duty_percent = 20 },
      { channel = 3, mode = "off" },
    ]
    dim = [ { pin = "D9", percent = 40 } ]   # e.g. a white ambient light

Without `cameras`/`lights` it drives the classic rig: a D13 camera line and
channels 1 and 2 strobing at `default_duty_percent`. An auto-duty strobe stays
on for `max(TriggerDelay + ExposureTime) + strobe_guard_us` over the live
cameras. Recordings use `trigger_source = "managed"`. Each `dim` level is set
whenever the board (re)connects and stays until the tab or the API changes it;
arms, run ends and cancels leave it alone, and an arm may not use a dimmed pin.
Until then the board holds every pin it was ever told to dim at full, its boot
default, which an arm may take over.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from dataclasses import asdict, fields, replace
from pathlib import Path
from typing import ClassVar

from octacam import firmware as fw
from octacam.plugins.serial import SerialPlugin
from octacam.plugins.triggerbox.protocol import (
    ACK_TIMEOUT_S,
    BANNER,
    DEFAULT_DUTY_PERCENT,
    LIGHT_MODE_IDS,
    LIGHT_MODE_NAMES,
    LIGHT_PIN_BY_CHANNEL,
    MAX_CAM,
    MAX_FPS,
    MAX_LIGHT,
    PIN_LABELS,
    PROTOCOL_VERSION,
    REJECT_REASONS,
    RESERVED_PINS,
    ArmSpec,
    CameraLine,
    LightChannel,
    TriggerboxLink,
    dim_duty,
)
from octacam.plugins.triggerbox.train import (
    _FW_DEFAULT_PULSE_US,
    period_us,
    plan_train,
    pulse_count,
)

log = logging.getLogger("octacam")

DEFAULT_DEVICE = "/dev/ttyACM0"
DEFAULT_BAUD = 115200
DEFAULT_FPS = 80
DEFAULT_DURATION_MS = 10_000
DEFAULT_CAM_PULSE_US = 0  # 0 -> firmware default pulse width
DEFAULT_DUTY_AUTO = False
# Added to the longest TriggerDelay + ExposureTime by an auto-duty strobe, for
# trigger latency and jitter at the exposure's end (TriggerDelay covers its start).
DEFAULT_STROBE_GUARD_US = 100


def _coerce_int(value, default: int) -> int:
    try:
        return int(value)
    except TypeError, ValueError:
        return default


def _coerce_float(value, default: float) -> float:
    try:
        return float(value)
    except TypeError, ValueError:
        return default


def _camera_from_dict(d, default_pulse: int) -> CameraLine | None:
    if not isinstance(d, dict):
        log.warning("triggerbox: ignoring non-table camera entry %r", d)
        return None
    pin = str(d.get("pin", "D13")).upper()
    if pin not in PIN_LABELS:
        log.warning("triggerbox: unknown camera pin %r; using D13", pin)
        pin = "D13"
    elif pin in RESERVED_PINS:
        log.warning(
            "triggerbox: camera pin %s is reserved for the status LED; "
            "the board will reject it",
            pin,
        )
    return CameraLine(
        pin=pin,
        pulse_us=_coerce_int(d.get("pulse_us"), default_pulse),
        delay_us=_coerce_int(d.get("delay_us"), 0),
    )


def _light_from_dict(
    d, default_duty_percent: float, default_duty_auto: bool
) -> LightChannel | None:
    if not isinstance(d, dict):
        log.warning("triggerbox: ignoring non-table light entry %r", d)
        return None
    channel = _coerce_int(d.get("channel"), 1)
    if channel not in LIGHT_PIN_BY_CHANNEL:
        log.warning("triggerbox: light channel must be 1/2/3, got %r; using 1", channel)
        channel = 1
    pin = str(d.get("pin", LIGHT_PIN_BY_CHANNEL[channel])).upper()
    if pin not in PIN_LABELS:
        log.warning(
            "triggerbox: unknown light pin %r; using %s",
            pin,
            LIGHT_PIN_BY_CHANNEL[channel],
        )
        pin = LIGHT_PIN_BY_CHANNEL[channel]
    mode = str(d.get("mode", "off")).lower()
    if mode not in LIGHT_MODE_IDS:
        log.warning("triggerbox: unknown light mode %r; using off", mode)
        mode = "off"
    mode = LIGHT_MODE_NAMES[LIGHT_MODE_IDS[mode]]  # canonicalize (pulse -> pulse_train)
    duty_mode = str(
        d.get("duty_mode", "auto" if default_duty_auto else "manual")
    ).lower()
    if duty_mode not in ("auto", "manual"):
        duty_mode = "manual"
    return LightChannel(
        channel=channel,
        pin=pin,
        mode=mode,
        duty_mode=duty_mode,
        duty_percent=_coerce_float(d.get("duty_percent"), default_duty_percent),
        delay_us=_coerce_int(d.get("delay_us"), 0),
        freq_hz=_coerce_float(d.get("freq_hz"), 10.0),
        pulse_us=_coerce_int(d.get("pulse_us"), 1000),
        start_delay_ms=_coerce_float(d.get("start_delay_ms"), 0.0),
        train_ms=_coerce_float(d.get("train_ms"), 0.0),
    )


def _dim_pin(label) -> str:
    """*label* as a pin a dim output may drive; ValueError otherwise."""
    pin = str(label).upper()
    if pin not in PIN_LABELS:
        raise ValueError(f"unknown pin {label!r}")
    if pin in RESERVED_PINS:
        raise ValueError(f"pin {pin} drives the status LED")
    return pin


def _dim_level(percent) -> float:
    """*percent* clamped to 0..100; ValueError when it is not a number."""
    dim_duty(percent)  # validates
    return max(0.0, min(100.0, float(percent)))


def _dim_from(raw: list) -> dict[str, float]:
    """The `dim` option's `{pin, percent}` tables as pin -> level; an invalid
    or repeated entry is warned about and skipped.
    """
    levels: dict[str, float] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            log.warning("triggerbox: ignoring non-table dim entry %r", entry)
            continue
        try:
            pin = _dim_pin(entry.get("pin"))
            level = _dim_level(entry.get("percent", 0.0))
        except ValueError as e:
            log.warning("triggerbox: ignoring dim entry %r: %s", entry, e)
            continue
        if pin in levels:
            log.warning(
                "triggerbox: dim pin %s is listed twice; keeping the first", pin
            )
            continue
        levels[pin] = level
    return levels


def _camera_lines(raw: list, default_pulse: int) -> list[CameraLine]:
    """The camera lines of an array of tables; without any, the classic single D13
    line, since a board without one triggers no camera.
    """
    lines = (_camera_from_dict(entry, default_pulse) for entry in raw[:MAX_CAM])
    return [line for line in lines if line is not None] or [
        CameraLine(pin="D13", pulse_us=default_pulse)
    ]


def _lights_from(
    raw: list, default_duty_percent: float, default_duty_auto: bool
) -> list[LightChannel]:
    lights = (
        _light_from_dict(entry, default_duty_percent, default_duty_auto)
        for entry in raw[:MAX_LIGHT]
    )
    return [light for light in lights if light is not None]


class TriggerboxPlugin(SerialPlugin[TriggerboxLink]):
    """Arms the board with the fps, duration and every camera line and light
    channel; the board then runs them on its own clock.
    """

    name = "triggerbox"
    generates_trigger = True
    web_dir = Path(__file__).parent / "web"
    firmware = fw.FirmwareSpec(
        name="triggerbox",
        sketch_dir=fw.resolve_sketch_dir("triggerbox"),
        fqbn="arduino:esp32:nano_nora",
        banner_prefix=BANNER,
        protocol_version=PROTOCOL_VERSION,
        build_define="TRIGGERBOX_FW_BUILD",
        foreign_versions=(3,),  # the opto firmware (see protocol.py)
    )
    default_device = DEFAULT_DEVICE
    reconnect_path = "/api/triggerbox/reconnect"
    state_topic = "triggerbox_state"
    recover_silent = True
    known_options: ClassVar = {
        "device": (),
        "baud": (),
        "auto_flash": (),
        "default_fps": (),
        "default_duration_ms": (),
        "duty_percent": (),
        "default_duty_percent": (),
        "duty_auto": (),
        "default_duty_auto": (),
        "strobe_guard_us": (),
        "cam_pulse_us": (),
        "default_cam_pulse_us": (),
        "cameras": [f.name for f in fields(CameraLine)],
        "lights": [f.name for f in fields(LightChannel)],
        "dim": ["pin", "percent"],
    }

    def __init__(
        self,
        device: str = DEFAULT_DEVICE,
        baud: int = DEFAULT_BAUD,
        auto_flash: bool = False,
        default_fps: int = DEFAULT_FPS,
        default_duration_ms: int = DEFAULT_DURATION_MS,
        default_duty_percent: float = DEFAULT_DUTY_PERCENT,
        default_duty_auto: bool = DEFAULT_DUTY_AUTO,
        strobe_guard_us: int = DEFAULT_STROBE_GUARD_US,
        default_cam_pulse_us: int = DEFAULT_CAM_PULSE_US,
        cameras: list[CameraLine] | None = None,
        lights: list[LightChannel] | None = None,
        dim: dict[str, float] | None = None,
    ):
        super().__init__(
            TriggerboxLink(self._on_state, self._on_link_broken),
            device=device,
            baud=baud,
            auto_flash=bool(auto_flash),
        )
        self._default_fps = default_fps
        self._default_duration_ms = default_duration_ms
        self._default_duty_percent = default_duty_percent
        self._default_duty_auto = default_duty_auto
        self._strobe_guard_us = max(0, strobe_guard_us)
        self._default_cam_pulse_us = default_cam_pulse_us
        self._cameras: list[CameraLine] = cameras or [
            CameraLine(pin="D13", pulse_us=default_cam_pulse_us)
        ]
        self._lights: list[LightChannel] = lights or []
        # Dim output pin -> level in percent: the configured levels until the tab
        # changes one, and what every (re)connect sets. Replaced, never mutated,
        # so a reader on another thread sees a whole mapping.
        self._dim: dict[str, float] = dict(dim or {})
        # Tab edits replace _cameras/_lights/_dim; snapshot_options compares
        # with these.
        self._configured_cameras = [replace(c) for c in self._cameras]
        self._configured_lights = [replace(lt) for lt in self._lights]
        self._configured_dim = dict(self._dim)
        driven = {c.pin for c in self._cameras} | {
            lt.pin for lt in self._lights if lt.mode != "off"
        }
        if shared := sorted(driven & set(self._dim)):
            log.warning(
                "triggerbox: %s is both a dim output and a camera line or light; "
                "the board refuses an arm that uses a dimmed pin",
                ", ".join(shared),
            )
        # A preview wants the board running, at this fps: a tab edit and every
        # (re)open arm it again. Not during a recording: they must not touch its train.
        self._preview_fps: int | None = None
        self._preview_armed = False
        # Held while a preview arm is sent, so none can follow on_preview_stop's cancel.
        self._preview_lock = threading.Lock()
        # Counts the adopted edits of the camera lines and lights (set_spec), so a
        # tab can tell a newer program from an older one.
        self._spec_rev = 0
        self._spec_lock = threading.Lock()
        self._misfits: list[str] = []  # the last ones told (_tell_misfits)

    @classmethod
    def from_options(cls, options: dict) -> TriggerboxPlugin:
        def _opt_int(key: str, default: int) -> int:
            try:
                return int(options.get(key, default))
            except TypeError, ValueError:
                log.warning(
                    "triggerbox plugin: invalid %s %r; using %d",
                    key,
                    options.get(key),
                    default,
                )
                return default

        def _opt_float(*keys: str, default: float) -> float:
            # The first key present: configs spell some options two ways.
            for key in keys:
                if key in options:
                    try:
                        return float(options[key])
                    except TypeError, ValueError:
                        log.warning(
                            "triggerbox plugin: invalid %s %r; using %g",
                            key,
                            options[key],
                            default,
                        )
                        return default
            return default

        def _opt_bool(*keys: str, default: bool) -> bool:
            for key in keys:
                if key not in options:
                    continue
                val = options[key]
                if isinstance(val, bool):
                    return val
                if isinstance(val, str):
                    return val.strip().lower() in ("1", "true", "yes", "on")
                try:
                    return bool(int(val))
                except TypeError, ValueError:
                    log.warning(
                        "triggerbox plugin: invalid %s %r; using %s", key, val, default
                    )
                    return default
            return default

        default_duty_percent = _opt_float(
            "duty_percent", "default_duty_percent", default=DEFAULT_DUTY_PERCENT
        )
        default_duty_auto = _opt_bool(
            "duty_auto", "default_duty_auto", default=DEFAULT_DUTY_AUTO
        )
        default_cam_pulse_us = (
            _opt_int("cam_pulse_us", DEFAULT_CAM_PULSE_US)
            if "cam_pulse_us" in options
            else _opt_int("default_cam_pulse_us", DEFAULT_CAM_PULSE_US)
        )

        raw_cams = options.get("cameras")
        if raw_cams is not None and not isinstance(raw_cams, list):
            log.warning(
                "triggerbox plugin: 'cameras' must be an array of tables; ignoring %r",
                raw_cams,
            )
        cameras = _camera_lines(
            raw_cams if isinstance(raw_cams, list) else [], default_cam_pulse_us
        )

        # Light channels: explicit array, else the classic ch1+ch2 strobe.
        raw_lights = options.get("lights")
        if isinstance(raw_lights, list):
            lights = _lights_from(raw_lights, default_duty_percent, default_duty_auto)
        elif raw_lights is None:
            dm = "auto" if default_duty_auto else "manual"
            lights = [
                LightChannel(
                    channel=1,
                    pin="D5",
                    mode="strobe",
                    duty_mode=dm,
                    duty_percent=default_duty_percent,
                ),
                LightChannel(
                    channel=2,
                    pin="D6",
                    mode="strobe",
                    duty_mode=dm,
                    duty_percent=default_duty_percent,
                ),
            ]
        else:
            log.warning(
                "triggerbox plugin: 'lights' must be an array of tables; ignoring %r",
                raw_lights,
            )
            lights = []

        raw_dim = options.get("dim", [])
        if not isinstance(raw_dim, list):
            log.warning(
                "triggerbox plugin: 'dim' must be an array of tables; ignoring %r",
                raw_dim,
            )
            raw_dim = []

        return cls(
            device=str(options.get("device") or DEFAULT_DEVICE),
            baud=_opt_int("baud", DEFAULT_BAUD),
            auto_flash=_opt_bool("auto_flash", default=False),
            default_fps=_opt_int("default_fps", DEFAULT_FPS),
            default_duration_ms=_opt_int("default_duration_ms", DEFAULT_DURATION_MS),
            default_duty_percent=default_duty_percent,
            default_duty_auto=default_duty_auto,
            strobe_guard_us=_opt_int("strobe_guard_us", DEFAULT_STROBE_GUARD_US),
            default_cam_pulse_us=default_cam_pulse_us,
            cameras=cameras,
            lights=lights,
            dim=_dim_from(raw_dim),
        )

    def busy_reason(self) -> str | None:
        # The controller's state comes first: it flips before the board's 'R' arrives.
        controller = self.controller
        if controller is not None and (
            controller.recording_active or controller.starting
        ):
            return (
                "refusing to flash while a recording is active \N{EM DASH} stop it "
                "first"
            )
        if self.board_state == "running" and not self._preview_armed:
            return (
                "refusing to flash while the board is armed/running \N{EM DASH} stop "
                "the recording first"
            )
        return None

    def _before_flash(self) -> None:
        if self._preview_armed:
            self._cancel()  # the reopen arms it again

    def _on_state(self, token: str) -> None:
        state = {"R": "running", "D": "done", "C": "idle"}[token]
        if state == "running":
            self.last_error = None  # an arm took
        self._set_state(state)

    def teardown(self) -> None:
        self._link.send_cancel()
        self._link.close()
        self.board_state = "idle"

    def status(self) -> dict:
        return {
            **super().status(),
            "guard_us": self._strobe_guard_us,
        }

    def link_status(self) -> dict:
        """The base fields, the dim levels and the light program: every status,
        state push and reconnect reply carries them, so each tab shows what the
        board outputs and what a take will arm.
        """
        return {
            **super().link_status(),
            "busy": self.busy_reason() is not None,  # a flash would be refused
            "dim": self._dim_list(),
            **self._spec_status(),
        }

    def _spec_status(self) -> dict:
        return {
            "spec_rev": self._spec_rev,
            "cameras": [asdict(c) for c in self._cameras],
            "lights": [asdict(lt) for lt in self._lights],
        }

    # -------------------------------------------------- dim outputs

    def _dim_list(self) -> list[dict]:
        return [{"pin": pin, "percent": level} for pin, level in self._dim.items()]

    def _dimmed_pins(self) -> set[str]:
        """The pins dimmed above 0, which the board will not let an arm use."""
        return {pin for pin, level in self._dim.items() if dim_duty(level) > 0}

    def _dim_capable(self) -> bool:
        """Whether the board identified as this protocol's firmware. An older
        one reads a dim command's bytes as commands of its own (a cancel, an
        arm), and a board that sent no banner may be older.
        """
        name, version, _build = fw.parse_banner(self.banner)
        return self.firmware_ok and name == BANNER and version == PROTOCOL_VERSION

    def _send_dim(self, pin: str, level: float) -> str | None:
        """Set one dim output; the error message, or None once confirmed."""
        result = self._link.dim(pin, level)
        if result == "ok":
            return None
        if result == "reject":
            code = self._link.reject or ""
            reason = REJECT_REASONS.get(code[:1], "unknown")
            return f"{self.device} refused to dim {pin} (code {code!r}: {reason})"
        what = (
            "the serial write failed"
            if result == "write_failed"
            else f"no acknowledgement within {ACK_TIMEOUT_S:.1f}s"
        )
        return f"the board on {self.device} did not dim {pin} to {level:g}% ({what})"

    def set_dim(self, pin, percent) -> str | None:
        """Hold dim output *pin* at *percent* (clamped to 0..100) from now on,
        whatever the board's run state; the error message, or None once the
        board confirmed it. Raises ValueError for a pin no dim output may use
        or a level that is not a number.
        """
        pin = _dim_pin(pin)
        level = _dim_level(percent)
        if not self._link.is_open:
            return f"the board on {self.device} is not connected"
        if not self._dim_capable():
            return (
                f"the board on {self.device} does not report TRIGGERBOX "
                f"{PROTOCOL_VERSION} firmware; reflash it to use dim outputs"
            )
        error = self._send_dim(pin, level)
        if error is not None:
            log.warning("triggerbox: %s", error)
            return error
        self._dim = {**self._dim, pin: level}
        log.info("triggerbox: %s dimmed to %g%%", pin, level)
        self._push_state()
        return None

    def _apply_dim(self) -> None:
        """Set every dim output to its level once the board is (re)opened: a
        board that reset comes up with them at full (its boot default).
        """
        levels = dict(self._dim)
        if not levels or not self._link.is_open or not self.firmware_ok:
            return  # a firmware problem is reported on its own
        if not self._dim_capable():
            log.warning(
                "triggerbox: %s did not identify as TRIGGERBOX %d; dim outputs "
                "%s are not set",
                self.device,
                PROTOCOL_VERSION,
                ", ".join(levels),
            )
            return
        for pin, level in levels.items():
            error = self._send_dim(pin, level)
            if error is not None:
                self.report_error(error)
            else:
                log.info("triggerbox: %s dimmed to %g%%", pin, level)
        self._push_state()

    def _open(self, *, recover: bool = True) -> str | None:
        error = super()._open(recover=recover)
        if error is None:
            self._apply_dim()
            if self._preview_armed:
                self._arm({"fps": self._preview_fps}, recording=False)
        return error

    def _recover_usb(self, why: str) -> bool:
        reopened = super()._recover_usb(why)
        # The bus reset may have reset the board. Within an open the board is
        # not identified yet, and the open sets them once it is.
        if reopened and self._dim_capable():
            self._apply_dim()
        return reopened

    # -------------------------------------------------- spec -> arm packet

    def _camera_windows(self) -> list[tuple[str, float, float | None]]:
        """`(name, trigger delay, exposure)` us of each live camera (the
        controller's), for the auto strobe duty.
        """
        if self.controller is None:
            return []
        return [
            (camera.name or f"cam{index}", *camera.trigger_window_us())
            for index, camera in enumerate(self.controller.camera_system)
        ]

    def _auto_led_on_us(self) -> float | None:
        """The strobe on-time covering the longest exposure plus the guard, or
        None when no exposure can be read.
        """
        coverages = [
            delay + exposure
            for _name, delay, exposure in self._camera_windows()
            if exposure is not None
        ]
        if not coverages:
            return None
        return max(coverages) + self._strobe_guard_us

    def _cameras_from_spec(self, spec: dict) -> list[CameraLine]:
        raw = spec.get("cameras")
        if isinstance(raw, list):
            return _camera_lines(raw, self._default_cam_pulse_us)
        return [replace(c) for c in self._cameras]

    def _lights_from_spec(self, spec: dict) -> list[LightChannel]:
        raw = spec.get("lights")
        if isinstance(raw, list):
            return _lights_from(
                raw, self._default_duty_percent, self._default_duty_auto
            )
        return [replace(lt) for lt in self._lights]

    def _spec_duration_ms(self, spec: dict) -> int:
        return max(
            1,
            min(
                0xFFFF_FFFF,
                _coerce_int(spec.get("duration_ms"), self._default_duration_ms),
            ),
        )

    def _resolve_arm(
        self,
        spec: dict,
        lights: Sequence[LightChannel] = (),
        auto_led_on_us: float | None = None,
    ) -> ArmSpec:
        """The packet a start slice arms, running until cancelled (duration 0):
        its fps and camera lines, and *lights* with an auto strobe on for
        *auto_led_on_us* (its manual duty when None). Pure: no camera reads.
        """
        fps = max(1, min(MAX_FPS, _coerce_int(spec.get("fps"), self._default_fps)))
        return ArmSpec(
            fps=fps,
            duration_ms=0,
            cameras=[c.record() for c in self._cameras_from_spec(spec)[:MAX_CAM]],
            # An off light drives nothing (pins that leave a spec are parked
            # LOW), so it is not sent: it would claim its pin, a dimmed one too.
            lights=[
                lt.resolve(1_000_000.0 / fps, auto_led_on_us)
                for lt in lights[:MAX_LIGHT]
                if lt.mode != "off"
            ],
        )

    # -------------------------------------------------- recording lifecycle

    def default_start_params(
        self, fps: float, duration_s: float, *, fixed_duration: bool = False
    ) -> dict:
        """The configured spec as the arm slice for headless `octacam record`."""
        return {
            "fps": round(fps),
            "duration_ms": max(1, round(duration_s * 1000)),
            "cameras": [asdict(c) for c in self._cameras],
            "lights": [asdict(lt) for lt in self._lights],
        }

    def snapshot_options(self, params: dict | None) -> dict | None:
        """The camera lines and light channels a recording armed and the dim
        levels it started under, as config options; None when they are what the
        config says. Off channels are left out on both sides: the tab never
        sends them, and an empty `lights` list reloads as all-off.
        """
        options: dict = {}
        if params is not None:
            cameras = self._cameras_from_spec(params)
            lights = [lt for lt in self._lights_from_spec(params) if lt.mode != "off"]
            configured = [lt for lt in self._configured_lights if lt.mode != "off"]
            if cameras != self._configured_cameras or lights != configured:
                options["cameras"] = [asdict(c) for c in cameras]
                options["lights"] = [asdict(lt) for lt in lights]
        if self._dim != self._configured_dim:
            options["dim"] = self._dim_list()
        return options or None

    def trigger_train(self, params: dict | None) -> dict | None:
        """The exact period and pulse count on_recording_start emits for
        *params*. The count depends on the camera lines only: the lights' auto
        duty needs a camera read, which this pure hook (called under the
        controller lock) must not make.
        """
        if params is None:
            return None
        arm = self._resolve_arm(params)
        wanted = pulse_count(arm.fps, self._spec_duration_ms(params))
        plan = plan_train(arm.fps, wanted, arm.cameras)
        return {"period_ns": period_us(arm.fps) * 1000, "count": plan.count}

    def prime_trigger(self, params: dict | None, pulses: int) -> bool:
        """Emit *pulses* sacrificial pulses on the camera lines, lights dark (see
        "Priming" in design/pipeline.md). Returns once the board reports the burst done,
        or once it is cancelled, so the train starts on a fresh clock.
        """
        if params is None or not self._link.is_open or not self.firmware_ok:
            return False
        try:
            arm = self._resolve_arm(params)
            if not arm.cameras or pulses <= 0:
                return False
            arm = replace(
                arm, duration_ms=plan_train(arm.fps, pulses, arm.cameras).duration_ms
            )
        except Exception:
            log.exception("triggerbox: could not build the priming packet")
            return False
        if self._link.arm(arm) != "ok":
            return False
        if not self._link.wait_done(arm.duration_ms / 1000 + ACK_TIMEOUT_S):
            log.warning(
                "triggerbox: no end-of-run from %s after the priming pulses; "
                "cancelling",
                self.device,
            )
            self._cancel()
        self._set_state("idle")
        return True

    def _link_problem(self) -> str | None:
        """Why the board cannot be armed, and what to do about it, or None."""
        if not self._link.is_open:
            return (
                f"the board on {self.device} is not connected: check its USB cable, "
                "then press Reconnect in its tab"
            )
        if not self.firmware_ok:
            return (
                f"the firmware on {self.device} ({self.banner!r}) is incompatible with "
                f"this octacam (TRIGGERBOX {PROTOCOL_VERSION}): flash the board from "
                "its tab or with `octacam flash`"
            )
        return None

    def trigger_refusal(self, params: dict | None) -> str | None:
        problem = self._link_problem()
        if problem is not None:
            return f"triggerbox: {problem}"
        if params is None:
            return (
                'triggerbox: "Arm with recording" is off in its tab, so nothing would '
                "trigger the cameras: turn it on, or choose another trigger source"
            )
        return None

    def on_recording_start(self, params: dict | None) -> None:
        """Arm the board when the start request holds a triggerbox slice; a managed
        take it does not start for is stopped, since no frame would come.
        """
        with self._preview_lock:
            self._preview_armed = False
        if params is None or self._arm(params, recording=True):
            return
        controller = self.controller
        if controller and controller.get_settings().trigger_source == "managed":
            controller.event("error", "Recording stopped: the triggerbox did not arm")
            controller.stop_recording(abort=True)

    def on_recording_stop(self, aborted: bool) -> None:
        self._link.send_cancel()  # on every end; an idle board ignores it
        self._set_state("idle")

    def on_preview_start(self, params: dict | None) -> None:
        """Arm the board until cancelled, with the recording's spec."""
        if params is None:
            return
        self._preview_armed = True
        self._preview_fps = params.get("fps")
        self._arm(params, recording=False)

    def on_preview_stop(self) -> None:
        # Waits for the 'C': a recording's record grab starts next and must not
        # see a stray preview pulse. A preview arm still being prepared is not sent.
        with self._preview_lock:
            self._preview_armed = False
        self._cancel()
        self._set_state("idle")

    def set_spec(self, spec: dict) -> dict:
        """Adopt an edit of the camera lines and lights (a tab's) as the one
        program: every tab shows it, and a preview or a take arms it. A running
        preview is re-armed with it: a same-fps re-arm keeps the board's frame
        clock and takes effect at the next edge, so the exposing cameras never see
        a stray trigger. An edit carries the whole program and the `spec_rev` it was
        made on: on an older one it would undo another tab's edit, a `ValueError`.
        Returns `_spec_status()`.
        """
        with self._spec_lock:
            cameras = self._cameras_from_spec(spec)
            lights = self._lights_from_spec(spec)
            if cameras == self._cameras and lights == self._lights:
                return self._spec_status()
            if spec.get("spec_rev", self._spec_rev) != self._spec_rev:
                raise ValueError(
                    "Another browser changed the triggers and lights at the same time; "
                    "its settings are shown now. Make your change again."
                )
            self._cameras, self._lights = cameras, lights
            self._spec_rev += 1
            if self._preview_armed and self._link.is_open:
                self._arm(spec, recording=False)
            self._push_state()
            return self._spec_status()

    # -------------------------------------------------- arming

    def _arm(self, spec: dict, *, recording: bool) -> bool:
        """Arm the board from a slice: a recording plans its finite train from
        the slice, a preview runs until canceled with the same packet otherwise,
        so it strobes as the recording will. False once the failure is reported.
        """
        subject = "external-triggered cameras" if recording else "preview"
        problem = self._link_problem()
        if problem is not None:
            self.report_error(f"{problem} ({subject} will not be triggered)")
            return False
        try:
            lights = self._lights_from_spec(spec)
            auto_led_on_us = None
            if any(lt.wants_auto() for lt in lights):
                auto_led_on_us = self._auto_led_on_us()
                if auto_led_on_us is None:
                    log.warning(
                        "triggerbox: auto strobe duty requested but no camera exposure "
                        "could be read; falling back to the manual duty percent"
                    )
            arm = self._resolve_arm(spec, lights, auto_led_on_us)
            if recording:  # the train trigger_train counts
                wanted = pulse_count(arm.fps, self._spec_duration_ms(spec))
                plan = plan_train(arm.fps, wanted, arm.cameras, arm.lights)
                arm = replace(arm, duration_ms=min(0xFFFF_FFFF, plan.duration_ms))
                if plan.count != wanted:
                    log.info(
                        "triggerbox: at %d fps the board's millisecond run clock "
                        "cannot end a train cleanly after pulse %d; arming %d pulses "
                        "instead (the recording counts %d)",
                        arm.fps,
                        wanted,
                        plan.count,
                        plan.count,
                    )
                for warning in plan.warnings(arm.fps, arm.lights):
                    log.warning("triggerbox: %s", warning)
                what = f"{plan.count} pulses ({arm.duration_ms} ms)"
            else:
                what = "preview (until cancel)"
            arm.to_bytes()  # it must pack before arming is announced
        except Exception:
            log.exception("triggerbox: could not build arm packet; not arming")
            return False
        # The board would reject the arm ('u'); this names the pins.
        dimmed = sorted({PIN_LABELS[i] for i in arm.pin_ids()} & self._dimmed_pins())
        if dimmed:
            self.report_error(
                f"the arm drives dimmed pin(s) {', '.join(dimmed)}, which the board "
                f"refuses; {subject} will not be triggered. Dim them to 0% or move "
                "those outputs to other pins."
            )
            return False
        log.info(
            "triggerbox: arming %d fps for %s \N{EM DASH} %d camera line(s), %d light "
            "channel(s)",
            arm.fps,
            what,
            len(arm.cameras),
            len(arm.lights),
        )
        self._tell_misfits(arm, lights)
        return self._send_arm(arm, subject, recording=recording)

    def _tell_misfits(self, arm: ArmSpec, lights: Sequence[LightChannel]) -> None:
        """Warn, once per change, of an exposure that does not fit between the pulses
        and of a pulse train that does not blink. A camera whose exposure cannot be
        read is left out.
        """
        period_us = 1e6 / arm.fps
        pulses = [pulse or _FW_DEFAULT_PULSE_US for _pin, pulse, _delay in arm.cameras]
        shortest = min(pulses, default=None)
        us = "\N{MICRO SIGN}s"
        misfits = []
        for name, _delay, exposure in self._camera_windows():
            if exposure is None or shortest is None:
                continue
            if exposure > period_us:
                misfits.append(
                    f"{name}'s exposure ({exposure:.0f} {us}) is longer than a frame "
                    f"at {arm.fps} fps ({period_us:.0f} {us}): it will miss pulses"
                )
            elif shortest >= exposure:
                # Measured on a Grasshopper3 (TriggerOverlap = ReadOut).
                misfits.append(
                    f"the camera pulse ({shortest} {us}) is not shorter than {name}'s "
                    f"exposure ({exposure:.0f} {us}): the camera may ignore the board "
                    "and run at its own rate. Shorten pulse_us or lengthen the exposure"
                )
        for light in lights:
            if light.mode != "pulse_train":
                continue
            if light.freq_hz <= 0:
                misfits.append(
                    f"the pulse train on {light.pin} has no freq_hz: no light"
                )
            elif light.pulse_us >= 1e6 / light.freq_hz:
                misfits.append(
                    f"the pulse train on {light.pin} stays on: its pulse "
                    f"({light.pulse_us} {us}) is as long as its period at "
                    f"{light.freq_hz:g} Hz"
                )
        for misfit in misfits:
            if misfit in self._misfits:
                continue
            if self.controller is not None:
                self.controller.event("warning", f"triggerbox: {misfit}")
            else:
                log.warning("triggerbox: %s", misfit)
        self._misfits = misfits

    def _arm_board(self, arm: ArmSpec, *, recording: bool) -> str:
        """`TriggerboxLink.arm`, or "stopped" for a preview that ended meanwhile
        (reading the exposures for it can take a while): a take may have started.
        """
        if recording:
            return self._link.arm(arm)
        with self._preview_lock:
            return self._link.arm(arm) if self._preview_armed else "stopped"

    def _send_arm(self, arm: ArmSpec, subject: str, *, recording: bool) -> bool:
        """Arm and report any failure; whether the board runs. A failed write or a
        missing ack, never a reject, is a wedged USB link: one bus reset and re-arm.
        """
        result = self._arm_board(arm, recording=recording)
        if result in ("write_failed", "timeout"):
            what = (
                "the serial write failed"
                if result == "write_failed"
                else f"no acknowledgement within {ACK_TIMEOUT_S:.1f}s"
            )
            self.report_error(
                f"the board on {self.device} did not arm ({what}); {subject} "
                "will not be triggered. Attempting a USB reset\N{HORIZONTAL ELLIPSIS}"
            )
            if self._recover_usb("the board stopped responding during arm"):
                log.info("triggerbox: re-arming %s after USB reset", self.device)
                result = self._arm_board(arm, recording=recording)
        if result == "stopped":
            return False
        if result == "reject":
            code = self._link.reject
            reason = REJECT_REASONS.get((code or "")[:1], "unknown")
            self.report_error(
                f"{self.device} REJECTED the arm (code {code!r}: {reason}); "
                f"the board is not running, so {subject} will not be triggered"
            )
        elif result != "ok":
            self.report_error(
                f"the board on {self.device} still did not arm after a USB-reset "
                f"attempt, so {subject} will not be triggered. "
                "Power-cycle or replug the board and check the cable."
            )
        return result == "ok"

    def _cancel(self) -> None:
        if not self._link.cancel():
            log.warning("triggerbox: %s did not acknowledge the cancel", self.device)

    # -------------------------------------------------- web contributions

    def api_router(self):
        from fastapi import Body, HTTPException

        router = super().api_router()

        @router.post("/api/triggerbox/dim")
        def post_dim(payload: dict = Body(default={})):
            """Hold a dim output at a level now: `{"pin": "D9", "percent": 40}`."""
            body = payload if isinstance(payload, dict) else {}
            try:
                error = self.set_dim(body.get("pin"), body.get("percent"))
            except ValueError as e:
                raise HTTPException(422, str(e)) from None
            if error is not None:
                raise HTTPException(409, error)
            return {"dim": self._dim_list()}

        @router.put("/api/triggerbox/spec")
        def put_spec(spec: dict = Body()):
            """Set the camera lines and lights: `{"fps", "cameras", "lights"}`, and
            the `spec_rev` they were changed from.
            """
            try:
                return self.set_spec(spec)
            except ValueError as e:
                raise HTTPException(409, str(e)) from None

        @router.get("/api/triggerbox/exposures")
        def get_exposures():
            """Live per-camera exposure timings for the tab's timing plot."""
            return {
                "guard_us": self._strobe_guard_us,
                "duty_auto_default": self._default_duty_auto,
                "cameras": [
                    {
                        "index": index,
                        "name": name,
                        "exposure_us": exposure,
                        "trigger_delay_us": delay,
                    }
                    for index, (name, delay, exposure) in enumerate(
                        self._camera_windows()
                    )
                ],
            }

        return router
