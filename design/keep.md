# What a refactor must keep

Load-bearing behavior and knowledge, one line each: most of it was learned from a failure on a rig, and the module it belongs to explains it. The list comes from the refactor of October 2026; the plan itself is in the git history (`design/refactor-plan.md` before December 2026).

`updates.py` stays as it is, silent until octacam is on PyPI.

**Controller and pipeline:**
- Plugin hooks run off the controller lock, behind `hooks_done`; a stop never overtakes the arm.
- Camera control is locked while recording, diagnosing or starting.
- The parameter export and delivery profiles are read off the lock, before `start_record`.
- A managed preview's arm is canceled before the record grab starts.
- Priming runs until every camera answers, within a budget.
- The train end is anchored after the arm returns.
- The completed-train `fill_to`.
- Teardown order: trigger → grab loops → plugins → writers → summary.
- The `_tearing_down` gate.
- The monitor-crash guard that forces idle.
- Snapshot rules: the directory templates are never patched; a byte-verbatim copy when nothing changed live.

**Pulses, fills and sync:**
- Per-interval rounding against the measured period.
- 128 s wrap folding.
- The one-sided host check.
- Fill, don't skip, except for sustained writer overload (skip, `sync.ok` false).
- Fill rows are stamped from the tracker clock, never 0.
- `check_sync` compares only cameras with the same delivery profile; the software trigger records offset 0.

**Software-trigger hand-off:**
- One frame per trigger fired.
- Outstanding triggers are answered oldest-first, under the answer deadlines and the priming deadline.
- Stale-trigger drop.
- The camera-clock stale-image check with its settled reference.
- The drain window.
- The `PRIMING_TRIGGER`/`UNMATCHED_TRIGGER` meanings.
- `PENDING_MAX` drops the newest.
- The fake's `fetch_blocks`.

**Camera and backends:**
- `retrieve()` never raises.
- `TriggerOverlap=ReadOut` on the GS3.
- ROI: zero the origins, apply the offsets last, warn loudly.
- Typed setters raise `BackendError`, never a raw SDK exception.
- `normalize_trigger_source` on save.
- Mono8 guards.
- Pylon:
  - the `tl_factory`/GENICAM_GENTL64_PATH rule;
  - DestroyDevice before PylonTerminate;
  - the non-`with`, non-daemon CreateDevice pool with a deadline;
  - the straggler release.
- FLIR:
  - the 128-buffer rationale;
  - argtypes on 64-bit;
  - CDLL releases the GIL;
  - release every image;
  - release the System last;
  - stride handling.
- pycameleon:
  - exclusive borrow;
  - bounded receive.
- The fake's two-way ROI coupling and its silent ignore.

**Writer and ffmpeg:**
- Never write 4:0:0 H.264 (`_playable_pix_fmt`); odd sizes stay 4:0:0.
- `-color_range` tags while `out_range=full` converts.
- `-nostdin` with `stdin=DEVNULL` on every launch except the capture pipe.
- The real one-frame encoder probe.
- NVENC `-cq`; the session probe runs off the lock.
- `bufsize=0`.
- Fills ride on the next item.
- Atomic partial temps (`files.py`: partial naming, `flock_held`): real extension last, pid+uuid names, flock liveness, `glob.escape`.

**CLI:**
- fd limit.
- SO_REUSEADDR port check.
- The flock instance lock.
- Close the cameras on any failure after open.
- Capture-active marker only after the cameras attach.
- Shutdown order.
- uvicorn's ws settings.
- Doctor scan: SDK imports on the calling thread, `tl_factory` before the workers.
- `is_stale` mtime rule.
- Grids never take a grid as input.
- Detached-job argv uses absolute paths.
- `_inject_default_last` (the typer fork).
- `record`:
  - the incomplete-rig gate;
  - `default_start_params`;
  - `controller.close()`;
  - the zero-frame exit.
- The benchmark exit rule of a hardware-triggered rig: the free run decides.

**Web:**
- Sync `def` handlers.
- One executor task per camera encode, by value.
- `_preview_factor`'s HiDPI guard and `ceil`.
- Never merge different crops.
- Newest-only queues.
- Mount order (plugins before the SPA catch-all, no `html=True`).
- WebSocket hooks in the executor.
- Shutdown returns 202.
- Camera-name sanitization.
- Shortcut invariants.
- grid.js pointer capture only past the drag threshold.

**Plugins and firmware:**
- Serial link:
  - `_read_chunk` blocks for one byte, then drains;
  - `_mark_broken`.
- triggerbox:
  - arms serialized;
  - `on_preview_stop` waits for 'C';
  - USB-reset retry never on a reject;
  - `plan_train` mirrors `triggerbox.ino`;
  - `trigger_train` makes no camera reads;
  - `PIN_LABELS` is the single source of truth.
- twophoton's banner and its cancel-on-every-stop.
- flywheel:
  - the identify sentinel;
  - the JogClock generation counter;
  - jog ownership.
- Never auto-flash a blank or foreign board.
- The re-entrant port lock across close → upload → reopen.
- The process-group kill.
- `reset_usb_device`.
- `resolve_device` never guesses.

**Config and recording files:**
- `ConfigError` on an unparseable file.
- `_scalar_str`.
- The `writer_queue_size` floor.
- `resolve_config_dir` rules.
- None values are omitted from TOML.
- Inline tables.
- Both recording layouts are read forever; the subfolder summary wins.
- transfer:
  - temp file → fsync → verify → rename;
  - size-only skip;
  - metadata compared by content.
- check:
  - capped lists are never counted;
  - schema-4 start offsets are never re-derived;
  - an unreadable recording is a problem, not an exception.
