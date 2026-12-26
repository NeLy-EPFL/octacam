# CLAUDE.md

Notes for contributors and coding agents: what is not obvious from the code. octacam previews, records and archives **synchronized video from many scientific cameras** (Basler, FLIR, any GenICam USB3-Vision camera) through a FastAPI web GUI and a headless CLI, drives Arduino trigger and light boards, and processes a day's recordings with one command. It runs on neuroscience rigs, where a take cannot be repeated: losing or misnaming one is the worst bug.

This file holds what every change needs. The rest is where it applies; read it before changing that part, and keep it current when you do.

| Changing | Read |
| --- | --- |
| a take: `controller.py`, `take.py`, `pulses.py`, `writer.py`, `cameras/take.py` | `design/pipeline.md` |
| config files, recording folders, the config snapshot, `process.py` | `design/config-and-files.md` |
| `cameras/` (backends, cascade, software trigger) | `src/octacam/cameras/CLAUDE.md` |
| `plugins/`, `arduino/`, `firmware.py` | `src/octacam/plugins/CLAUDE.md` |
| `web/` | `src/octacam/web/CLAUDE.md` |
| anything that depends on what a camera or board really does | `design/hardware.md` |
| structure (a refactor) | `design/keep.md` |
| releases, conventions shared with deeperfly and spintrack | `CONTRIBUTING.md` |

## Commands

```bash
uv sync                                                # install
uv run pytest tests/test_<what you touched>.py         # warnings are errors
uv run ruff check && uv run ruff format --check
uv run pyrefly check                                   # zero errors
uv run --group frontend pytest tests/test_frontend.py  # browser tests, on their own
uv run --group docs mkdocs build --strict              # a -q would hide a failure
uv run python tests/test_cli_docs.py                   # rewrites docs/cli.md

PYLON_CAMEMU=8 octacam gui configs/emulate_basler      # 8 emulated cameras, no hardware
```

The whole suite takes about 8 minutes. Run it before merging, in parts side by side; `test_pulse_accounting.py`, `test_controller*.py` and `test_writer.py` measure real time, and a run on a busy machine can fail one of them once.

- `develop` is the development line, `main` the stable one. Work on a branch from `develop`.
- **Python 3.14 only.** Annotations are lazy, but Typer, pydantic and FastAPI evaluate theirs at runtime: the names in them must be real imports, not under `TYPE_CHECKING`.
- `.py` files are ASCII (a glyph users see is a `\N{...}` escape), 88 columns, American English. An ignore for ruff or pyrefly carries its reason.
- Commit subjects are imperative, without prefixes. A user-visible change gets a line in `CHANGELOG.md`.

## Testing without hardware

- The **`fake` backend** (`OCTACAM_FAKE_CAMERAS=FAKE-0,FAKE-1`) has every kind of camera feature, models ROI coupling and trigger quirks, and is what tests run on. Prefer it over a mock.
- `tests/conftest.py` gives each test its own cache folder, restores the `octacam` logger (use `caplog`, with `logger="octacam"` for INFO), and stubs board flashing, USB resets and the NVENC session count; a module that tests one of those overrides the fixture by name. Tests open emulated Basler cameras with `backend="basler"`, so the suite never touches the cameras of the machine it runs on.
- `tests/helpers.py`: `wait_until` polls and raises on a timeout, `becomes_true` returns a bool, `camera_stats` builds a camera's take record. Patch a take's timing constants on `octacam.take`.
- The browser tests load the real page in headless Chromium. Add a case whenever a setting gets a control. Playwright's sync API leaves an event loop running, so never collect them together with other files.
- To look at a GUI change, take a screenshot in those tests and read it.

## Layout

```
src/octacam/
  cli/              typer CLI, one module per command group (gui, doctor, wizard=config,
                    record, flash, benchmark, process+check, admin=jobs+cache, users;
                    _common, _signals); the twophoton group is in its plugin
  controller.py     RecordingController: state machine, admission gates, preview arming
  take.py           one recording (Take): start, priming, monitor, teardown, check_sync, files
  pulses.py         trigger-pulse accounting (PulseTracker, PulseClock)
  config.py         octacam_config.toml parsing (pydantic, tolerant per field; ConfigError
                    if unparseable), the live RecordingSettings, save-path/safe-name rules
  config_writer.py  writes config snapshots (inline-table TOML for triggerbox)
  recording_format.py  the recording on disk: layout, discovery, summary/timestamps schema
  files.py          atomic text writes, partial temps, flock liveness
  locks.py          the rig instance lock
  ffmpeg.py         ffmpeg toolchain: discovery, encoder/NVENC probes, 4:2:0 policy, quiet_argv
  writer.py         capture writers (AsyncFrameWriter → ffmpeg pipe or raw) + overload policy
  transform.py      DisplayTransform (rotate/flip)
  process.py        octacam process: ProcessOptions, run, transcode/grid/transfer phases
  process_jobs.py   detached process jobs; the run's worker, reporter and pause gate
  transcode.py      octacam process → one transcode_file into an atomic partial output
  grid.py           octacam process → grid videos (xstack; opt-in via [[visualization]])
  transfer.py       octacam process → mirror recordings to storage
  check.py          octacam check: screen recordings for missed pulses / desync
  session_cache.py  remembers recording folders for `process --last/--all`
  diagnostics.py    the frame-rate benchmark engine
  firmware.py       Arduino sketch fingerprinting + arduino-cli flashing
  serial_ports.py   serial-port detection, USB bus-reset recovery
  updates.py        the read-only update notice
  users.py          who records: [users.<initials>], paths suggested from the others'
  disk_space.py     free space, and whether a folder answers, without blocking
  trigger.py        precise periodic callback timer (the software trigger's pace)
  cameras/          backends (below): base.py (CameraBackend, Camera), take.py (CameraTake,
                    CameraStats), system.py, registry.py, genicam.py, one module per backend
  plugins/          serial hardware (triggerbox, twophoton, flywheel) on serial.py's SerialPlugin
  web/              FastAPI GUI: app.py, hub.py, preview.py, state.py, per-area routers, static/
arduino/            triggerbox, 2photon_trigger, stepper_motor sketches
configs/<rig>/      octacam_config.toml + per-camera sensor files (.pfs / .txt)
tests/              pytest suite (fake backend + faked SDK facades)
docs/               Material for MkDocs site (published to GitHub Pages)
```

## Rules that cross areas

Recording:
- Frame k of every camera's video is trigger pulse k. A missed pulse is filled with a repeat, never left out; only a writer that cannot keep up at all skips frames, and then `sync.ok` is false.
- Order at the start: stop the preview's trigger, start the record grab, prime until every camera answers, arm the counters, start the train. Order at the end: trigger, grab loops, plugins, writers, summary; from the writers on it waits for the recording folder, which may hang.
- Plugin hooks, camera reads over USB and file system calls on a mount never run under the controller lock: Stop and the status must always answer.
- `retrieve()` never raises, a helper thread never dies silently, and a wait has a limit.
- What goes wrong during a take is said during the take (`controller.event`), and the summary's `sync` verdict fails for it. A take never looks better than it was.
- A summary is written when a take starts (`provisional`) and replaced when it ends. Ctrl-C, `kill` and a closed terminal all go through the teardown (`cli/_signals.py`).

Files:
- An existing take is never overwritten unasked. A launch starts at the first take number not recorded yet, and `record` without a terminal refuses unless `--force`.
- Files are written to a temporary name beside the target, synced and renamed (`files.py`).
- `process` never trusts an output older than its source, never takes a grid as input, and deletes a local file only after its copy was read back and compared.
- Recording folders of every age stay readable: write the `octacam_recording/` layout, read both (`recording_info_dir`, `find_recordings`, `walk_folders`).
- Never write 4:0:0 H.264: NVIDIA's decoder shows it as flat gray.

Hardware:
- Cameras open through `CameraSystem.for_config` only, and are closed on every way out. A rig with fewer cameras than its config says so everywhere.
- pylon is entered through `basler.tl_factory()` only: loading the system's GenTL producers crashes the process at exit.
- Every backend records Mono8, and `Software` is never a saved trigger source: it is what an earlier preview left behind.
- No GenTL (`.cti`) backend: it was tried and removed.
- A board is never flashed unasked unless it runs another build, or an older protocol, of its own sketch. A change to a sketch changes its build hash, and every rig then has to reflash.
- One octacam per rig config (`locks.instance_lock`: `gui`, `record`, `benchmark`), and a serial port is opened exclusively; `doctor` only looks and never opens a camera.

Command line:
- Every command is wrapped in `cli._common.command`: `-v`, one-line errors, exit codes 0, 1, 2 (usage), 130 (Ctrl-C). A command that reads a rig config takes `--set`. An omitted selection never means everything.
- Typer brings its own fork of click without `flag_value`: `process --last` parses its optional value in `ProcessCommand` (`cli/process.py`).
- `diagnostics.py` has a grab loop of its own on purpose: it measures each stage alone and keeps the recording path free of measuring. A rig with a hardware trigger is judged by the free run.
