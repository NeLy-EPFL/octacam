# Processing recordings

Everything after recording — transcoding to archival video, optionally tiling
cameras into composite **grid** videos, and copying to shared storage — is a
single command:

```bash
octacam process <paths…>
```

There is no `--config` to pass. Each recording carries an embedded snapshot of
its rig config (see [Recording](recording.md#the-embedded-config-snapshot)), and
`process` reads the encoder args, grid layouts, and transfer destination from
that snapshot. Point it at recording folders — the folders holding the videos —
(or, with `-r`, parent directories) and it does the rest. The snapshot and
summary live in each recording's `octacam_recording/` subfolder; older recordings
that keep them flat beside the videos are processed just the same.

A folder that is being recorded into is skipped with a warning, whoever records it; process it once the recording has ended.

## The three steps

`process` runs three steps; skip any of them:

| Step | Skip flag | What it does |
| --- | --- | --- |
| Transcode | `--no-transcode` | Re-encode each recording to mp4 per its `recording_summary.json`. |
| Transfer | `--no-transfer` | Copy the outputs to the `[transfer]` destination. |
| Grid | `--no-grid` | Build one composite tiled video per `[[visualization]]` entry — **opt-in**, see below. |

The data comes first: the videos and metadata are transferred before any grid
is built (a full day's grids take hours), then the grids are built and
transferred on their own. A plugin can add steps of its own — data steps right
after the transfer, slow renders at the very end.

Transcode and transfer run by default. The grid step only does something for a
rig whose config asks for one, so `--no-transcode --no-transfer` regenerates just
the grids after a layout change, and `--no-grid` skips even the configured ones.

One bad recording never stops the others. `process` finishes what it can, then exits with an error that counts what is left:

| Message | What to do |
| --- | --- |
| `file(s) failed to transcode` | The log says why. The capture is kept and no `.mp4` is written: `ffmpeg could not read all of ...` means that it is damaged. To keep what can still be read, convert it by hand (`ffmpeg -i camera_LF.mkv -fps_mode passthrough camera_LF.mp4`) and run `process` again: it uses that `.mp4` and keeps the capture until you delete it. |
| `video(s) that lack frames` | An `.mp4` has fewer or more frames than the take (made by hand, or by octacam 0.3.3 or older, which did not count). It is used, and the capture stays. `--force` transcodes it again. |
| `video(s) missing` | The summary lists a capture that is gone, and there is no `.mp4` of it. |
| `file(s) failed to transfer` | Check that the share is mounted and has space, then run it again. |
| `grid(s) failed` | The log says why; the videos are fine. |
| `recording(s) with an unreadable config` | Fix the `octacam_config.toml` in the recording's `octacam_recording/` folder, then run it again. |
| `video(s) of an earlier take refused` | An `.mp4` is older than the take in its folder: run it without `--no-transcode`. If its capture is gone, look at it before you delete it: a computer whose clock was wrong gives the same message. |
| `local recording(s) not removed` | The copy is complete, but the local folder could not be deleted: the log says why. |
| `recording(s) replaced by a new take` | Somebody recorded into the folder during the run: process it again. |

Other options:

| Option | Purpose |
| --- | --- |
| `-r`, `--recursive` | Recurse into the given folders. |
| `--force` | Re-transcode / rebuild grids even when the output already exists. |
| `--delete-source`, `-d` | Delete each `.mkv`/`.raw` once it transcodes successfully (the summary is always kept). |
| `--config`, `-c` | Fallback config dir for recordings that lack an embedded snapshot. |
| `--dry-run` | List what each step would do (files to transcode, grids to build, files to transfer) without writing, copying, or deleting anything. |
| `--progress-style` | `octacam` (default) or `ffmpeg` (stream ffmpeg's native output). |

## Transcoding

Each folder is transcoded to mp4 according to its `recording_summary.json`;
encoder settings come from the embedded config's `[transcode].ffmpeg_params`,
not the command line. Recordings are reproduced as saved — any display transform
was already baked in at record time (see
[transformed vs raw](recording.md#transformed-vs-raw-frames)).

`process` accepts any mix of recording folders, of either layout; with `-r` an
`octacam_recording/` subfolder is never taken for a folder of videos to
transcode. Already-transcoded outputs are
skipped unless you pass `--force` — except one left over from an earlier take in
the same folder (it is older than the video it was made from), which is redone
with a warning instead of being transferred as this recording's. Pass
`--delete-source`/`-d` to delete each source `.mkv`/`.raw` once it transcodes
successfully.

Two videos are transcoded at once, which finishes a multi-camera recording sooner than one at a time; `[transcode].jobs` in the rig's config sets another number (`1` on a small machine). ffmpeg runs at the lowest CPU priority, so other programs in the same terminal come first, and it stops altogether while octacam uses the cameras (see [below](#running-in-the-background-detached)).

An `.mp4` appears only when it holds every frame that the recording's summary counts and ffmpeg read the capture without an error. A capture that was cut short (octacam or the camera's video writer died during the take) is transcoded as far as it goes, and `process` never deletes it: check its `.mp4`, then delete it by hand.

Progress is shown as an octacam-style bar (`[i/N] name`, percent, fps, speed,
elapsed) reformatted live from ffmpeg's output. Use `--progress-style ffmpeg` to
stream ffmpeg's own output verbatim instead.

## Grid video

`process` can generate one composite video per recording folder that tiles the
cameras in a configurable grid, right after the individual files are transcoded.

This is **off by default**: each grid comes from a `[[visualization]]` entry in
the rig's config, and a config without one builds no composite (compositing is
minutes of extra ffmpeg per folder, which only the rigs that actually watch a
grid should pay). Add an entry to turn it on; list several to produce several
composites.

```toml
[[visualization]]
name = "grid.mp4"            # output filename inside each recording folder
layout = [
    ["camera_LF", "",          "camera_RF"],
    ["camera_LM", "camera_F",  "camera_RM"],
    ["camera_LH", "",          "camera_RH"],
]
```

Each cell is a camera name (as declared in `[[cameras]]`); an empty string `""`
places a black fill. All rows must have the same number of columns.

- With no `[[visualization]]` entry, no grid is built (the step logs that it
  skipped and moves on). `octacam config` offers to write a near-square layout of
  your cameras when scaffolding a rig.
- A cell naming a camera that isn't in `[[cameras]]` is reported (and renders
  black) rather than failing silently.

To regenerate grids for already-transcoded folders without re-running the
transcode:

```bash
# single folder — grid only
octacam process /data/octacam/260620-wt/Fly1/001-bhv --no-transcode --no-transfer

# a whole experiment tree at once — grids only
octacam process /data/octacam/260620-wt -r --no-transcode --no-transfer
```

## Transfer

`process` copies all transcoded mp4s and grid videos to the transfer destination
(a network share or any writable path), mirroring the recording's directory
tree. The recording's `octacam_recording/` subfolder goes with them —
`recording_summary.json`, `timestamps.npz`, and its config (the
`octacam_config.toml` snapshot and the camera parameter files) — so the copy can
[relaunch the same setup](recording.md#the-embedded-config-snapshot). An older
recording with those files flat beside its videos is transferred flat, as it is.
The raw capture files (`.mkv` / `.raw`) stay local.

```toml
[transfer]
directory = "/mnt/store/matthias"    # strftime %-codes expand here too
checksum = true                      # content-verify each copy (default)
```

The destination is `transfer.directory` joined with the recording's
`relative_directory` (resolved at record time and stored in the summary; date codes
in `transfer.directory` mean the day of the recording, not of the transfer), so a
recording made under `.../260620-wt/Fly1/001-bhv` lands at
`<transfer.directory>/260620-wt/Fly1/001-bhv`, and distinct trials that share a
name never collide.

**Integrity and resume.** Each file is streamed to a temporary name and only
swapped onto its final name once it is whole and content-verified (a blake2b
checksum of the source is compared against the written copy), so an interrupted
copy never leaves a truncated file masquerading as complete. Re-running skips
files already present (videos by size; the small metadata files by content,
since an edited config is often the same size), so a killed copy simply
resumes — at most the one in-progress file is redone. Set `checksum = false` for a faster size-only
verify on trusted, fast links.

What the check covers: octacam has the copy written out, then reads it back from the server, not from this computer's memory, and compares every byte. What it cannot cover: whether the server has put it on its disks yet or still holds it in its own memory, and anything that happens to the file later. For data you cannot record again, rely on the server's own backups as well.

**A destination holding another recording is never written over.** When the destination folder already holds a recording that started at a different time (a take name reused, say after its first local copy was deleted), or one of the two has no start time and a file in them differs, `process` leaves both alone, counts the folder as failed and names them; move one aside and re-run.

**Deleting the local copy.** With `delete_after_transfer = true` (or `--delete-after-transfer` for one run; `--no-delete-after-transfer` overrides the config), `process` removes each local recording folder once every file in it is accounted for at the destination: every copy is content-verified then, whatever `checksum` says, and files already there are compared by content, not size. The raw captures (`.mkv` / `.raw`) are never copied: each counts once its transcoded mp4 is verified there and has every frame of the take, so the capture is deleted with the folder. It runs after the grids, which are built from the local videos, and keeps the folder, naming the reason, when:

- a file failed to transcode or transfer, a grid failed, or the folder's plugin step failed;
- a capture was cut short (octacam or a video writer died during the take);
- a new take was recorded into it, or a file in it changed after it was copied;
- any other file in it is not at the destination with the same content (a camera never transcoded, a note of your own, a plugin's pending record);
- the destination is the folder itself, as when processing a recording that already sits on the destination.

`--dry-run` lists what it would remove.

## Selecting recordings from the cache

Instead of typing paths, let octacam remember where it recorded. Every
recording (from the GUI or `octacam record`) is noted in a small cache under
`~/.cache/octacam` (override with `OCTACAM_CACHE_DIR`) as it starts:

```bash
octacam process --last          # the most recent recording folder
octacam process --last session  # every folder from the last GUI session
octacam process --all           # every folder still in the cache
```

- `--last` takes an optional value: bare `--last` (or `--last recording`) is the
  single most recent recording folder; `--last session` is the *most recent*
  session. `--session-id <id>` names an exact session (useful when a later
  recording would otherwise steal "most recent").
- When a GUI session ends, octacam prints ready-to-run `--last session` and
  `--all` commands.
- Folders deleted between recording and processing are silently skipped.
- A take that octacam died during is listed too, and `octacam gui` names it at the
  next start until it is transcoded.
- The cache keeps 30 days. A folder that leaves it untranscoded is named in a
  warning: from then on, `--all` no longer includes it.

## The one-command end-of-day workflow

Because each recording embeds its own config, the entire pipeline — transcode →
transfer → grid — is one command:

```bash
octacam process --all
```

Each step shows a live progress bar (frame/fps/speed for transcode and grid;
MB/s per file for transfer, then a verify pass).

### Seeing what is left to process

Add `--dry-run` to list the work a run *would* do, without doing any of it:

```bash
octacam process --all --dry-run
```

It names each file still to transcode (and, with `-d`, each source it would
delete), each grid still to build, and each file not yet at the transfer
destination, then counts what is already done. A fully processed recording
lists no work, only counts. Nothing is encoded, copied, or deleted, and a dry
run never pauses for a live capture, so it is safe to run mid-session. It is
also a quick way to check transfer paths on a new workstation. A grid whose
input videos already exist is shown as its exact ffmpeg command.

## Running in the background (detached)

Processing a full experiment can take a while, and over SSH a foreground
`octacam process` dies when the connection drops. Add `--detach` to run the same
pipeline as a background job that survives disconnect (no `tmux` needed):

```bash
octacam process --all --detach      # prints a job id, returns immediately
```

Manage detached jobs with `octacam jobs`:

```bash
octacam jobs list                   # id, state, phase, progress, age
octacam jobs attach                 # follow the most recent job's live log + bar
octacam jobs attach <job-id>        # …or a specific one
octacam jobs pause                  # stop it until you resume it
octacam jobs resume                 # clear a manual pause
octacam jobs cancel                 # stop it cleanly (finished work is kept)
```

`attach` is tmux-like: it streams the job's log and progress, and **Ctrl-C only
detaches the viewer** — the job keeps running, and you can reattach any time. The
log dates every line, with each file's duration and speed as it finishes.
Job state lives under `~/.cache/octacam/jobs/` (override with `OCTACAM_CACHE_DIR`);
a job that finished is kept for 30 days so you can still read its final log.

From the GUI, the **shut down** button offers a *Shut down & process* choice: it
starts a detached job for the session's recordings as it exits, which you then
watch from a terminal with `octacam jobs attach`.

!!! info "Processing auto-pauses while the cameras are in use"
    Transcoding takes all the CPU it can get, which risks dropped frames. A running `octacam process` (detached or foreground) therefore pauses while an `octacam gui` or `octacam record` on the same machine uses the cameras, and goes on by itself when they are free, also after a crash of the gui/record. A video that is being encoded stops where it is, within about a second, and goes on from there. Only a copy, or a video encoded on the GPU (`*_nvenc`), is finished first. `octacam gui`/`record` print a one-line note at startup when a job is active.

    The marker is published only once the GUI actually holds the cameras, so a
    GUI that failed to open them never parks a processing run. The pause has no
    timeout, so to process *now* while a GUI sits on the preview, pass
    `--ignore-capture` — processing then competes with capture for CPU/GPU/disk.

    The GUI shows this as a strip along the bottom of the camera view: what the
    job is doing right now (e.g. *building a grid video (Fly2/001, 7 of 16,
    ~15 min left)*), then *paused — it resumes when you close octacam* once
    that step is done. The event log notes when it pauses and when it ends
    (with how many warnings it logged; **Notify me** makes those desktop
    notifications), and Start recording asks first while a step is still
    running. `octacam jobs list` shows each job's warning count.
