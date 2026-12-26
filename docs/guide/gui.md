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

## Instant startup

The GUI serves the page **before** it opens the cameras, so it appears
immediately — time-to-first-paint no longer waits on vendor-SDK camera
enumeration or a trigger-board handshake. The preview area shows a *"Connecting
to cameras…"* placeholder while the cameras and serial plugins are opened in
parallel on a background thread; the grid fills in on its own once they are
ready, with no reload. If the cameras cannot be opened (for example another
octacam already holds them — see below), the reason is shown in the preview area
instead of a spinner, and the server stays up.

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
- **View** — arrange the preview layout and set each camera's rotation/flips.
  These display transforms are baked into recordings by default (see
  [transformed vs raw](recording.md#transformed-vs-raw-frames)).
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

If the chosen port is already taken, octacam fails immediately and suggests a
free one, instead of dying later with an opaque error.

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

!!! warning "Transcoding competes with capture"
    Transcoding (via `octacam process`) is CPU-heavy and can cause dropped
    frames if it runs on the same machine while you capture. `octacam gui` warns
    at startup when a transcode is already running locally, so you can wait for
    it to finish. See [Processing](processing.md).
