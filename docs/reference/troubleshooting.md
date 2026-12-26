# Troubleshooting

Start with `octacam doctor` (optionally `octacam doctor <config_dir>`). It checks
the toolchain, storage, cameras, and runtime conflicts and usually points
straight at the problem. The cases below cover the most common failures.

## "Insufficient system resources exist to complete the API"

Seen at the start of streaming, usually with many cameras. pylon's USB stack
needs ~150 open file descriptors and ~16 MB of usbfs memory **per camera**.

octacam raises its own soft file-descriptor limit at startup, but if the
session's **hard** limit is still too low, raise it:

```bash
ulimit -Hn        # check the hard limit — an 8-camera rig needs ~1200
```

- Raise it in `/etc/security/limits.conf`, or run Basler's `setup-usb.sh`.
- Make sure the usbfs memory is bumped too:

```bash
cat /sys/module/usbcore/parameters/usbfs_memory_mb    # want 1000
```

[Prepare the machine](../installation.md#prepare-the-machine-once) says how to raise it.

## "Another octacam instance is already running for this config"

Only one octacam can own a rig's cameras at a time. Open the running instance's
GUI in your browser, or stop it first (its shut-down button, or `kill <pid>`; both end a
running take cleanly). This guard is keyed on the config
directory, not the port — relaunching the same rig on a different `--port` is
still refused. Two different configs can run at once.

## "Could not open the cameras"

The cameras couldn't be opened — most often because another octacam already
holds them (vendor SDKs open USB3 devices exclusively), or a camera is
unplugged. Stop the other instance, or check the connection, then retry.
`octacam doctor <config_dir>` cross-checks declared vs detected serials.

## "Port 8765 is already in use"

Another program (or an octacam serving a different config) holds the port you
asked for with `--port`. Leave `--port` out to take the next free port after 8765,
or pick one:

```bash
octacam gui <config_dir> --port 8766
```

## FLIR: PySpin missing

If a config pins `backend = "flir"` without PySpin installed, octacam exits with a
clear message. The FLIR vendor tier needs the Spinnaker SDK and its PySpin wheel
(the cp314 one, which Spinnaker 4.4 brings) — see
[Tier 1 — FLIR / Teledyne](../guide/backends.md#tier-1-flir-teledyne-spinnaker-pyspin).
When PySpin is not installed, the default `auto` cascade instead drives FLIR
cameras through the `spinnaker` C-API tier (or the pycameleon floor), so no pin is
needed. Confirm with:

```bash
octacam doctor --backend flir
```

## Dropped frames and missed trigger pulses

Run `octacam check <recording or directory>` — it lists every camera's missed
pulses, unequal frame counts and start offsets. In the recording's
`octacam_recording/recording_summary.json` (flat beside the videos in a recording
made before that subfolder existed):

- `writer_dropped` counts frames the **encoder/writer queue** could not accept.
  If you see these, the machine is CPU-bound — check whether an `octacam process`
  transcode is running at the same time (it's CPU-heavy and `gui`/`record` warn
  about it at startup).
- `missed_pulses` counts trigger pulses a camera delivered **no frame** for. The
  camera SDK's own counters, `stream`, tell a transport loss (frames lost,
  incomplete) from a trigger the camera never exposed (none of them move). On an
  octacam-driven train both kinds of loss are filled with the previous frame, so
  the cameras stay aligned; `dropped` counts the fills.

A camera that **misses triggers** the others on the same trigger line catch —
with no transport loss — has a trigger-input problem: its cable, connector,
ground return or opto-isolated input. A FLIR Grasshopper3 that misses a pulse's
rising edge sometimes fires on its **falling edge** instead, one pulse width late
(`late_pulse_indices`, ~500 µs with the triggerbox default); the same camera
showing both is the signature. Swap the two cameras' trigger cables to see
whether the fault follows the cable or the camera.

## Transfer destination not present / not writable

`octacam process` reports when the `[transfer]` destination isn't
mounted/present or isn't writable (local recording still works either way). Mount
the share or fix permissions, then re-run — transfers **resume**, redoing at most
the one in-progress file. See [Processing → Transfer](../guide/processing.md#transfer).

## Videos play as flat gray frames

Videos recorded with `-pix_fmt gray` (the default before 0.3.4) are monochrome
4:0:0 H.264. NVIDIA's hardware decoder shows these as a uniform gray frame,
and VLC uses that decoder by default on an NVIDIA machine. Software decoders
(ffmpeg, OpenCV, analysis tools) read them correctly. octacam now writes
full-range 4:2:0, even for configs and recording snapshots that still say
`gray`, so `octacam process` turns an older recording into an MP4 that plays
everywhere. To view an old `.mkv` directly, turn off hardware decoding in VLC
(*Tools → Preferences → Input / Codecs → Hardware-accelerated decoding →
Disable*).

## Colour looks wrong after transcoding

octacam resolves an ffmpeg binary (bundled `imageio-ffmpeg` by default), and
color-range flags can differ between ffmpeg versions. `octacam doctor` reports
which ffmpeg is in use and whether a different system ffmpeg is on `PATH`. To
force a specific binary, set `OCTACAM_FFMPEG=/path/to/ffmpeg`.

## Still stuck?

Run `octacam doctor --json` and include the output when you
[open an issue](https://github.com/NeLy-EPFL/octacam/issues).
