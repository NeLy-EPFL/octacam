# Recording

You can record from the [web GUI](gui.md)'s **Record** tab or headlessly with
`octacam record`. Both write the same outputs and both remember where they
recorded so [`octacam process`](processing.md) can find the results later.

## Headless recording

```bash
octacam record <config_dir>
```

Encoding, save method, transform, and the save-directory template all come from
the config's `[record]` section (see [Configuration](configuration.md)). The
options override only the day-to-day values:

| Option | Purpose |
| --- | --- |
| `--fps`, `-f` | Frame rate (default: from config). |
| `--duration`, `-d` | Duration in seconds (default: from config's `duration`/`duration_unit`). |
| `--out`, `-o` | Save directory, overriding the templated location. |
| `--user`, `-u` | Whose recording it is: [their](configuration.md#users) transfer destination and plugin folders. Default: the last user on this machine. |
| `--force`, `-F` | Overwrite a take in the save directory, and record with cameras missing, without asking. |
| `--yes`, `-y` | Before recording, reflash without asking a serial plugin's board that runs an old build of its firmware (a blank or foreign board is only warned about; use `octacam flash`). |
| `--plugin <name>` | Enable a [plugin](plugins.md) (repeatable). |
| `--no-plugins` | Disable all plugins for this run. |
| `--set KEY=VALUE` | Override any config key for this take by its dotted path (`--set record.save_method=raw`); repeatable. `--fps`, `--duration` and `--out` win over it. |
| `-v`, `--verbose` | Debug messages, and a traceback on errors. |

```bash
octacam record configs/my_rig --fps 100 --duration 10
```

Each run takes the next free take number of the config's template (`001`, `002`, …),
also past takes that `octacam process` has moved away. When the folder you name with
`--out` already holds a take, or a camera is missing, octacam asks before it records.
In a script there is nobody to ask, so it records nothing and exits with 1 unless you
pass `--force`.

Ctrl-C, or `kill`, ends the take early and writes its summary; give it a few seconds.
Closing the terminal lets the take run to its end. A take that still waits for an external
trigger ends with the terminal.

## Recording outputs

Each recording gets its own save directory. It shows just the videos; everything
else the recording writes goes into an `octacam_recording/` subfolder:

```text
001-bhv/                        # the recording folder
├── cam0.mkv                    # one video per camera (.raw for a raw dump;
├── cam1.mkv                    #   .mp4 once `octacam process` transcodes it)
├── grid.mp4                    # composite grid, if `octacam process` builds one
└── octacam_recording/
    ├── recording_summary.json  # frame accounting, sync verdict, settings
    ├── timestamps.npz          # per-frame timestamps (record.save_timestamps)
    ├── octacam_config.toml     # the config snapshot
    ├── 40001978.pfs            # each camera's sensor parameters
    └── 17475187.txt
```

The summary's per-camera `file` entries name the videos relative to the
recording folder, not to `octacam_recording/`.

!!! note "Older recordings"
    Recordings made before the `octacam_recording/` subfolder existed keep these
    files flat, beside the videos. They keep working with every command —
    `octacam check`, `process` (transcode, grid, transfer) and relaunching with
    `octacam gui` — which read either layout.

### The recording summary

`recording_summary.json` holds what matters for checking a trial: per camera the
recording fps, the start timestamp and the frame accounting described below,
plus the session start wall-clock time, the recording settings, the trigger
train the recording was counted against (`pulse_train`), whether the take
`completed` (ran to its end rather than being stopped) and a cross-camera `sync`
verdict with its warnings and informational `notes`.

octacam writes a provisional summary (`provisional: true`, no frames counted)
when a take starts and replaces it when the take ends. If octacam dies during
the take (a crash, a hard kill, a power cut), that provisional summary is what
stays: `octacam check` reports the recording as interrupted, and `octacam
process` still transcodes the frames that reached the disk.

### Frame alignment and missed trigger pulses

A camera that misses a trigger pulse delivers no frame for it, and nothing in
its frame stream says so — the next frame just arrives one period late. Counting
frames cannot tell such a camera from a healthy one, so octacam assigns every
frame to the **trigger pulse that exposed it**: from the camera's hardware
timestamps on a hardware trigger (an interval of k periods is k-1 missed
pulses), from the trigger's sequence number on the software trigger.

On a trigger train octacam drives itself (`trigger_source = "software"` or
`"managed"`):

- **Frame k of every camera's video is pulse k.** A missed pulse is filled with
  a repeat of the previous frame, and so is a frame the writer queue could not
  accept during a brief stall, so a camera that misses pulses stays aligned with
  the others instead of drifting a frame behind for the rest of the take.
- If the encoder or disk **cannot keep up at all** (more than a queue's worth of
  refused frames before it catches up), padding would only make it worse — a fill
  costs as much to write as a real frame. From then on that camera's refused
  frames are **skipped** (`writer_skipped`), the `sync` verdict fails, and
  `pulse_index` in the timestamps is the frame-to-pulse map. Lower the fps or
  resolution, use a faster encoder, or raise `record.writer_queue_size`.
- The recording **stops on the train's pulse count**: every camera ends on the
  train's last pulse, not on its own frame count. A camera that missed at most the
  last 10 pulses, or the last second, is padded to it. One that stopped earlier keeps
  its shorter video, and the take is not in sync.
- Before the train, the cameras are **primed** with a few sacrificial pulses,
  camera lines only, lights dark, whose frames are discarded. A FLIR
  Grasshopper3 ignores the first two triggers after its acquisition starts; without
  this every recording lost its first pulses, and two cameras starting either side
  of a pulse ended up a frame apart for the whole take. Priming repeats until every
  camera has answered a priming pulse, because a Grasshopper3 just powered up
  ignores more than two. A camera that answers none is reported: it may start the
  recording late, or not be receiving the trigger.

Per camera the summary reports:

| Field | Meaning |
| --- | --- |
| `frames` | Video frames written (fills included) — the train's pulse count on a completed octacam-driven train. |
| `missed_pulses`, `missed_pulse_indices` | Pulses the camera delivered no frame for. |
| `writer_dropped` | Frames the camera delivered but the writer queue refused. |
| `dropped`, `dropped_indices` | Every video frame that is a fill (missed + writer-refused). |
| `late_frames`, `late_pulse_indices` | Frames exposed markedly after their pulse (e.g. a camera that fired on the trigger pulse's falling edge). |
| `writer_skipped`, `writer_skipped_pulse_indices` | Writer-refused frames that were skipped, not filled, because the writer could not keep up at all (see above). |
| `extra_frames` | Frames discarded because they belong to no pulse of the train. |
| `stream` | The camera SDK's own transport counters over the recording (lost, incomplete, … frames). A missed pulse with none of these is a trigger the camera never exposed, not a transport loss. |
| `start_offset_pulses` | 0 when this camera's first frame is the same pulse as the others' (checked from when each camera's first frames arrived; positive = started that many pulses late). Only cameras with the same model, frame size, pixel format and exposure are compared — their frames take equally long to arrive — and `sync.notes` says which were not. On an external trigger whose source reported how many pulses it sent (a 2-photon take synced with ThorImage, on a board that counts them), a camera spanning all of them settles it instead. |

On an **external** trigger (a source octacam does not drive) the train's length
is unknown and it may be irregular by design, so missed pulses are **reported,
not filled** — use `pulse_index` in the timestamps to line the cameras up.

Missed pulses and the other anomalies also appear as warnings in the GUI's
event log while recording, and each tile's *dropped* counter includes them.

### Per-frame timestamps

With `record.save_timestamps = true`, each recording also writes a single
compressed `octacam_recording/timestamps.npz` holding every camera's per-frame
series, one entry per **video** frame, keyed by camera name:

| Key | Type | Meaning |
| --- | --- | --- |
| `"<name>/timestamp_ns"` | int64 | Hardware timestamp of the frame (for a fill: when its pulse was due). |
| `"<name>/dropped"` | bool | The frame is a fill, not an image of its own pulse. |
| `"<name>/missed"` | bool | Of those, the camera never delivered that pulse. |
| `"<name>/pulse_index"` | int64 | The trigger pulse the frame stands for. |
| `"<name>/arrival_ns"` | int64 | Host wall-clock time the frame was delivered (0 for a fill). |

```python
import numpy as np

d = np.load("001-bhv/octacam_recording/timestamps.npz")
ts = d["cam0/timestamp_ns"]  # nanoseconds
real = ~d["cam0/dropped"]  # frames that are images of their own pulse
gaps_ms = np.diff(ts[real]) / 1e6  # inter-frame gaps between real frames
```

Where each camera's timestamps came from — hardware (the camera/SDK clock) or
host wall-clock fallback — is recorded per camera as `timestamp_source` in
`recording_summary.json` (see its `timestamp_note`). Hardware timestamps are
free-running per-camera counters: precise for one camera's relative timing, but
not wall-clock and not aligned across cameras.

### Checking recordings

`octacam check` screens recording folders (or whole directory trees) for missed
pulses, unequal frame counts, a start offset between cameras, late exposures and
camera-clock jumps, and exits 1 if any recording has a problem. A directory is
searched for recordings of either layout; an `octacam_recording/` subfolder is
never mistaken for a recording of its own:

```bash
octacam check ~/octacam/data/hexaview/260917          # every recording under it
octacam check -q /mnt/lab/data/experiment             # only the ones with problems
octacam check --json rec/001 > check.json
```

Recordings made with pulse accounting (summary `schema_version` 4) are checked
from the recorder's own accounting: per frame from `timestamps.npz` when it was
saved, otherwise from the summary's per-camera counts, which are authoritative.
The recorder's own `sync` verdict counts: a failed one is a problem. Unequal frame
counts are only a warning when the take was aborted or stopped before its train
ended (`completed` false). An `.mp4` with another number of frames than its take is a
problem too. An interrupted take (above) fails the check, as does a
folder whose summary or timestamps cannot be read (reported as *unreadable*).

Recordings made before octacam counted pulses (summary `schema_version` < 4)
are checked by re-deriving the pulse of every frame from `timestamps.npz` —
without it there is nothing to check, and a camera whose timestamps are host
delivery times rather than a camera clock is skipped with a warning. Each missed pulse there shifts every later
frame of that camera one pulse behind a camera that did not miss it. A start
offset is found by lining up the trigger source's own timing events (the start of
a train, a late pulse), which reach every camera at the same pulse; when a
recording has too few of them it is reported as undetermined.

### The embedded config snapshot

Each recording also saves its config into its `octacam_recording/` subfolder: a
copy of the rig's `octacam_config.toml` updated with everything changed live in
the GUI, plus each camera's sensor parameter file. That makes the subfolder a
complete [config directory](configuration.md) for the setup the recording
actually used:

- **`[record]`** holds the settings the recording ran with (fps, duration,
  trigger source, save method and encoder args, …), even when they were changed
  in the **Record** tab and never saved to the rig config.
- **`[[plugins]]`** holds each plugin's live settings, e.g. the triggerbox camera
  lines, light channels and dim levels as set in its tab.
- **`[[cameras]]`** holds each camera's rotation and flips as set in the
  **View** tab, which a display-form recording bakes into its video. (Only
  cameras the rig config already lists are updated. Tile layout is saved only by
  **Save**.)
- **`<serial>.pfs` / `<serial>.txt`** are read from each camera just before it
  starts recording, so they include **Camera**-tab edits (exposure, gain, ROI, …)
  that were never saved. The rig's other parameter files are copied too.

If nothing was changed live, the snapshot is an exact copy of the rig's file,
comments included. The `directory` / `relative_directory` templates are always
kept as written; the path this recording used is stored in its summary.

To record again with the same setup, copy those files into a new config
directory and launch from it. The copy on your storage works too, since
`octacam process` transfers the config along with the videos:

```bash
mkdir -p configs/wt-rerun
rsync -a --include='octacam_config.toml' --include='*.pfs' --include='*.txt' \
  --exclude='*' /mnt/store/matthias/260620-wt/Fly1/001-bhv/octacam_recording/ \
  configs/wt-rerun/
octacam gui configs/wt-rerun
```

(For an older recording with its files flat beside the videos, drop the
`octacam_recording/` from the source path.)

New recordings go to the templated save directory, with today's date and the next free
take number. You can also run `octacam gui <recording folder>` directly: octacam
finds the config in its `octacam_recording/` subfolder (or, for an older
recording, in the folder itself), but a GUI *Save…* would then write into that
recording.

The snapshot is also what lets `octacam process` transcode, build grids, and
transfer with no `--config` flag: it reads the encoder args
(`[transcode].ffmpeg_params`), grid layouts (`[[visualization]]`), and transfer
destination (`[transfer]`) straight from the embedded copy. See
[Processing](processing.md).

!!! note "Recording into a folder twice"
    Confirming the "directory already exists" prompt overwrites the files the
    new take writes, but the previous take's transcoded `.mp4`/`grid.mp4` stay
    behind. `octacam process` notices they are older than the recording they sit
    with and redoes them, rather than transferring a video from the earlier take.
    Likewise, recording into a folder that holds an older flat-layout take leaves
    that take's flat summary and config where they are (octacam never deletes
    them); every command then reads the new take's `octacam_recording/`.

## Transformed vs raw frames

By default frames are saved **transformed**: each camera's rotation/flips (as set
in the GUI's **View** tab) are baked into the video, so the file matches what you
saw on screen.

- Set `record.save_transformed = false` to save the raw, untransformed sensor
  image instead. This is also toggleable live in the GUI's **Record** tab.
- A raw recording (`record.save_method = "raw"`) writes only a `.raw` byte dump
  per camera. Its width/height/pixel-format/fps live in the recording's
  `recording_summary.json`, so `octacam process` can transcode it later without
  a per-camera sidecar.

## Where recordings go

The save directory is templated from the config's `[record]` section
(`directory` joined with a `strftime`-expanded `relative_directory`), so trials
sort themselves into a `.../date/subject/trial` tree automatically. See
[Configuration → `[record]`](configuration.md#record).

octacam notes every finished recording in a small cache (`~/.cache/octacam`), so
you never have to retype paths when processing — `octacam process --last`,
`--last session`, and `--all` read it. See
[Processing → Selecting recordings](processing.md#selecting-recordings-from-the-cache).
