# Configuration

A **config directory** describes one rig. It holds:

- one `octacam_config.toml` — camera names, display layout, and the
  recording/encoding/transfer settings, plus the [camera backend](backends.md);
- one per-camera **sensor parameter file** — `<serial>.pfs` for Basler,
  `<serial>.txt` (the native GenApi feature-persistence TSV) for FLIR/GenICam,
  written by the GUI's *Save…* dialog.

Every recording folder also holds a config directory: its `octacam_recording/`
subfolder is a snapshot of the setup it was recorded with, and
`octacam gui <recording folder>` launches from it (see
[Recording](recording.md#the-embedded-config-snapshot)).

Everything below is optional and has a sensible default — an empty or missing
`octacam_config.toml` uses all detected cameras with defaults. octacam parses the
file **leniently**: a malformed value is warned about and falls back to its
default rather than crashing the rig, and a key octacam does not know (often a
typo) is warned about with the key it probably meant. `octacam doctor
<config_dir>` lists every such warning, so check a new or edited config with it.

See [configs/](https://github.com/NeLy-EPFL/octacam/tree/main/configs) for
complete, working examples.

## Scaffolding a config

You rarely have to write the file by hand. `octacam config` walks you through it:
it auto-detects the connected cameras (through the backend cascade, so a mixed
Basler + FLIR + GenICam rig is picked up in one go), prompts for the record and
transfer settings, writes an `octacam_config.toml`, and snapshots each camera's
current sensor parameters into a per-camera file.

```bash
octacam config <config_dir>    # or omit the dir to be prompted for a name
```

By default the wizard opens each detected camera once to save its current sensor
parameters into a `<serial>.pfs` (Basler) or `<serial>.txt` (FLIR/GenICam) file. A
camera that is busy — held by a live session — is skipped with a warning; you
can capture its parameters later from the GUI's *Save…* dialog. Pass
`--no-snapshot-params` to skip that step entirely (enumeration only, no camera is
opened). Pass `--backend basler|flir|spinnaker|pycameleon|fake` to pin
the rig to one backend instead of auto-detecting, or `--force` to overwrite an
existing file. The wizard
deliberately leaves the **visual**
settings — per-camera window placement, rotation, and the grid — to `octacam
gui`, which tunes them against a live preview; run it next on the new directory.
Everything the wizard writes stays hand-editable afterward.

## Top level

```toml
# backend = "auto"   # "auto" (default) | "basler" | "flir" | "spinnaker" | "pycameleon" | "fake"
```

`backend` is optional. Omit it (or set `"auto"`) and the rig runs the preference
cascade: each camera is claimed by the best available driver that sees it (vendor
SDK for Basler/FLIR → the Spinnaker C-API tier → the always-present pycameleon
floor), so Basler, FLIR, and other GenICam cameras can run together in one config,
each keeping its own parameter-file format. Set a concrete value to pin the rig
to a single backend. See [Camera backends](backends.md).

## `[record]`

Controls capture and how frames are written.

```toml
[record]
fps = 100.0
duration = 5.0
duration_unit = "seconds"      # frames | seconds | minutes | hours
trigger_source = "software"    # software | managed | external

directory = "/data/octacam"
relative_directory = "%y%m%d-genotype/Fly1/001-bhv"   # strftime template

save_method = "ffmpeg"         # ffmpeg | nvenc | raw
ffmpeg_params = "-c:v libx264 -preset ultrafast -crf 18 -pix_fmt yuv420p"
save_transformed = true
save_timestamps = false
```

| Key | Default | Meaning |
| --- | --- | --- |
| `fps` | `100.0` | Frame rate (above 0). |
| `duration` | `5.0` | Recording length, in `duration_unit` (above 0). |
| `duration_unit` | `"seconds"` | `frames` \| `seconds` \| `minutes` \| `hours`. |
| `trigger_source` | `"software"` | `software`, `managed` (octacam drives the hardware trigger), or an `external` hardware trigger. |
| `preview_trigger_source` | `"auto"` | How preview is triggered so it approximates the recording: `auto` (mirror `trigger_source`), `software`, or `free_running`. |
| `directory` | `"./"` | Base save directory. |
| `relative_directory` | `""` | Sub-path appended to `directory`; a `strftime` template (e.g. `%y%m%d/…`), so trials sort into a date/subject/trial tree. The date is filled in when octacam starts; a GUI left open overnight warns when the folder still has the old one. |
| `save_method` | `"ffmpeg"` | `ffmpeg` (video encoded on the CPU), `nvenc` (H.264 encoded on an NVIDIA GPU) or `raw` (a `.raw` byte dump per camera). |
| `ffmpeg_params` | ultrafast x264, see above | Encoder args used at record time. octacam writes Mono8 frames as full-range 4:2:0 (`yuv420p`, neutral chroma), so the pixel values are unchanged. An older `-pix_fmt gray` (monochrome 4:0:0) is also written as `yuv420p` for libx264/libx265, because NVIDIA hardware decoders (VLC's default on an NVIDIA machine) show 4:0:0 H.264 as flat gray frames. Frames with an odd width or height stay 4:0:0, since 4:2:0 can't encode them. |
| `nvenc_params` | `-c:v h264_nvenc -preset p5 -tune hq -rc vbr -cq 16 -bf 0 -pix_fmt yuv420p` | Encoder args used at record time with `save_method = "nvenc"`. |
| `max_nvenc_sessions` | what the GPU allows | How many cameras to encode on the GPU at once; the others are encoded on the CPU. With `save_method = "nvenc"`, `octacam doctor <config_dir>` prints what the GPU allows. |
| `writer_queue_size` | `64` | Frames each camera may have waiting for its encoder. More rides out a longer stall and takes more memory (this many frames per camera). |
| `save_transformed` | `true` | Bake each camera's rotation/flips into the file (see [Recording](recording.md#transformed-vs-raw-frames)). |
| `save_timestamps` | `false` | Also write a single compressed per-frame timestamp file (`timestamps.npz`, in the recording's `octacam_recording/` subfolder) covering all cameras. |

## `[transcode]`

Encoder args `octacam process` uses to re-encode recordings to archival mp4.
Usually a slower preset than the record-time params. `slow` is a good choice:
`veryslow` takes more than twice as long for files about 2% smaller.

```toml
[transcode]
ffmpeg_params = "-c:v libx264 -preset slow -crf 20 -pix_fmt yuv420p"
jobs = 2                             # videos transcoded at once (default)
```

`jobs = 2` suits a machine with many cores, where one encode leaves most of them idle. Set `1` on a small machine, or for a GPU encoder with few sessions.

## `[transfer]`

Where `octacam process` copies finished outputs. Omit the whole section to
disable transfer.

```toml
[transfer]
directory = "/mnt/store/matthias"    # strftime %-codes expand here too
checksum = true                      # content-verify each copy (default)
delete_after_transfer = false        # keep the local recording (default)
```

| Key | Default | Meaning |
| --- | --- | --- |
| `directory` | `""` | Destination base folder; recordings mirror into it under their relative directory. Date codes such as `%y%m%d` mean the day of the recording. Blank disables transfer. |
| `checksum` | `true` | blake2b content-verify each copy. `false` = faster size-only verify. |
| `delete_after_transfer` | `false` | Remove the local recording once every file in it is accounted for at the destination: content-verified copies, and each capture once its mp4 is there. See [Deleting the local copy](processing.md#transfer). |

See [Processing → Transfer](processing.md#transfer).

## Users

`[users.<initials>]` lists who records on this rig, each with where their data
goes. Picking a user (the Record tab's **User**, or `--user MD` on `gui` and
`record`) replaces `[transfer].directory` with theirs, gives each plugin their
own folders (a sub-table named after the plugin), brings back the folder name they
used earlier that day (else the config's), and notes them in each recording's
summary. The last user is remembered on this machine; `octacam record` without
`--user` records as them, and warns so, naming where the data goes.

```toml
[users.MD]
name = "Matthias Durrieu"
transfer_directory = "/mnt/upramdya_data/MD/BallPushing_Imaging"

[users.MD.twophoton]
source = "/mnt/windows_share/MD"     # the plugin's per-user option
```

Users are kept in each rig's own config, as rigs rarely share paths. Nobody
needs to edit them by hand: **+ Add yourself…** in the User list (or
`octacam users add <config> <INITIALS>`) asks for the initials and suggests
the folders from the other users' (the same root, your own initials folder),
checking that each exists. Initials folders found beside the users' on the NAS
appear in the list as people who can be set up in one click. Adding a user
appends their block to the config and leaves the rest of the file as it is.
`octacam users list <config>` shows them all.

| Key | Meaning |
| --- | --- |
| `name` | Shown in the user list. |
| `transfer_directory` | Their transfer destination; blank keeps `[transfer].directory`. |
| `[users.XX.<plugin>]` | That plugin's per-user options (the 2-photon plugin: `source`). |

## `[[cameras]]`

One entry per camera, keyed by serial number. Pins each camera's **name** and its
place in the preview/grid layout. With no `[[cameras]]` entries, every detected
camera is used with auto-assigned names and a default layout.

```toml
[[cameras]]
serial_number = "40001978"
name = "camera_LF"
scale_x = 1
scale_y = 1
rotation_deg = 0
window_x = 0.5
window_y = 0.25
window_width = 0.5
window_height = 0.25
```

| Key | Default | Meaning |
| --- | --- | --- |
| `serial_number` | — (required) | The camera's serial number. |
| `name` | `""` | Display name; also the name you use in grid layouts. |
| `scale_x`, `scale_y` | `1.0` | Preview scale. |
| `rotation_deg` | `0.0` | Display rotation (baked into recordings when `save_transformed`). |
| `window_x`, `window_y`, `window_width`, `window_height` | `-1.0` | Preview tile placement as fractions of the canvas; `-1` means auto-place. |
| `center_x`, `center_y` | `false` | Auto-center the sensor ROI on that axis: OffsetX/OffsetY are derived from the sensor and ROI size and recomputed when the ROI changes. |

!!! tip
    You normally set these from the GUI's **View** and **Camera** tabs and save
    them back, rather than editing the TOML by hand.

## `[[visualization]]`

Defines the composite **grid** video(s) `octacam process` builds. Grids are
**opt-in**: with no `[[visualization]]` entry no composite is built at all. List
several entries to produce several grids. See
[Processing → Grid video](processing.md#grid-video).

```toml
[[visualization]]
name = "grid.mp4"            # output filename inside each recording folder
layout = [
    ["camera_LF", "",          "camera_RF"],
    ["camera_LM", "camera_F",  "camera_RM"],
    ["camera_LH", "",          "camera_RH"],
]
# ffmpeg_params = ""         # optional per-grid encoder override
# max_width = 1440           # optional: scale the cells so the grid fits
```

Each cell is a camera `name`; `""` is a black fill. All rows must have the same
number of columns. `octacam config` offers to write a near-square layout of the
rig's cameras for you.

A grid is for watching, not analysis: without its own `ffmpeg_params` it uses
the archival `[transcode]` settings, at full size. A faster preset and a
`max_width` make it much quicker to build and lighter to share (a 3x3 grid of
960x580 cameras at 100 fps: ~8x faster with
`ffmpeg_params = "-c:v libx264 -preset medium -crf 20"` and `max_width = 1440`).

## `[[plugins]]`

Enables opt-in [plugins](plugins.md). The default launch loads none.

```toml
# Bare names work too: plugins = ["flywheel"]
[[plugins]]
name = "flywheel"
options = { device = "/dev/ttyACM0", baud = 115200 }
```

## `[gui]`

```toml
[gui]
display_refresh_interval_ms = 33     # preview refresh cadence (~30 Hz)
theme = "dark"                       # "dark" | "light" rig default; the per-browser toggle overrides it
```

## Validate a config

Check a directory before recording — this cross-checks declared vs detected
cameras and resolves the save/transfer paths:

```bash
octacam doctor <config_dir>
octacam doctor <config_dir> --set record.save_method=nvenc   # with a key changed
```

See [`doctor`](../cli.md#octacam-doctor).

## Environment variables

| Variable | Effect |
| --- | --- |
| `PYLON_CAMEMU` | Number of emulated Basler cameras (run without hardware). |
| `OCTACAM_CACHE_DIR` | Override the octacam cache location (recording list, job logs, markers; default `~/.cache/octacam`). Inspect/clear it with `octacam cache`. |
| `OCTACAM_FFMPEG` | Path to an ffmpeg binary to use instead of the bundled one. |
| `OCTACAM_BASLER_CREATE_TIMEOUT` | Seconds to wait for a Basler camera to answer during enumeration (default `15`). A camera that misses the deadline is skipped with an explanation and the rest of the rig still comes up; raise this only for a rig with a genuinely slow camera. |
