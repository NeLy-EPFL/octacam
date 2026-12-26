# Web GUI

`octacam gui <config_dir>` launches a browser-based control panel for the
cameras in a config directory. It previews every camera live — while recording —
and exposes the sensor, layout, and recording controls.

```bash
octacam gui <config_dir>
```

By default it binds to `http://127.0.0.1:8765` and opens your default browser.

| Option | Purpose |
| --- | --- |
| `--host` | Bind address (default `127.0.0.1`). Keep the loopback default and reach it remotely over SSH — see below. |
| `--port` | Port to serve on. Left out, `8765`, or the next free port when another program holds it (the log says which); a port given is that port or an error. |
| `--no-browser` | Don't open a browser automatically. |
| `--plugin <name>` | Enable a [plugin](plugins.md) for this launch (repeatable). |
| `--no-plugins` | Disable all plugins for this launch. |
| `--set KEY=VALUE` | Override any config key for this launch by its dotted path (`--set record.fps=200`); repeatable. |
| `-v`, `--verbose` | Debug messages, and a traceback on errors. |

If the config directory is omitted it defaults to the current directory (`.`).

## While octacam starts

The page opens before the cameras do and says *"Connecting to cameras…"*; the images
appear by themselves, without a reload. If the cameras cannot be opened, for example
because another octacam holds them (see below), the reason is shown in their place.

## During a take

A bar above the cameras, on every tab, shows the time left, the lost frames, the
disk space (after ten seconds as the time it will last, in red when that is
shorter than the take) and the worst message so far, with a **Stop** button. The
time left is also in the browser tab's title. A camera that stops delivering
frames is marked **NO FRAMES** on its image. Afterwards the bar says where the
take was saved, how many frames each camera has, and whether they are aligned,
until the next start. "Alignment at the start not checked" is not an error: when
the first frame of each camera arrived cannot be compared between cameras that
differ in model, image size or exposure.

Press `?` for the keyboard shortcuts. `Ctrl+Enter` starts and stops a recording
from any tab; a value you were typing is applied first.

## The tabs

- **Record** — only what a recording needs: duration and fps, who you are
  (**User**) and the recording's name (**Experiment / Fly / Take**; **Next
  fly** moves to the next fly with the take back at 001), then start/stop. A
  **Ready?** strip on top says what to fix before recording: cameras, trigger
  boards, disk space, your transfer destination, and each plugin's own checks
  (for example the 2P share and ThorSync's duration); click it for every
  check. The rest sits in collapsed sections (each remembers being opened):
  **Paths** (they follow the user, and say so; a change applies to this
  session), **Triggering**, **Encoding & output**, and **Post-processing**, the
  pipeline baked into each recording's config snapshot. See
  [Processing](processing.md) and [Users](configuration.md#users).
- **Camera** — per-camera sensor controls (exposure, gain, ROI). Save them back
  to the per-camera sensor file from the *Save…* dialog.
- **View** — set each camera's rotation and flips, and show a crosshair. Drag the
  tiles themselves to arrange them. Rotation and flips are baked into recordings
  by default (see [transformed vs raw](recording.md#transformed-vs-raw-frames)),
  so they are the same in every browser and locked during a take. octacam starts
  with the config's again unless you save them; a note above the buttons at the
  bottom names the cameras not saved yet.
- **Benchmark** — test whether a target frame rate is achievable on this rig and
  find the limiting step (the same check as `octacam benchmark`).
- **Flywheel** / **2-Photon** / **Triggerbox** — appear only when the matching
  [plugin](plugins.md) is enabled.

## One instance per rig

Only one octacam process can own a rig's cameras at a time (vendor SDKs open
USB3 devices exclusively). Launching a second `octacam gui` for the same config
directory — even on a different `--port` — is refused with a clear message
rather than fighting over the cameras. Two genuinely different configs can run
side by side.

Several browsers can show one octacam at once: they share its settings, rotations
and light program. When two change the triggers or lights at the same moment, the
second is told to make the change again. A page left open from an earlier octacam
reloads by itself.

## Automatic browser open

`octacam gui` opens your default browser once the server is ready. It **skips**
this automatically when it would be pointless or land on the wrong machine:

- over an SSH session (the browser would open on the rig, not your laptop),
- on a headless host with no display,
- when you pass `--no-browser`.

In those cases it prints the URL so you can open it yourself.

## Remote operation over SSH

Keep the default loopback bind, forward the port from your machine, and start octacam in
that shell:

```bash
ssh -L 8765:127.0.0.1:8765 <rig-hostname>
octacam gui <config_dir> --port 8765      # on the rig
# then open http://localhost:8765
```

Closing the browser tab does not stop octacam: press Ctrl-C in its shell, or use the
GUI's shut-down button. When the connection drops, a take that is running finishes and
octacam then stops. To keep it running, start it inside `tmux` on the rig.

This runs octacam on the rig and tunnels the GUI to your browser — no need to
expose the server on the network. octacam raises the websocket keepalive window
so the preview stream survives a congested tunnel.

If the page only says that octacam answers its own page, you reached it under
another name than `localhost` (a tunnel shared with other computers, a proxy).
Start octacam with `--host 0.0.0.0` for that, and read the warning below first.

!!! warning "`--host 0.0.0.0` has no login"
    Anyone who can reach the rig over the network can then watch the cameras and
    start or stop recordings.

!!! warning "Transcoding competes with capture"
    Transcoding (via `octacam process`) is CPU-heavy and can cause dropped
    frames if it runs on the same machine while you capture. `octacam gui` warns
    at startup when a transcode is already running locally, so you can wait for
    it to finish. See [Processing](processing.md).
