# Changelog

All notable changes to octacam are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and octacam adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Releases are tagged `vX.Y.Z`; install a specific one with
`git+https://github.com/NeLy-EPFL/octacam.git@vX.Y.Z`.

## [Unreleased]

### Added

- 2-photon option `skip_folders` (default `["analysis"]`): folders at the top of the
  destination that hold no recordings. Leaving out a large analysis folder saves over a
  minute per run.
- `pip` and `uv tool` installs of octacam now contain the board sketches, so `octacam
  flash` works without a clone. The plugins guide has a new section on flashing a board.
- A misspelled option of the triggerbox, twophoton or flywheel plugin is warned about at
  start and in `octacam doctor`, instead of being ignored.
- The triggerbox warns when its camera pulse is not shorter than a camera's exposure
  (some cameras then run at their own rate), when an exposure is longer than a frame,
  and when a pulse train light would stay on or off.
- A bar above the cameras, on every tab, shows the running take: time left, lost frames,
  how long the disk will last, the worst message so far, and **Stop**. The time left is
  also in the browser tab's title. Afterwards the bar says where the take was saved, how
  many frames each camera has, and whether they are aligned. For cameras that differ in
  model, image size or exposure it may say that their start was not checked.
- A camera that stops delivering frames during a take is marked **NO FRAMES** on its
  image, and missed trigger pulses are counted beside dropped frames.
- A note names the cameras whose rotation or flips are not saved in the config: octacam
  starts with the config's again unless you save them.
- `octacam process` transcodes two videos at once, which finishes a multi-camera
  recording sooner. `[transcode].jobs` in the rig's config sets another number (`1` on a
  small machine).
- `octacam gui` names, at its start, each take that octacam died during and whose videos
  are not transcoded yet, with the command that does it.
- **`octacam doctor` checks a new machine**: whether you may open the USB cameras and
  the trigger board, and whether there is enough USB memory for the cameras attached.
  The installation page has the commands ("Prepare the machine").
- `--set` on `doctor` and `benchmark`.
- **A warning when the recording folder still has yesterday's date**, for a GUI left
  open overnight.
- **A warning during the take when the disk will be full before its end**, from what
  the take has used so far.
- **A plugin tab can hold a recording start**: an optional async
  `confirmStart()` on the tab runs when Start is pressed, and returning false
  cancels the start (for a reminder the operator must acknowledge, such as
  twophoton's "is ThorSync ticked in ThorImage?").
- **2-photon rigs** (`twophoton` plugin): a take synced with ThorImage ends
  when ThorImage stops (the Record tab's **Synced with ThorImage**; firmware
  protocol v2, reflash with `octacam flash`), the GUI warns when ThorSync is set
  to stop before a take can end, and `octacam process` pairs each take with its
  ThorSync/ThorImage data (by ThorSync's recorded camera pulses), copies it with
  ThorImage's frames as stacks, files 2P-only data under its fly, renumbers each
  fly's sessions and renders synced behavior + 2P videos and Z-stack MIPs.
  `octacam twophoton verify|sweep|manifest|reconcile|reassemble|render` run
  these by hand. With `delete_after_transfer`, verified share folders are
  deleted, 2P-only ones too (the share's account needs delete rights);
  `octacam twophoton verify --delete --all` clears a backlog of verified ones.
  Settings are the plugin's options (`source`, ...); see the 2-photon guide.
- **ThorSync reminder** (`twophoton`): ThorImage records ThorSync only with
  its ThorSync box ticked. The GUI's first armed take after launch asks about
  it, and a take ThorSync did not record is announced in a popup right after
  it (the next take asks again), then flagged by the Ready? strip, `octacam
  doctor` and `octacam process`.
- **A take ThorSync did not record is still aligned** (`twophoton`): on the
  trigger board's clock (`twophoton_board_sync.json`; every 2P frame within
  one camera frame of ThorSync, checked on real takes), so its synced video
  is rendered. `octacam twophoton board-sync` backfills transferred takes,
  older ones too (before the board's report: from ThorImage's frames and the
  rig's scan timing measured on `--reference` takes).
- **Each person decides whether their 2P data leaves the imaging PC**
  (`twophoton`): share folders are deleted after a verified transfer only with
  the user's own `delete_share_data = true` (in `[users.<initials>.twophoton]`,
  carried by their recordings), and never outside their `source` folder.
  `twophoton sweep`/`verify` take `--user`.
- **Air commands stand in for ThorSync's AirFlow** (`twophoton`): with the
  plugin option `airflow_logs` (airflow_control's log folder), a take paired
  without ThorSync gets the air commands logged during it
  (`airflow_commands.jsonl`), which reproduce the AirFlow sensor's on/off on
  99.9 % of camera frames. `board-sync --airflow-logs` backfills.
- **2-photon firmware**: the first camera pulse of a run is always half a
  period after ThorSync's edge (it was half or a whole one, depending on the
  previous run), so a take without ThorSync starts within ~0.1 ms instead of
  2.5 ms; and the end-of-run report counts the run's camera pulses. A synced
  take tells octacam that count when it ends, which then proves every camera
  started on the first pulse (instead of comparing when frames arrived), and
  the board-clock alignment checks its start against it: a video that does
  not account for every pulse widens the alignment's stated uncertainty and
  says so. Reflash with `octacam flash` (an older board still works; the
  2026-10-21 build keeps its precise start).
- **The synced video follows `pulse_index`** (`twophoton`): under an external
  trigger a missed pulse leaves no frame, and the video was drawn one frame
  early from there on.
- **triggerbox dim outputs**: any free pin can be held at a 0–100 % PWM level
  (11-bit, ~19.5 kHz, in hardware) whatever the board is doing, for a white
  ambient light driven by the lab's LED driver board in place of the CCS
  controller. Configure `dim = [{ pin = "D9", percent = 40 }]`; set it live from
  the triggerbox tab's **Dimmed outputs** slider or `POST /api/triggerbox/dim`.
  Arming, a run's end and a cancel never change it, and the board refuses an
  arm that uses a dimmed pin (`Eu`). The level a recording started under goes
  into its config snapshot. `triggerbox_send.py --dim PIN,percent` sets one on
  the bench. **The firmware speaks protocol v4** (`TRIGGERBOX 4`): reflash the
  board (octacam offers it, and `record --yes` does it unasked). The board
  remembers its dim pins and holds them at full from power-up until octacam
  sets their level, so flies see full white (about 5,000 lux, mind CsChrimson
  flies) until octacam connects; an arm that drives such a pin takes it over.
- **Lighter grids**: a `[[visualization]]` may set `max_width` (px) to scale
  its cells down; with its own faster `ffmpeg_params` a grid builds several
  times faster (see Configuration).
- **The GUI shows background processing.** While a detached `octacam
  process` job runs, a strip along the bottom of the camera view says what it
  is doing and how long the current step has left; once that step is done the
  job pauses until the GUI closes, as before, and the strip says so. The event
  log (and, with **Notify me**, a desktop notification) records when it pauses
  and ends, and Start recording asks first while a step is still running.
- **Jobs count their warnings**: every warning or error a detached job logs is
  kept in its status (`octacam jobs list` has a Warnings column, the GUI says
  "finished with N warnings"), and the log ends with a summary of them. Jobs
  also report grid progress and name items as `Fly1/003`.
- **Users**: `[users.<initials>]` in the rig config says who records and where
  their data goes (their transfer destination, and plugin folders such as the
  2P share). The Record tab picks the user from a list and adds a new one in a
  dialog that suggests and checks their folders (also `octacam users
  list|add`, and `--user` on `gui` and `record`); each user gets their last
  folder name back, and summaries name who recorded. `record` without
  `--user` warns that it records as the last user and says where the data
  goes.
- **Experiment / Fly / Take fields with Next fly** in the Record tab (one
  folder name each; a deeper recording folder keeps the raw field), and a
  **Ready?** strip saying what to fix before recording (cameras, boards, disk,
  destination, and each plugin's own checks). An explicit
  `--set transfer.directory=...` wins over the chosen user's destination.
- **`octacam process` transfers the data before building grids**, so a day's
  videos are on the destination hours earlier; grids are built and transferred
  after. **Plugins can add processing steps** (`Plugin.process_steps`, a
  `process.ProcessSteps`): data steps right after the transfer, renders at the
  very end. `process` never instantiates a plugin or touches its hardware.
  A step that moves a transferred recording steers later copies
  (`ProcessSteps.transfer_dest`, `ctx.dests`). A plugin can also add a command
  group (`octacam <name> ...`, from `plugins._COMMANDS`) and its own `octacam
  doctor` checks (`Plugin.doctor`).
- **`[transfer].delete_after_transfer`** (and `process --delete-after-transfer/--no-delete-after-transfer`) removes each local recording once every file in it is accounted for at the destination, after its grids: content-verified copies, and each capture once its mp4 is there. A folder with any other file missing there, or whose destination is the folder itself, is kept. `transfer.transfer_tree` copies a whole folder the same way, for a plugin's acquisition data.
- **The transfer never writes over a different recording**: a destination whose summary started at another time (a take name reused) is left alone and the folder counts as failed.
- **A plugin can end the take itself**: `Plugin.take_ceiling_s` returns a
  safety ceiling that replaces the set duration (deadline and pulse count),
  and `controller.finish_recording(name, pulses=, take_id=)` ends the take as
  *completed* (not an early stop). A plugin that knows how many pulses its
  source emitted passes `pulses`: every video ends on that count, and on an
  external trigger a camera spanning all of them provably started on the first
  (otherwise the start is checked from when the first frames arrived).
  `take_id` (`controller.take_id`, read while the take ran) keeps a late call
  from ending a newer take. The GUI and `octacam record` show elapsed time for such a take;
  its summary records `ended_by`, `duration_limit_s` and its real length as
  `duration_s`. Every summary now also has `first_frame_time_ns`, when the
  first frames were in (for an external trigger, possibly long after Start),
  and plugins tell the operator through `controller.event(level, message)`.
  `octacam record --duration` is exact: `Plugin.default_start_params` gets
  `fixed_duration=True`, so such a plugin leaves that take to the duration (a
  plugin overriding the hook must accept the new keyword). Its tab can offer a
  checkbox in place of the Record tab's Duration (`setDurationSync` in a
  plugin tab's context).
- **`--set KEY=VALUE` on `gui` and `record`** overrides any config key for one
  launch by its dotted path (`--set record.save_method=raw`), the same flag
  deeperfly and spintrack take. The value is read as TOML, a list may drop its
  brackets, `none` restores the default, and an unknown key is a usage error that
  names the closest one. `--fps`, `--duration` and `--out` still win over it.
- **Every command takes `-v`/`--verbose`**: debug logging and a full traceback.
  Without it an unexpected error is one line, and Ctrl-C exits 130.
- **`gui` takes the next free port** when 8765 is taken and `--port` is left out;
  a port given with `--port` is still that port or an error.
- A CLI reference generated from the commands (`docs/cli.md`, kept current by a
  test), a Citing and credits page, `CITATION.cff`, and CI that runs ruff,
  pyrefly, the tests and the strict docs build on every push.

- **Every frame is assigned to the trigger pulse that exposed it; missed pulses
  are detected, filled and reported** — a hardware-triggered camera that misses
  a pulse delivers no frame for it and nothing in its frame stream said so, so a
  camera that missed pulses drifted one frame behind the others per miss while
  its summary reported `dropped: 0` (13 of 21 hexaview recordings: 1–5 missed
  pulses on one camera, invisible). octacam now places each frame on the trigger
  clock from the camera's hardware timestamps (from the trigger's sequence
  number under the software trigger, where each image answers its own trigger
  even when it arrives late), following the camera clock's drift, folding the
  Grasshopper3's 128 s timestamp glitch, and reading a grab stall's burst of
  buffered frames as late delivery rather than a clock jump. On an octacam-driven
  train (`software`/`managed`) a missed pulse — and a frame the writer queue
  refused during a transient stall — is filled with a repeat of the previous
  frame, so **video frame k is pulse k in every camera**. A *sustained* encoder or
  disk shortfall is not padded (a fill costs as much as a real frame): once a
  camera has refused more than a queue's worth of frames, further refused frames
  are skipped and reported (`writer_skipped`), the recording's `sync` fails, and
  `pulse_index` maps its frames. The summary (schema 4) lists each camera's
  `missed_pulse_indices`, `writer_dropped`, `late_pulse_indices` (e.g. a camera
  that fired on the pulse's falling edge), `extra_frames`, the camera SDK's own
  transport counters (`stream`), `writer_skipped`, the `pulse_train`, whether the
  take `completed`, and a cross-camera `sync` verdict including a start-offset
  check (between cameras with the same model, geometry and exposure — others get
  an informational note); `dropped` now counts every fill.
  `timestamps.npz` gains per-frame `missed`, `pulse_index` and `arrival_ns`.
  Misses surface live as GUI events and in each tile's *dropped* counter. On an
  `external` trigger (a source octacam does not drive) misses are reported, not
  filled.
- **`octacam check`** — screens recording folders or directory trees for missed
  pulses, unequal frame counts, start offsets between cameras, late exposures and
  camera-clock jumps; exits 1 on a problem, including a recording it cannot read.
  New recordings are checked from their own accounting (the summary alone
  suffices, and its `sync` verdict counts); recordings made before this release
  are re-derived from their `timestamps.npz` (host-clock series are skipped), and
  a start offset is found by lining up the trigger source's timing events that
  reach every camera.

### Changed

- The ffmpeg that comes with octacam is 9.0 instead of 7.0 (`imageio-ffmpeg` 0.8).
  Recordings keep the same pixel values. Its NVENC needs NVIDIA driver 610; with an older
  driver octacam goes on using a system ffmpeg for `save_method = "nvenc"`.
- 2-photon: sessions keep their `RecordingN` number. After you delete one, the others
  keep their names. Only a session that started earlier and comes in later renumbers its
  fly.
- Reading a ThorSync recording takes about 120 MB of memory instead of 1 GB per 10
  minutes recorded.
- A recording with `trigger_source = "managed"` does not start when nothing can trigger
  the cameras (no trigger plugin, a board that is unplugged or has incompatible
  firmware, or "Arm with recording" off), and says what to do. If the board fails to arm
  after the start, the recording stops at once.
- `octacam record` and `octacam benchmark` refuse to start while another octacam uses
  the same rig config, and name its process. A trigger board can be open in one octacam
  only, also when two configs share it.
- `octacam record --yes` and `auto_flash` never replace firmware with a newer protocol,
  or the closed-loop firmware, without asking. A board whose firmware differs is said to
  run another build, since it may be the newer one.
- The trigger board can be flashed from its tab while the preview runs; the preview's
  trigger starts again afterwards.
- Basler recordings hold 64 images instead of 10 while the computer is busy, so a stall
  of a few tenths of a second no longer loses frames. This takes about 150 MB of memory
  per 1920x1200 camera.
- `--plugin` with an unknown name is an error, no longer a warning.
- Rotation and flips are the same in every browser and are locked during a take, since
  they are part of its video.
- The triggerbox tab shows one light program, the server's, in every browser. A take
  uses it whichever browser starts the take. If two browsers change it at the same time,
  the second change is refused with a message instead of undoing the first.
- A user's folder name comes back on the same day only, also after a restart. On another
  day, or for a first-time user, the config's dated folder is used, also after a session
  that ran past midnight.
- `Ctrl+Enter` and `Ctrl+S` also work while you type in a field: the value is applied
  first. If the last change was refused, the recording does not start. Holding
  `Ctrl+Enter` down no longer starts one take after another.
- octacam refuses requests that come from other web pages, or for a name that is not this
  computer's (a tunnel shared with other computers, a proxy): start it with `--host` for
  those. Scripts and `curl` work as before.
- A hidden or minimized browser tab no longer asks the rig for preview images.
- The check after a transfer reads the copy back from the server instead of this
  computer's memory, so a verified copy is one the server really returned. The check
  takes longer than before on a network share.
- `octacam process` stops the video it is encoding within about a second when octacam
  uses the cameras, and goes on from there afterwards. Before, that video was finished
  first, which could take hours. ffmpeg also runs at the lowest CPU priority.
- `octacam process` counts the frames of an `.mp4` it finds, and `octacam check` too:
  octacam up to 0.3.3 could leave one that lacks frames. Such a file fails the run and
  its capture is kept; `--force` transcodes it again.
- Date codes in `[transfer].directory` mean the day of the recording, not the day it is
  processed.
- A run that leaves something undone says so and exits with an error: a grid that
  failed, a config that cannot be read, a leftover video of an earlier take, a folder
  with no recording in it. One bad recording no longer stops the others.
- The log of a detached job has the date and time on every line, and each file's
  duration and speed.
- **`octacam record` without a terminal (a script) no longer overwrites a take or
  records with a camera missing**: it exits with 1 unless `--force` is given.
- **A launch starts at the first take number that is not recorded yet**, also past
  takes `octacam process` has moved away, instead of at the template's `001` again.
- **`octacam benchmark` judges a rig with a trigger board by its free run**, not by the
  slower software trigger, and says when cameras are missing. It now exits with 1 when
  such a rig cannot reach its frame rate.
- **The 2-photon readers (h5py, tifffile) are installed by default**, so an update
  cannot drop them. `octacam[twophoton]` still works and adds nothing.
- `octacam config` asks for the folder and the trigger board first, suggests the
  `managed` trigger when there is a board, and by default records to
  `~/octacam-data/<date>/Fly1/001`.
- `octacam doctor` no longer counts the GPU's encoding sessions (5 s) for a rig that
  does not use them, and refuses an unknown `--backend`. `octacam users` refuses a rig
  folder that does not exist.
- **`process` re-encodes with `-preset slow`** (was `veryslow`), in the default and
  the example configs: the same quality in less than half the time, for files 1 to
  2.5% larger. A rig whose config names `veryslow` keeps it until edited.
- **Breaking: the triggerbox firmware speaks protocol v4** (dim outputs): a
  board on v2 firmware, or on the v3 opto firmware of the unmerged
  closed-loop branch, is not driven until it is reflashed.
- The triggerbox no longer sends `off` light channels in its arm packet: an off
  channel drives nothing, and its record claimed the pin (a dimmed one too).
- **Breaking: `octacam record --output` is now `--out`** (`-o` is unchanged), as
  in deeperfly and spintrack.
- **Breaking: the root `-l`/`--log-level` option is gone**; logging is INFO, and
  each command's `-v`/`--verbose` turns on DEBUG.
- **Python 3.14 is the supported version** (was 3.10 and up;
  `requires-python = ">=3.14,<3.15"`), so `uv tool install` picks a Python every
  dependency ships wheels for. Every dependency is at its latest release
  (numpy 2.5, OpenCV 5, FastAPI 0.143, Typer 0.27, pypylon 26.8, ...);
  `uvicorn[standard]` replaces the separate `websockets`.
- With 3.14 alone, annotations are lazy (PEP 649): the quotes around
  `TYPE_CHECKING`-only names and `tests/test_typing_hygiene.py`, which enforced them
  for 3.12-3.13, are gone.
- `octacam --version` prints `octacam <version>`, and help is rendered from
  Markdown. Help, README and docs name positional arguments in lowercase, as the
  usage line prints them (`config_dir`).
- Type checking moved from pyright to pyrefly, with no errors and no baseline;
  ruff adds docstring (Google), bugbear and line-length rules, and the code is
  formatted with `ruff format` and ASCII-only.

- `PUT /api/settings` reports a bad value as one message naming the field, in any
  state (only a valid change answers 409 during a take). It no longer coerces
  `true`/`2.0`/`"3"` into the integer settings or accepts `null` for a setting
  that has no "auto" value.
- `octacam record`'s firmware prompt on a terminal uses `octacam flash`'s wording.
- `octacam config --backend ""` means auto, like every other backend selector.
- `octacam benchmark --json` (and the GUI's benchmark payload) no longer reports
  `transfer_bound` or `freerun_max_fps`; use `bottleneck == "transfer"` and
  `ceilings.freerun_min`. It gains `bottleneck_label`, the wording the CLI and the
  Benchmark tab now share. `--sink` and `--record-form` list their choices in
  `--help`.
- The benchmark's progress bar (CLI and Benchmark tab) shows the time left. Its
  `diagnostics_progress` WebSocket message now carries `phase`, `detail`,
  `elapsed_s`, `step_s` and `total_s`.
- `octacam process` refuses to transcode a raw video whose summary names a pixel
  format other than Mono8, instead of decoding it as Mono8.
- An invalid `[[visualization]]` layout is reported with the validation reason.
- `octacam process` accepts a `recording_summary.json` path for its recording,
  like `octacam check`, and warns once, not twice, about a recording without a
  config snapshot.
- `octacam record` and `octacam benchmark` on a rig where no camera opens exit
  with the GUI's "Could not open the cameras" message.
- **Basler cameras get `TriggerOverlap=ReadOut` best-effort** when their frame
  trigger is armed, through the same trigger setup as FLIR and pycameleon cameras
  (which also sets `AcquisitionFrameRateAuto=Off` for a free-run rate cap). The
  Basler Camera tab groups features by category display name, and a FLIR (PySpin)
  parameter file's header names the camera model.
- Plugin log lines start with the plugin's name.
- The GUI's digit shortcuts follow the tab bar's order (a plugin tab's digit
  depends on which plugins are loaded), and a plugin tab's firmware banner sits
  right under its link status.
- **A recording folder now shows just its videos; everything else goes into an
  `octacam_recording/` subfolder** — the `recording_summary.json`, the opt-in
  `timestamps.npz`, the `octacam_config.toml` config snapshot and every camera
  and auxiliary parameter file used to sit flat beside the videos. The per-camera
  videos (`.mkv`/`.raw`, then `.mp4`) and `grid.mp4` stay in the recording
  folder, and the summary's per-camera `file` entries still name them relative to
  it. The subfolder is a complete config directory, and
  `octacam gui <recording folder>` still relaunches the recording's setup from
  it. `octacam process` transfers the subfolder with the videos. **Older flat
  recordings keep working with every command** (`check`, `process` — transcode,
  grid, transfer — and relaunching): readers accept both layouts, and a
  recursive search never takes an `octacam_recording/` subfolder for a recording
  of its own. Recording into a folder that holds an older flat take leaves that
  take's files in place; the new take's subfolder is what gets read.
- **triggerbox firmware: a re-arm at the same fps keeps the frame clock's phase
  and takes effect at the next frame edge** — outputs that stay in the spec
  carry their level across the edge, so no output gets an early, late or extra
  edge, and only pins leaving the spec are parked LOW. Editing a light in the
  tab during a managed preview therefore no longer disturbs the trigger under
  cameras already exposing on it (the same dark ramp as the fix below, in the
  preview). A changed fps or an arm from idle still starts a fresh clock at
  once, and `duration_ms` / pulse-train t0 restart with the new spec. Boards
  report *outdated* until reflashed: `octacam flash <config>` or the tab's
  *Flash firmware* button.
- **Internal restructuring** (for contributors; no behavior change beyond these
  entries): a `cli/` package, `take.py`/`cameras/take.py` (one recording, one
  camera's), `recording_format.py`, `process.py`, `ffmpeg.py`/`transcode.py`, one
  GenICam layer and FLIR backend, a `SerialPlugin` base. CLAUDE.md has the map.

### Removed

- Registering plugins through an `octacam.plugins` entry-point group (it was
  undocumented and unused).
- **`GET /api/config/configs`, `GET /api/diagnostics/last` and the triggerbox and
  twophoton `GET /api/<plugin>/status` routes**, which no client called. A
  browser that connects still gets the last benchmark report over the WebSocket,
  and the plugin tabs read their status from `/api/system`.
- **The legacy `/api/cameras/{index}/params` camera API** (`GET`/`PUT` and
  `POST …/params/reset`), its `camera_params` WebSocket message, and the
  per-camera `params` field of `/api/system`. The Camera tab uses
  `/api/cameras/{index}/features`; building `params` read every camera over USB
  on each browser connect.
- **The `octacam.camera` module**: import from `octacam.cameras`.

### Fixed

- **Stop** and **Abort** switch the trigger board and its lights off at once, also when
  the recording folder no longer answers (a network folder that is gone). They used to
  stay on until octacam gave the folder up, after 30 s or more.
- The trigger board no longer starts after a take that you stopped while the board was
  still being reset or another plugin was not ready yet. The camera trigger and the
  lights then ran for up to the take's whole length, without a take. The flywheel no
  longer starts to turn after such a stop either.
- 2-photon: a recording folder that stops answering at the end of a take no longer
  blocks octacam for good. When the take's 2-photon facts (`twophoton.json`) cannot be
  written, an error says so, and `octacam process` never sees a take before they are.
- `octacam record` finishes its take when whatever shows its messages goes away: a
  closed terminal window, or the `tee` or `less` at the other end of a pipe. With colors
  forced (`FORCE_COLOR`), a closed pipe aborted the take.
- A Record-tab field that you edit again right after a change no longer jumps back to
  the first value when the server's answer comes in.
- 2-photon: a take is paired only with 2P data that started with it. A take ThorSync did
  not record no longer gets the next take's data, which shifted the whole series by one.
  octacam measures how far the clocks of the two computers are apart and allows for it,
  also for the takes from before a clock was set right.
- 2-photon: two takes a few seconds apart no longer swap their data, and a take waits for
  images that are still being written instead of being paired without them.
- 2-photon, with `delete_share_data`: a share folder is deleted only when every file of
  it is in a copy compared by content and nothing changed since. A share that drops out,
  a `SyncData` folder shared by two takes, and a ThorImage name used twice in a day no
  longer lose data.
- 2-photon: data of a recorded take you have not processed yet stays on the share, and
  the log names the take. Before, it was filed as data without a take. The same holds
  for a take being recorded, and for `octacam twophoton verify --delete`.
- 2-photon: a folder that is written to while it is copied is not taken for complete,
  also when the clock of the 2P computer is behind, and two runs at once wait for each
  other. A take that one of them renumbers meanwhile keeps its 2P data.
- 2-photon: a share folder whose delete failed, or that was kept for a take you then
  deleted, leaves the share with the next run, and 2P data without a take that cannot
  be copied no longer keeps every recording on this computer.
- 2-photon: a run over several days no longer files data twice when
  `[transfer].directory` contains the date.
- 2-photon: a copy that was cut short is finished by the next run, and so is a
  renumbering or a delete on the share. A folder named `*.octacam-deleting` there is
  already safe at the destination.
- `octacam twophoton reconcile --all` no longer merges flies of different days.
- `octacam twophoton reassemble` no longer replaces a stack by frames of another
  acquisition, or by the few frames left beside it.
- A take stopped early in ThorImage and processed again on its own keeps the frame
  timing it borrows from its day's completed takes.
- The terminal keeps showing what you type after a synced 2-photon render.
- `octacam process` with `delete_after_transfer` deletes a capture only when its `.mp4`
  has every frame. It kept no count of an `.mp4` that was already there, and took a
  `.raw` beside a `.mkv` of the same name for transcoded. A damaged capture that you
  converted by hand stays too.
- `octacam process` never writes over a recording at the destination whose start time it
  cannot read, unless the files are the same. A folder without a summary could replace
  another take of the same name.
- A capture set to more than 1000 fps that the camera did not reach is transcoded; it was
  refused each time.
- `-c:v copy` works as encoder args of `octacam process`.
- The videos of `octacam process` are on the disk before their captures are deleted, and
  its ffmpeg ends with it when it is killed.
- A take starts at once also when a folder recorded a month ago lies on a share that does
  not answer.
- "Overwrite?" now holds for the folder it names. Before, a folder that another browser
  chose in the meantime was overwritten instead.
- A light edit just as a take starts can no longer replace the take's trigger with an
  endless one.
- A number field that still has the cursor shows what another browser sets. Before, it
  kept the old number, and the take used the other one.
- A take can be aborted from the page that started it while the trigger board is still
  being armed.
- After a take that crashed, the GUI no longer shows the take before it as the last one.
- A trigger board that is unplugged is reported in the GUI and the log, with what to do.
  After a reconnect the preview's trigger runs again.
- A take whose frame rate the trigger board cannot run (12.5 or 29.97 fps, for example)
  says at which rate it really runs, and its videos and summary carry that rate.
- Changing the image size during a triggered or free-running preview no longer switches
  the preview to the software trigger.
- Basler parameter files saved during the preview, also those saved with each recording,
  now include the image size and position, binning and pixel format. Before, a relaunch
  from a recording could use another part of the image.
- A Basler left in another pixel format is set back to Mono8. Frames of a wrong format
  or size end that camera's recording with an error instead of giving a garbled video.
- The warning about a camera pulse that is not shorter than the exposure also comes for
  the firmware's own pulse length (`pulse_us` left out or 0).
- Firmware is no longer written to a board on which a take has just started.
- One octacam per rig also holds between two users of the computer.
- A camera that refuses the exposure, gain or trigger input from its parameter file says
  so and names the value it keeps. A Basler file that cannot be loaded is named, instead
  of "the cameras may be in use".
- A camera left on the software trigger by an earlier session is no longer saved that
  way, and uses a hardware input in triggered recordings. octacam warns which input it
  chose when the parameter file names none.
- A flywheel command that does not reach its board is reported.
- A Basler with a GigE or other non-USB interface no longer loses most frames in a
  triggered recording. octacam cannot detect its missed pulses, and warns about it.
- `octacam flash` with a config that cannot be read shows the config error.
- octacam no longer crashes on a computer where USB cannot be used (a virtual machine or
  a container): it says so and goes on without USB cameras.
- A rotated camera was shown unrotated after a page reload or in a second browser, and a
  rotation tried during a take stayed on screen although the videos did not have it.
- A page left open from an earlier octacam could show, and save, the old rig's cameras.
  It now reloads by itself.
- A hung network share could block **Stop**, **Shut down** and `Ctrl+C`. The Ready strip
  now names the share that does not answer.
- The Ready strip called a folder ready that could not be written, and did not follow a
  changed path.
- Emptying the FPS or duration field set 0.01, which could freeze the page for minutes.
  The field now goes back to its last value.
- "Recording finished" no longer hides the error of the take that just ended.
- Camera settings no longer stay grayed out after a take, reconnecting no longer repeats
  the event log, and Escape closes only the top dialog.
- `octacam process` leaves a take alone while it is being recorded, also when another
  account records it. It used to transcode the unfinished videos and could then delete
  them.
- A transcode that lost frames, because the capture is damaged or was recorded above
  1000 fps, no longer passes as finished. A damaged capture is kept and reported;
  captures above 1000 fps keep every frame.
- `octacam process` never deletes a capture that was cut short because octacam or the
  video writer died, nor a folder that was recorded into again, or changed, during the
  run.
- A take that octacam died during is included in `octacam process --last` and `--all`.
  Recordings that drop out of that list after 30 days without being transcoded are named
  in a warning.
- Running `octacam process` again after `--delete-source` and a failed transfer finishes
  the job. It used to skip the recording because its captures were gone.
- `--no-transcode` no longer transfers a video left over from an earlier take in the
  same folder.
- A recording whose `relative_directory` is an absolute path or has `..` in it is
  transferred under its folder's name, inside the transfer destination.
- `--set transfer.delete_after_transfer=false` (or `true`) when starting a recording is
  kept for its later processing.
- NVENC encoder args work for `octacam process` and its grids when only the system's
  ffmpeg has NVENC.
- `octacam jobs cancel` also stops a job started from a background script, and says so
  when a job is still running after 10 seconds.
- Saving the config keeps option names with spaces or dots readable. The Save dialog now
  says that the file's comments are dropped.
- **`kill` and a closed terminal ended octacam in the middle of a take**, without a
  summary and with the trigger board still running. `kill` now ends it like Ctrl-C; a
  closed terminal, or a lost SSH connection, lets the take finish first (under `nohup`
  octacam goes on). A second signal while octacam is stopping no longer cuts that
  short; five of them quit at once.
- **Ctrl-C during `octacam benchmark` left it running** with the cameras in use.
- The update check took the placeholder on PyPI for a release.
- `--set` options of a launch are kept after a save in the GUI; choosing another user
  starts at that user's first free take number.
- Log lines are no longer cut at 80 columns when they go to a file.
- **A camera or trigger board that dies during a take is reported at once, and its
  video is no longer padded to full length.** The operator gets an error after 1 s
  without frames. At the end of a train at most 1 s (or 10 pulses) is still filled;
  a camera that ended earlier keeps its short video, and the take is not in sync.
- **A dead video writer, or more than 5% repeated frames, fails the take's sync
  check** (and so `octacam check`). A dead writer is reported when it happens.
- **A take never waits forever for a camera.** Once the trigger is there, it records
  the cameras that answer; only the wait for an external trigger has no limit.
- **A camera that is unplugged before Start is named in the error**, and the other
  cameras keep their preview. An unplugged camera no longer takes a whole CPU, which
  made the other cameras miss pulses.
- A hanging encoder or network folder no longer blocks Stop or shutting down, and a take
  is refused when its folder does not answer; a finished take that is being written can
  no longer be marked as aborted.
- The grid lasts as long as the longest video; a camera that ended early turns black.
- A take recorded into an existing folder no longer keeps the old timestamps, and a
  summary that cannot be written (a full disk) is reported.
- **The take counter no longer changes the date, the fly or the genotype.** It
  raised the last three digits anywhere in the folder name, so a take without a
  number (`261110/Fly1/anti-reflectionV1`) was followed by one filed under the
  next day (`261111/...`). It now counts only in the take's own name (`001-bhv`,
  `001_250uM`, `trial2`), and a name without a number gets `_002`, `_003`, ...
  **Next fly** resets the same number.
- **A full disk at the end of a take no longer erases its summary.** The
  final summary overwrote the provisional one in place, so a write that failed
  (a disk filled by a long raw take) left an empty file, and a raw take lost
  the geometry `octacam process` needs. The summary and `timestamps.npz` are
  now written to a temp and renamed into place.
- **A misspelled config key is no longer silent.** octacam ignored an unknown
  key without a word, so `fsp = 200` recorded at the default 100 fps. Each
  unknown key is now warned about with the key it probably meant (keys older
  versions read stay quiet), an invalid value's warning says why, and
  `octacam doctor <config_dir>` lists them all as warnings instead of "All
  checks passed".
- **A rate or duration of 0 or below is refused**: from the config (warned
  about, the default applies), from `--set` (an error) and from `--fps` /
  `--duration` (a usage error). `fps = 0` recorded "at 0 fps" and every
  encoder failed.
- **A `[[visualization]]` layout may name an unnamed camera by its serial**,
  as it records, without a false "unknown camera" warning.
- **Ctrl-C during a recording no longer fails every video.** The terminal's
  Ctrl-C reached the capture encoders too (same process group): each ffmpeg
  finalized its file and exited 255 while octacam was still stopping the take,
  so the frames it wrote meanwhile hit a closed pipe and every camera's
  summary read `writer_failed`. The encoders now run in their own process
  group and finish when octacam closes them.
- **A take octacam died during is no longer lost or passed as clean.** Its
  provisional summary (written at the start, counting no frame) stayed, so
  `octacam process` skipped every video as "0 frames" although they held the
  take, and `octacam check` reported it ok. The provisional summary is now
  marked (`provisional`; older ones are recognized), `process` transcodes what
  reached the disk (a raw file sized by its bytes, an encoded one when it
  decodes a frame), and `check` reports the take as interrupted.
- **A rotated or flipped camera no longer misses pulses on large sensors.**
  Baking the View tab's orientation into the video ran a numpy strided copy
  in each camera's grab loop: 8-14 ms per quarter turn of a 2048x2048 frame,
  longer than the 8 ms period at 125 fps, so four such cameras missed 13-20 %
  of their pulses (fake cameras, filled). It now uses OpenCV's kernels
  (0.7 ms; a flip 0.15 ms instead of 0.8 ms), and the same take misses under
  0.5 %.
- **No more false "started N pulse(s) late" on external-trigger rigs.** The
  start check compared when each camera's first frames reached the host, and
  six acA1920s on one USB bus deliver a pulse up to 2.4 periods apart: every
  2-photon take read as out of sync (`sync.ok` False). A take a plugin ended
  once its trigger stopped now proves the common start by frame count (every
  camera spans the whole train), and a camera's latency is its fastest delivery
  in its first second, not the median of its first 16 frames.
- **2-photon processing says less, and only what matters**: one or two
  FrameOut edges past the last saved frame of a capture stopped early is
  expected (logged, no longer a warning); a capture discarded in ThorImage is
  marked "no images saved" in the day's manifest; the manifest is written after
  the renumbering, so it names `RecordingN_*` takes and lists only what is
  still on the share.
- **The transfer copies every file of a recording's `octacam_recording`
  folder**, a plugin's own included (it copied only the files it knew by name,
  so with a delete after transfer a plugin's facts were lost).
- **Saving the rig config from the GUI kept only the tables it knew**: any
  other table (now `[users]`), array of tables or top-level key in the file
  was dropped by the rewrite.
- The triggerbox tab kept every light channel on its CCS pin (D5/D6/D7), so a
  GUI recording armed a channel configured on another `pin` on the wrong line;
  it now keeps the configured pin.
- **pypylon 26.8 answers an unknown node name with a placeholder** instead of an
  error, which made a request for a missing feature or command a 500; it is a
  clean "no such node" again.
- File handles that leaked on error paths: a truncated `timestamps.npz` in
  `octacam check`, an HTTP error in the update check, and ffmpeg's stderr pipe when
  its reader thread failed to start.

- **Saved configs, recording config snapshots and camera parameter files were
  owner-only (0600)**, and `octacam process` copied that mode onto the storage
  share; they now get the umask's permissions like every other octacam output.
- **`octacam process` crashed on a `recording_summary.json` that is valid JSON
  but not an object**; it now warns and skips that recording.
- **flywheel: a serial port that died mid-session still read as ready**; the
  board now shows as not ready and offers a reconnect, like triggerbox and
  twophoton.
- **`octacam flash` without the sketch source reported every board up to date**:
  it now reports the build as unknown (or incompatible from the banner) and a
  flash request exits non-zero.
- **`octacam record --yes` still asked on a terminal before reflashing** a board
  running an old build of its sketch, although `--yes` says "Don't prompt". A
  blank or foreign board is still never flashed unasked.
- **`-c:v:0`/`-codec:v:0` encoder spellings with `-pix_fmt gray` still wrote 4:0:0
  H.264** (flat gray in NVIDIA hardware decoders); they get full-range 4:2:0 too.
- The `doctor --probe-serial` help no longer claims ports held by a running
  session are skipped (on Linux and macOS they are probed).
- **Encoder args with bad shell quoting were accepted by the Record tab**, and
  every camera's writer then failed at record start; they are refused when entered.
- **`octacam doctor --backend auto` (or `all`) reported an unknown backend**
  instead of every tier and the cascade's selection.
- **A benchmark started just after a recording could run while the trigger board
  was being re-armed for preview**, pulsing the trigger line through the
  free-run benchmark: it is now refused until the recording has fully finished.
- **A capture writer whose thread failed to start leaked its ffmpeg process**;
  the camera's recording start now fails cleanly.
- **Two full-sensor FLIR Grasshopper3s could not record together**: each asked
  for 128 stream buffers, more than the kernel's default 1000 MB of USB memory
  holds, and both failed to start ("Could not start acquisition"). A pool that
  does not fit is now halved (down to 16) with a warning naming
  `usbcore.usbfs_memory_mb`.
- **octacam aborted at exit after a FLIR camera failed to start** (exit code
  134, "something still holds a reference to the camera").
- **A take that lost a camera at start still read as synchronized**: a camera
  whose recording did not start now fails the summary's `sync` verdict.
- **`octacam flash` could reset a board the GUI was using** when the config
  directory was given as a relative path: the rig instance lock is now keyed on
  the resolved path, so every spelling of one rig shares one lock.
- **`octacam record` and `octacam benchmark` left the cameras open** when they
  stopped before recording (a declined prompt, no camera opened, a parameter
  load failure).
- **The GUI did not show an incomplete rig**: a persistent warning now names each
  configured camera that did not open, and why.
- **FLIR (PySpin) preview and recording failed to start** when AcquisitionMode or
  the stream buffer mode could not be set; like the ctypes Spinnaker backend,
  only a refused BeginAcquisition fails the start now.
- **A Basler camera raised `AttributeError`** when its trigger source was set after
  it had been closed.
- **The Benchmark tab showed queue peaks "of 20"**: the benchmark now uses and
  reports `record.writer_queue_size`, and an NVENC benchmark reports its NVENC
  encoder arguments.

- **Recorded videos played as flat gray frames in VLC on NVIDIA machines.**
  The default `-pix_fmt gray` wrote monochrome 4:0:0 H.264. NVIDIA's hardware
  decoder (NVDEC/VDPAU, which VLC picks by default) decodes it as a uniform
  gray frame, while software decoders read it correctly. Videos are now written
  as full-range 4:2:0 (`yuv420p` with neutral chroma), and software decoders
  return the same pixel values. The defaults and every bundled rig config now
  say `yuv420p`. A libx264/libx265 `-pix_fmt gray` in an older config or
  recording snapshot is also written as `yuv420p`, so `octacam process` turns
  existing recordings into MP4s that play everywhere. Frames with an odd width
  or height stay 4:0:0, since 4:2:0 cannot encode them.
- **A recording's config snapshot lost the View tab's rotation and flips.** A
  display-form recording bakes each camera's live rotate/flip into its video,
  but the snapshot kept the rig file's values. Relaunching from the recording
  then showed and recorded the cameras unrotated. The snapshot's `[[cameras]]`
  now carry the live transform for every camera the rig config lists.
- **The note about unchecked start alignment read like an error.** Cameras
  that differ in model, frame size, pixel format or exposure deliver a pulse at
  different delays, so their start alignment is not compared. On a rig whose
  cameras differ only in ROI, every take ended with a long, generic "was not
  checked" message. The note now says plainly that it is informational and
  names what differs (e.g. `frame size: top 1024×2048, bottom 2048×1024`).
- **octacam crashed at exit (segmentation fault, exit code 139) on a machine with
  a system pylon install** — every `octacam record`, and pytest, after all outputs
  were written. pylon's GenTL transport layer loaded the system pylon's GenTL
  producers from `GENICAM_GENTL64_PATH` (set by the pylon installer's
  `/etc/profile.d/basler-gentl-path.sh`); they pulled `/opt/pylon`'s `libuxapi`
  into the process beside pypylon's own copy of the same library, and their
  unload at exit jumped into unmapped code. octacam drives Basler cameras only
  through pylon's native transport layers, so it now loads them with
  `GENICAM_GENTL64_PATH` hidden (restored right after). Besides the clean exit,
  pypylon's USB transport layer now binds its own bundled `libuxapi`, not the
  system copy.
- **FLIR Grasshopper3 recordings lost their first two pulses, and could start a
  frame apart** — a GS3 ignores the first two hardware triggers after every
  acquisition start (measured: three 13-pulse trains in one acquisition give 11,
  13, 13 frames; waiting up to 300 ms after `BeginAcquisition` changes nothing,
  and `AcquisitionStatus[FrameTriggerWait]` reports ready after 0.2 ms). So every
  recording's frame 0 was the board's pulse 2, and while the record grab still
  started under the preview's pulses, two cameras starting either side of a pulse
  ended up one frame apart for the whole take (hexaview 260916/Fly4). The
  cameras are now primed with sacrificial pulses (camera lines only, lights
  dark) whose frames are discarded, so frame 0 is the train's first pulse.
  Priming repeats its four pulses until every camera has answered one: on its
  first acquisition after a power-up a GS3 ignored more than four. A camera that
  still answers none within a second is warned about.
- **A recording stops on the trigger train's pulse count** — each camera stopped
  on its own frame count, so a camera that missed pulses caught up on pulses past
  the end of the train and matched the others' count while its frames were
  shifted. A counted train now ends when every camera has its last pulse, or once
  the train is over; a camera that missed the last pulses is padded to it.
- **A recording counts exactly the pulses the triggerbox emits** — the run ended
  on a millisecond clock exactly on a frame edge, racing it, and at a period that
  does not divide the duration (90 fps) it emitted one pulse more. The host now
  plans the run from the firmware's semantics: it ends right after the last
  frame's camera pulses and strobes, and the recording counts what is emitted.
  Above ~400 fps the count may differ by a few pulses from `round(fps × duration)`;
  from ~650 fps the firmware's millisecond run clock cannot end a train exactly,
  and octacam warns.
- **Triggerbox status tokens arrive within USB latency** — the reader waited for
  64 bytes or its 0.2 s timeout, so the board's `R`/`D`/`C` reached the host up to
  200 ms late. The preview cancel before a recording now waits for the board's
  acknowledgement.
- **Incomplete images are counted, not silently discarded** — on the FLIR (PySpin
  and C-API) backends and on the Basler hardware-trigger path; FLIR record grabs
  also use a 128-buffer stream pool (the SDK default of 9 is 72 ms at 125 fps).
  Each FLIR grab logs its first incomplete image, then a running total at most
  every 10 s (debug level in preview).
- **A GUI recording under a managed (triggerbox) preview no longer opens with a
  dark ramp** — the first frames of every recording came out dim and brightened
  back to normal over the next ~7 frames (the hexaview "IR lights flash once at
  record start"). The preview arm kept pulsing the cameras while they switched
  into the record grab, and the recording arm then restarted the board's frame
  clock at an arbitrary phase. A camera in overlapped readout
  (`TriggerOverlap=ReadOut`) delays such an exposure to the end of the previous
  readout while the strobe stays locked to the trigger edge, so the exposures
  slid out from under the strobe and crept back by one period-minus-readout
  (~0.3 ms) per frame. The start now stops the preview grab, cancels the preview
  arm, and only then starts the record grab and arms the board, as headless
  `octacam record` always did (whose frame 0 is the train's first pulse once
  the cameras are primed — see above). A concurrent start, benchmark, settings
  edit or preview restart is refused during that hand-off.

## [0.3.3] - 2026-09-18

### Fixed

Fifteen defects found by a review of the 0.3.2 range, all of which shipped in
0.3.2. Four of them fail *silently* on the rig.

- **A rig no longer records with fewer cameras than its config asks for, silently**
  — a camera that failed to open was dropped with one log line and recording went
  ahead. Nothing compared the configured count against the opened one, so the GUI
  just drew a smaller grid and `octacam record` exited 0: a 7-of-8 session was
  indistinguishable from a healthy one until the data was analysed. octacam now
  tracks the shortfall (`CameraSystem.missing`), logs one `INCOMPLETE RIG` warning
  naming each missing camera and why, reports it in `/api/system`, and makes
  `octacam record` confirm before recording (`--force` to skip).
- **A camera's ROI is no longer silently left at the previous session's** — the
  stale-ROI fix only worked for parameter files that list `Width`/`Height` before
  `OffsetX`/`OffsetY`. Given the other order the zeroed origin was immediately
  re-applied and the following size was rejected against a clamped max, and the
  refusal was logged at *debug*, so the whole take was captured at the wrong
  geometry with nothing visible to the operator. Origins are now applied after
  every size whatever the file order, and a rejected geometry write is a warning.
- **A configured flywheel loop now runs on `octacam record`** — `options.command`
  seeded only the GUI tab (the plugin implemented no `default_start_params`), so
  a headless recording never armed the motor and never said so. Relaunching a
  recording from its own config snapshot therefore did not reproduce its motion.
- **The documented flywheel `options.command` example is valid TOML** — it
  extended an inline table with a dotted key, which is a parse error. Worse,
  `parse_config` swallowed the decode error and returned an all-defaults config,
  so copy-pasting the docs made octacam run with every detected camera, save dir
  `./`, no plugins and no destination. A config that does not parse now raises
  `ConfigError` naming the file and line instead of being silently ignored.
- **A detached job that cannot take its lock now fails instead of running
  invisibly** — it kept going "unmarked", but every liveness check keys off that
  flock: `jobs list` reported it failed while ffmpeg burned CPU, `pause`/`resume`/
  `cancel` all refused it, and `octacam cache clear --all` deleted the directory
  it was still writing into.
- **Two `[[visualization]]` grids no longer rebuild each other forever** — under
  `--no-transcode` the input set is every `*.mp4` in the folder, grids included,
  so building one made the other "older than the videos it composites". Both
  re-encoded on every run, on exactly the flag documented for regenerating grids.
- **The GUI no longer strands itself on the loading placeholder** — a browser
  connecting while the cameras were opening could have its ready descriptor
  overwritten by the handshake's own stale one (newest-only per message kind).
  Nothing re-sends `system`, so only a reload recovered.
- **Shutting down asks again** — the path that actually shuts the server down had
  no confirmation at all, behind a bare icon button next to save-config, and the
  "N other browsers will be disconnected" warning survived only on the path the
  server rejects with 409.
- **Keyboard shortcuts no longer fire behind the shutdown dialog** — the new
  modal was missing from the suppression guard, so bare keys acted on the app
  underneath and Ctrl+Enter started a recording, which then made the pending
  shutdown fail. The guard now finds every modal instead of a hard-coded list.
- **The Save-config button no longer looks live while doing nothing** — it is
  wired in the lazy camera build, so before the cameras arrived (and forever, if
  they failed) clicking it or pressing Ctrl+S silently did nothing.
- **The Connect/Reconnect button is reachable again** — it was hidden behind the
  Record tab's Advanced switch, which is disabled exactly when the socket is
  down, so the recovery control was unreachable by default. It is now always
  shown while disconnected.
- **A failed camera open no longer leaks the whole rig** — an error while loading
  a config left every opened camera claimed for the life of the process, then
  destroyed after `PylonTerminate()`.
- **One odd exception no longer aborts Basler enumeration** — only
  `genicam.GenericException` was caught, so a SWIG `RuntimeError` or an `OSError`
  from the XML download killed the whole rig's enumeration and orphaned every
  still-pending device handle.
- **Starting a recording no longer blocks the GUI's status and Stop** — the
  per-camera parameter export (a full node-map walk over USB, no timeout) ran
  under the controller lock that `/api/state`, the telemetry loop and Stop all
  take. It now runs off the lock, beside the NVENC warm-up.
- **`octacam process` can no longer be parked forever by an idle GUI** — the
  capture-active marker was published for the whole `octacam gui` lifetime, even
  before any camera opened and even when it opened none, and the pause has no
  timeout. The marker is now published only once the GUI holds the cameras, and
  `--ignore-capture` opts out. The launch warning claimed foreground runs do not
  auto-pause, which was the opposite of what the code did.
- Also: `python -m octacam`'s module no longer runs the CLI on plain import
  (missing `if __name__ == "__main__"` guard).


## [0.3.2] - 2026-09-18

### Added

- **Detachable processing** — `octacam process --detach` runs the
  transcode → grid → transfer pipeline as a background job that survives an SSH
  disconnect (no `tmux` needed), printing a job id. Manage jobs with the new
  `octacam jobs` command: `list`, `attach` (a tmux-like live view of the log and
  progress — Ctrl-C detaches without cancelling, reattach anytime), `pause`,
  `resume`, and `cancel`. Job state lives under `~/.cache/octacam/jobs/`.
- **Shut down & process** — the GUI shut-down button now offers to start a
  detached processing job for the session's recordings on the way out; reattach
  from a terminal with `octacam jobs attach`.
- **Recordings are relaunchable configs** — each recording folder's
  `octacam_config.toml` snapshot now holds the settings the recording actually
  ran with, not just the rig file's values. Settings changed live in the GUI are
  written in: the Record tab (fps, duration, trigger source, save method and
  encoder args, …) and each plugin's tab (the triggerbox camera lines and
  lights). Each camera's sensor parameters are read just before it starts
  recording and saved beside the snapshot as `<serial>.pfs`/`<serial>.txt`, so
  unsaved Camera-tab edits (exposure, gain, ROI) are kept too. The folder is
  then a complete config directory for rerunning the same setup; the path
  templates stay unexpanded, so a relaunch still records into a fresh dated
  folder. Previously 19 of 24 snapshots on the test rig disagreed with their own
  summary (e.g. `duration = 300` for a 3600 s take), and exposure/gain were
  recorded nowhere. A snapshot with no live changes is still an exact copy of
  the rig file. Plugins can contribute through a new `snapshot_options` hook.
- **A flywheel rig's loop program is configurable** — the turntable's motor
  pattern (`n_steps`, `step_interval_us`, `rest_duration_ms`, `n_repeats`,
  `init_wait_duration_s`) lived only in the GUI tab, so it could not be set per
  rig and a recording had no record of the motion it ran. `[[plugins]]` now takes
  an `options.command` table that seeds the tab, and whatever was armed is
  written into the recording's config snapshot.
- **The transfer step carries the config** — `octacam process` now copies the
  config snapshot and the camera parameter files to the destination with the
  videos, summary and timestamps, so the archived copy can relaunch the
  recording's setup. These small metadata files are compared by content when
  deciding whether a copy is already there: an edited config is often exactly
  the same size.
- **Cache management** — a new `octacam cache` command inspects and clears
  octacam's on-disk cache under `~/.cache/octacam` (the recording list, detached-
  job logs, and activity markers): `cache info` shows the location, size, and a
  breakdown; `cache path` prints the directory; `cache clear [--all] [--yes]`
  removes the recording list and stale markers (add `--all` to also drop finished
  job logs). Clearing never touches a live capture, transcode, or job.

### Changed

- **Composite grid videos are now opt-in** — `octacam process` used to build a
  `grid.mp4` for every recording, falling back to a layout derived from the rig's
  cameras (or a built-in 7-camera one) when the config named none. It now
  composites only what the config asks for: a rig with no `[[visualization]]`
  entry gets no grid, and pays none of the extra ffmpeg time per folder. Add an
  entry to keep the old behavior — `octacam config` offers to write a near-square
  one for your cameras — and `--no-grid` still skips the configured grids.
- **Preview encodes the cameras in parallel** — one tick used to encode every
  camera's JPEG in sequence on a single worker, so preview cost grew linearly
  with the rig. `cv2.imencode` releases the GIL, so each camera now encodes on
  its own executor task and a tick costs the slowest single camera instead of the
  sum: measured on the test box, eight 2048² cameras on a focused (1:1) tile drop
  from **85 ms to 14 ms**, and a maximized tile while recording from 26 ms to
  4.4 ms — the difference between overrunning the 33 ms refresh interval and
  fitting inside it. Per-camera frame counters are now stamped on the event loop
  rather than in the worker, so nothing shared is touched from the encode threads.

- **Instant GUI startup** — `octacam gui` now binds the web server and serves the
  page *before* opening the cameras. The browser shows the full UI immediately
  (with a "connecting to cameras" placeholder in the preview area); the cameras
  and serial plugins are opened in parallel on a background thread and the grid
  fills in over the WebSocket once they are ready — so time-to-first-paint no
  longer waits on vendor-SDK camera enumeration or a trigger-board handshake. A
  camera-open failure is now surfaced in the GUI instead of aborting the process.
- **Processing auto-pauses during capture** — a running `octacam process`
  (detached or foreground) now pauses between files/folders while an
  `octacam gui`/`octacam record` on the same machine owns the cameras, and
  resumes automatically when they are free — so a background transcode no longer
  competes with a live recording for CPU/GPU/disk. The pause releases the
  encoder between units (it holds no NVENC session while paused), and is
  crash-safe (a crashed gui/record auto-clears the pause).

### Fixed

- **A leftover video from an earlier take is no longer transferred as this
  recording's** — recording into a folder again (confirming the overwrite)
  replaces only the files the new take writes, so the previous take's
  `*.mp4`/`grid.mp4` stayed behind. They looked like finished outputs, so
  `octacam process` skipped transcoding, left them in place and copied them to
  the destination, where they sat next to the new take's summary describing a
  different recording (a real case on the test rig: 1000-frame mp4s beside a
  100-frame take). An output older than the file it was made from is now redone,
  with a warning naming it; the grid is rebuilt when any video it composites is
  newer, and `--dry-run` lists both as work to do.

- **A config rewrite no longer drops a bare-name plugin list** — the loader
  accepts `plugins = ["flywheel"]`, but writing the config back (a GUI layout
  save, or a patched recording snapshot) emitted only `[[plugins]]` tables and
  silently lost the list. Bare names are now written as tables.

- **`octacam process --dry-run` no longer transcodes** — the flag only simulated
  the grid and transfer steps. The transcode step still ran ffmpeg on every
  pending file, so previewing `--all` could spend hours encoding, and a dry run
  started while the GUI owned the cameras paused until the capture ended. A dry
  run now does no work at all: it lists each file it would transcode (and, with
  `-d`, each source it would delete), each grid it would build, and each file it
  would transfer, and only counts what is already done. That makes
  `octacam process --all --dry-run` the way to see what is left to process. The
  grid and transfer plans include the outputs the transcode step would write,
  and a dry run never waits on a live capture.

- **Two `octacam process` runs over one folder no longer destroy each other's
  work** — an in-progress transcode wrote to a temp whose name was derived only
  from the output (`.<stem>.octacam-part<ext>`), and `_atomic_output` deleted
  that name on entry to clear orphans. So a second run (trivially: `--last` in
  two terminals) unlinked the first run's live temp and then renamed a file it
  had not written onto the output; the loser failed with a bare
  `FileNotFoundError` from `os.replace`. Temps are now unique per process and
  call (pid + uuid), matching what `octacam.transfer` already did for copies.
  Orphan reclamation is unchanged in practice and more precise: `_atomic_output`
  holds an advisory `flock` on its temp, so a re-run after a hard kill still
  frees the previous attempt's (possibly multi-GB) disk immediately, while a
  concurrent run's live temp is never touched — no timing heuristic. Temps left
  by an older octacam are still recognised and reclaimed, and the temp keeps the
  output's real extension last so ffmpeg still infers the muxer.

- **A missing `ffprobe` no longer aborts `octacam process`** — the grid
  compositor probed each cell with a bare `ffprobe` off `$PATH`, but `ffprobe` is
  a *separate* binary from `ffmpeg` and imageio-ffmpeg bundles ffmpeg only. On a
  host with no system ffmpeg the probe raised `FileNotFoundError`, which is not
  one of the errors the per-cell guard catches, so it escaped
  `build_grid_video` and killed the whole run — *after* the transcodes had
  finished but *before* the transfer, leaving the recordings un-mirrored. octacam
  now resolves ffprobe next to the ffmpeg it actually uses (so a rig pinning
  `OCTACAM_FFMPEG` probes with that same build rather than an unrelated older
  ffprobe first on `$PATH`; `OCTACAM_FFPROBE` overrides), reports a missing one
  as a skipped grid with the real reason, and treats a per-file probe error as a
  black cell as documented. The probe also now runs with `stdin=DEVNULL` — the
  rule every other ffmpeg-family launch here already followed, so a kill
  mid-probe cannot leave the terminal in no-echo mode — and is bounded by a
  30 s timeout instead of hanging the run on a corrupt or network-backed file.

- **One sick camera can no longer stall startup for minutes** — a USB3 camera
  whose link trains at full SuperSpeed but whose control transfers time out
  enumerates normally, and pylon then retries its first register read for as long
  as it likes: on the test rig a single such camera held `octacam gui` for
  **271 s** inside one `CreateDevice` call (a healthy camera returns in ~0.16 s),
  with no output at all while it did. Enumeration now runs those calls
  concurrently under a shared deadline (15 s by default, override with
  `OCTACAM_BASLER_CREATE_TIMEOUT`); a camera that misses it is reported through
  the existing "present but unusable" path — the rest of the rig comes up
  normally — and its handle is released if pylon eventually hands one over, so it
  is not left for the garbage collector to destroy after `PylonTerminate()`. The
  wait is also no longer silent: octacam names the cameras it is still waiting on,
  and the skip message explains that the link trained but the camera is not
  answering (check `dmesg` for a matching `can't set config` line, then reseat the
  cable), instead of passing the raw SDK text through.
- **A rig no longer pays to enumerate cameras it never asked for** — the auto
  cascade offered every tier the whole USB bus rather than the rig's configured
  serials, so a 2-camera FLIR rig still ran `CreateDevice` on every attached
  Basler (and inherited the stall above when one of them was sick), then dropped
  the surplus handles without destroying them. Each tier is now given the
  requested serial list, so those devices are never touched and the leak is gone.
- **`octacam` now starts on Python 3.10–3.13 again** — the CLI annotated two
  helpers with `JobReporter`, a name imported only under `if TYPE_CHECKING:`, and
  without quotes. Python 3.14 evaluates annotations lazily (PEP 649) so the dev
  machine never saw it, but every older supported interpreter evaluates them when
  the `def` runs: importing `octacam.cli` raised `NameError: name 'JobReporter' is
  not defined`, so **no** command worked (`requires-python` is `>= 3.10`). Both
  annotations are quoted now, matching how the rest of the module already refers
  to type-checking-only names, and a new AST test (`tests/test_typing_hygiene.py`)
  fails on any `TYPE_CHECKING`-only name used in an annotation Python evaluates —
  a check that works on every version, since an import test cannot catch this on
  3.14.
- **Auto strobe duty now shows up in the triggerbox timing plot** — with instant
  (serve-first) GUI startup the triggerbox tab read the camera exposures before
  the cameras were open, and the WebSocket push that fills the rest of the UI in
  never made it re-read them, so a light channel set to "Auto (cover exposure)"
  stayed drawn at its manual duty percent — with the note "no camera exposures
  yet" — for the rest of the session. Only the plot was wrong: an actual arm
  recomputes the on-time server-side, so the board still strobed over the real
  exposure. The tab now re-reads the exposures when that push arrives.
- **Switching rigs no longer fails to open the cameras** — a camera keeps its ROI
  until it is power-cycled, and a GenICam camera's `Width`/`Height` maximum is
  `sensor - offset`, so launching a rig whose config wants the full sensor right
  after one whose config cropped and offset the ROI made the parameter load write
  an out-of-range size (`Height = 2048 must be equal or smaller than Max = 1770`)
  and abort camera initialization for the whole rig. The applier now clears the
  ROI origin before programming the size, then restores the origin the config
  asks for. Affects the flir / spinnaker / pycameleon backends (Basler `.pfs`
  files are applied by pylon, which already ordered this correctly).
- **One unsettable camera parameter no longer takes down the rig** — the FLIR
  (PySpin) backend's typed setters let a raw `SpinnakerException` escape, which
  defeated the parameter applier's deliberate best-effort, skip-and-continue
  guard: any single value the device refused (out of range, bad increment) failed
  the entire startup instead of being logged and skipped.
- **`octacam doctor` no longer breaks the terminal** — the GPU/NVENC probes ran
  ffmpeg encodes with the controlling terminal on stdin, so ffmpeg switched the
  tty to no-echo mode (to watch for keypresses) and left it that way (the
  concurrent session-count probe reliably raced echo off; a timeout-killed probe
  never restored it), making typed input invisible after doctor exited. Every
  ffmpeg probe/transcode/remux launch now runs with `-nostdin` and a redirected
  stdin, so ffmpeg never touches the terminal. The same hardening covers a
  Ctrl-C'd `octacam process` transcode.

## [0.3.1] - 2026-07-11

### Added

- **Update notice** — `octacam doctor` and a dismissible GUI banner tell you when
  a newer release is available on PyPI and print the correct upgrade command for
  your install (pip / uv tool / pipx / conda). Read-only and fail-silent: octacam
  never updates itself, and the check is disabled by `OCTACAM_NO_UPDATE_CHECK` or
  `DO_NOT_TRACK`. Stays silent until octacam is published to PyPI.
- **MIT license** — octacam now ships a `LICENSE` file (MIT, matching SeptaCam)
  and declares it in the package metadata alongside trove classifiers and project
  URLs.

### Changed

- **Compacter `octacam doctor`** — the camera list now collapses same-model
  cameras onto one line (`acA1920-150um: 40018619, 40018631, …`) in both the
  per-backend list and the cascade selection, and every backend (not just Basler)
  labels its cameras with the model name, read without opening the device (from
  the transport-layer node map for flir/spinnaker, or the device descriptor for
  basler/pycameleon). Dropped two low-signal lines (the "GUI port is free" happy
  path and the NVENC `save_method` how-to hint). The `flir`-unavailable message
  now says plainly that only the PySpin wheel is missing (often pruned by
  `uv sync`) and that the ctypes `spinnaker` tier still serves FLIR cameras.

## [0.3.0] - 2026-07-11

The 0.3.0 line is a large step beyond 0.2: octacam gains a multi-vendor camera
backend cascade, trigger-hardware plugins, a frame-rate benchmark, GPU encoding,
one-command post-processing, and a much richer web GUI.

### Added

- **Backend cascade** — `backend = "auto"` resolves each camera to the highest
  available tier: `basler` (pypylon) → `flir` (Spinnaker/PySpin) → `spinnaker`
  (`libSpinnaker_C` via ctypes) → `pycameleon` (libusb floor, always present).
  Multiple backends run at once; sensor params persist as native GenApi TSV
  (`.txt`), so a rig can switch flir↔spinnaker on shared param files.
- **triggerbox plugin** — drives the EPFL common-trigger-circuit (Arduino Nano
  ESP32): self-describing wire protocol v2, three symmetric light channels, and
  server-side auto strobe duty; auto-recovers a wedged USB CDC link.
- **Arduino firmware auto-flash** — per-plugin source-hash fingerprinting and
  one-command flashing (`octacam flash`) via `arduino-cli`.
- **Benchmark / diagnostics** (`octacam benchmark` + a GUI tab) — measures grab,
  encode, and end-to-end ceilings and names the bottleneck.
- **Post-processing** (`octacam process`) — transcode, tile into grid videos,
  and mirror to storage, driven by a per-recording config snapshot.
- **CLI** — `doctor` (install/rig diagnosis; never opens a camera), `config`
  (interactive rig scaffold), Rich-styled help, and a rig instance-lock.
- **Web GUI** — adaptive per-client preview (adaptive resolution, sharp
  maximize, scroll-zoom, server-side crop of the zoomed region), a full
  Camera-tab GenApi node-map browser, plugin tabs in a responsive overflow menu,
  a configurable colour theme, and keyboard shortcuts with a `?` help overlay.
- **GPU encoding** — opt-in NVIDIA NVENC H.264, with the session cap
  auto-detected and overflow falling back to CPU encoding.
- **Recording** — per-frame timestamps in one `timestamps.npz`; a configurable
  writer queue depth (`record.writer_queue_size`, default 64); and a
  trigger-source model (software / managed / external) mirrored in the live
  preview.

### Changed

- `octacam.__version__` is single-sourced from the installed package metadata.
- FLIR `DeviceLinkThroughputLimit` is raised to max at open, and
  `TriggerOverlap=ReadOut` is set best-effort in every backend to lift the
  software-trigger frame rate.
- Every backend restores the config trigger source on save, so a preview's
  software trigger is never baked into a param file.
- Every grab loop is capped at `round(fps × duration)` frames so all cameras
  stop at the same count.

### Fixed

- Hardened teardown and error paths across the recording pipeline (dozens of
  verified robustness fixes); every camera now captures the same frame count.
- Stopped Spinnaker/GenTL teardown crashes — the `spinnaker` ctypes tier exists
  specifically to avoid the Spinnaker GenTL producer's GIL-holding `DevClose`.

### Removed

- The GenTL/`harvesters` backend and the mvIMPACT path — the always-present
  libusb `pycameleon` floor covers the general GenICam-USB3 camera without a
  vendor producer or EULA.

[0.3.3]: https://github.com/NeLy-EPFL/octacam/releases/tag/v0.3.3
[0.3.2]: https://github.com/NeLy-EPFL/octacam/releases/tag/v0.3.2
[0.3.1]: https://github.com/NeLy-EPFL/octacam/releases/tag/v0.3.1
[0.3.0]: https://github.com/NeLy-EPFL/octacam/releases/tag/v0.3.0
