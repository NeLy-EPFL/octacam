# Plugins

Optional hardware and integration features ship as **opt-in plugins**. The
default launch loads **none** — you choose what each rig needs.

## Enabling plugins

Enable a plugin persistently in the rig's `octacam_config.toml`:

```toml
# Bare names work too: plugins = ["flywheel"]
[[plugins]]
name = "flywheel"
options = { device = "/dev/ttyACM0", baud = 115200 }
```

…or per launch with `--plugin` (repeatable; adds to the config selection), and
disable everything for one run with `--no-plugins`:

```bash
octacam gui <config_dir> --plugin flywheel --plugin twophoton
octacam gui <config_dir> --no-plugins
```

Both `octacam gui` and `octacam record` accept these flags.

The bundled plugins' dependencies (pyserial) ship with octacam by default, so
they need no extra install. Run `octacam doctor` to see the bundled plugins and
whether each one can load.

## Bundled plugins

### `flywheel` — turntable stepper motor

Drives an Arduino stepper-motor controller over serial. Adds the web GUI's
**Flywheel** tab (a loop program plus hold-to-jog manual control), and fires an
armed loop command at the first captured frame so motion is synced to capture.

The loop program can be set per rig, so it is on screen at launch instead of
being retyped in the tab, and a recording's config snapshot can restore it:

```toml
[[plugins]]
name = "flywheel"

[plugins.options]
device = "/dev/ttyACM0"

# One sweep: 2048 steps (negative starts counter-clockwise) at 1200 µs per step,
# resting 500 ms between sweeps, 5 sweeps, starting 2 s after the first frame.
[plugins.options.command]
n_steps = -2048
step_interval_us = 1200
rest_duration_ms = 500
n_repeats = 5
init_wait_duration_s = 2
```

!!! warning "`options` must be a sub-table, not an inline table"

    TOML inline tables are immutable, so `options = { device = "..." }` followed
    by `options.command = { ... }` is a **parse error**, not a merge. Use the
    `[plugins.options]` / `[plugins.options.command]` sub-table form above — it
    is also what `octacam config` writes back.

Omit `command` to keep the tab's own defaults. Whatever the tab is armed with at
record time is written into that recording's config snapshot, so the motion can
be reproduced later.

The matching firmware is in
[arduino/stepper_motor/](https://github.com/NeLy-EPFL/octacam/tree/main/arduino/stepper_motor).

### `twophoton` — 2-photon hardware trigger

Arms an Arduino hardware camera trigger for a 2-photon rig. The Arduino waits for
a ThorSync rising edge, then emits a square-wave trigger at the recording's fps
until ThorImage stops (its ThorSync input quiet for `stop_idle_ms`), and the
take ends with it: no duration to set. Unticking the Record tab's **Synced with
ThorImage** (or `match_thorimage = false`) records for the set duration instead.
Adds the web GUI's **2-Photon** tab (live Arduino state plus "arm with
recording"), warns when ThorSync is set to stop before the take can end, and
gives `octacam process` its 2P steps: see [2-photon rigs](twophoton.md).

The firmware and wiring notes are in
[arduino/2photon_trigger/](https://github.com/NeLy-EPFL/octacam/tree/main/arduino/2photon_trigger).

### `triggerbox` — configurable camera trigger + lights

Drives the EPFL `common-trigger-circuit` board (Arduino Nano ESP32) as a full
camera-trigger + light controller. Adds the web GUI's **triggerbox** tab and,
when "arm with recording" is on, arms the board at recording start so external
hardware-triggered cameras are driven for the recording's fps + duration.

Every output is chosen at run time from the config — no reflashing to rewire:

- **Camera lines** — one or more `{ pin, pulse_us, delay_us }`. `pin` is any
  broken-out line (`D5`–`D13`, `A0`–`A7`); `D2`/`D3`/`D4` are the status LED.
- **Light channels** — the three CCS channels (1→D5, 2→D6, 3→D7), each
  independently `off`, `strobe` (frame-locked; `duty_mode = "auto"` sizes the
  on-time to bracket the longest live camera exposure + `strobe_guard_us`, or a
  `manual` `duty_percent`), `continuous`, or an optogenetic `pulse_train`
  (`freq_hz`, `pulse_us`, `start_delay_ms`, `train_ms`). All three channels are
  electrically identical, so any channel can play any role. A channel's `pin`
  defaults to its CCS line but can be any broken-out line.
- **Dim outputs** — `{ pin, percent }`: a pin held at a 0–100 % PWM level
  whatever the board is doing, e.g. the white ambient light of an arena. Each
  level is set when octacam connects to the board and stays until you change it
  in the tab's **Dimmed outputs** slider (or with `POST /api/triggerbox/dim`);
  starting, ending or cancelling a recording or a preview never touches it. A
  dimmed pin can't also be a camera line or light: the board refuses such an
  arm while the level is above 0.

Keep `pulse_us` shorter than every camera's exposure (some cameras otherwise run at their own rate) and the exposure shorter than a frame. The board runs whole frame rates only: a take set to 29.97 fps runs, and is saved, at 30. octacam warns about all three.

```toml
[[plugins]]
name = "triggerbox"

[plugins.options]
device = "auto"
strobe_guard_us = 100
cameras = [ { pin = "D13", pulse_us = 500 } ]
lights = [
  { channel = 1, mode = "strobe", duty_mode = "auto" },
  { channel = 2, mode = "strobe", duty_mode = "manual", duty_percent = 20 },
  { channel = 3, mode = "pulse_train", freq_hz = 10, pulse_us = 5000 },
]
```

Omitting `cameras`/`lights` defaults to the classic rig: one `D13` line plus
channels 1 and 2 strobing. The firmware and wiring notes are in
[arduino/triggerbox/](https://github.com/NeLy-EPFL/octacam/tree/main/arduino/triggerbox).

With the lab's LED driver board in place of the CCS controller, its two inputs take raw 3.3 V lines: strobe the IR LEDs from a light channel moved to a free pin, and dim the white LEDs with a dim output:

```toml
[plugins.options]
device = "auto"
cameras = [ { pin = "D13", pulse_us = 500 } ]
lights = [ { channel = 1, pin = "D10", mode = "strobe", duty_mode = "auto" } ]
dim = [ { pin = "D9", percent = 40 } ]
```

The level a recording started under is saved in its config snapshot. Dim outputs need the protocol v4 firmware (`TRIGGERBOX 4`): [flash](#flash-the-board) an older board.

The board remembers its dim pins and drives them at full from power-up until octacam connects and sets their level, so the white LEDs are on at full as soon as the trigger board has power: flies in the arena see full white (about 5,000 lux) until then, which matters for CsChrimson flies.

With `trigger_source = "managed"` the board also drives the cameras during live
preview, strobing exactly as the recording will. When a recording starts,
octacam cancels that preview arm, switches the cameras into the recording grab,
and only then arms the board for the recording, so the lights go dark for a
fraction of a second between preview and recording. That is deliberate: the
recording's first frame is the board's first pulse (pulse trains and
`start_delay_ms` count from it), and no frame is exposed under a strobe that was
re-phased while the camera was mid-readout.

If the board fails to arm — the ESP32-S3 USB link can occasionally *wedge*
(every transfer stalls while the port stays enumerated), which would otherwise
leave external-triggered cameras waiting forever — the plugin says so loudly in
the GUI and log and, on Linux, automatically attempts a USB bus reset to clear
the stall and re-arm. If recovery still fails, power-cycle or replug the board.

These plugins talk to their Arduino over serial via pyserial, which ships with
octacam.

## Flash the board

A new board needs octacam's firmware once, and again when an update changes it. The sketches come with octacam; the compiler does not. Install [arduino-cli](https://arduino.github.io/arduino-cli/latest/installation/) and your board's core, once per machine:

```bash
arduino-cli core update-index
arduino-cli core install arduino:esp32   # triggerbox (Arduino Nano ESP32)
arduino-cli core install arduino:avr     # twophoton (Mega 2560), flywheel (Uno)
```

Then flash with the board plugged in and octacam's GUI closed:

```bash
octacam flash <config_dir>                                # the boards a rig's config names
octacam flash --plugin triggerbox --device /dev/ttyACM0   # one board, without a config
octacam flash <config_dir> --check                        # only say what each board runs
```

octacam asks before it flashes. From then on it compares the board's firmware with its own at every start, and the board's tab in the GUI offers **Flash firmware** when they differ. "Differs" can also mean that the board is newer than this octacam.

If the upload to a Nano ESP32 fails with `LIBUSB_ERROR_ACCESS`, let your user write to it, then replug the board:

```bash
sudo tee /etc/udev/rules.d/71-nano-esp32.rules <<'EOF'
SUBSYSTEM=="usb", ATTR{idVendor}=="2341", MODE="0666"
SUBSYSTEM=="usb", ATTR{idVendor}=="303a", MODE="0666"
EOF
sudo udevadm control --reload
```

Two environment variables override what octacam finds: `OCTACAM_ARDUINO_CLI` is the path of `arduino-cli`, and `OCTACAM_ARDUINO_DIR` a folder with your own version of the sketches.

## Finding the serial device

Each serial plugin's `device` option is the OS path to the board (e.g.
`/dev/ttyACM0`, `/dev/arduinoCams`, `COM3`). To see what's connected and how
octacam classifies it, run:

```bash
octacam doctor            # lists a "Serial devices" section (board, path, VID:PID)
octacam doctor --probe-serial   # also reads each board's firmware identity
```

`octacam doctor <config_dir>` cross-checks the device each enabled plugin is
configured for against what's actually plugged in, and flags a missing or wrong
one (with a suggested udev rule for a stable path).

Instead of a fixed path you can set `device = "auto"`: the plugin picks the sole
microcontroller-class port at launch, and reports a clear error if zero or more
than one is present (so it never grabs the wrong board). An explicit path always
wins over `"auto"`.

```toml
[[plugins]]
name = "triggerbox"
options = { device = "auto" }   # or "/dev/ttyACM0", or a udev symlink
```

In the GUI, each plugin tab's connection panel has a **port dropdown** so you can
pick a detected board and (re)connect to it without editing the config — handy
after an unplug/replug or when the path changed.
