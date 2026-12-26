# Installation

octacam is installed from git with [uv](https://docs.astral.sh/uv/) — there is no
PyPI package. Clone the repository and install it as a uv tool. Cloning is the
recommended path for everyone, not just developers: the repo ships the `configs/`
example rigs and the emulator config the [Quickstart](quickstart.md) uses to run
with no hardware.

!!! tip "Don't have uv?"
    Install it with `curl -LsSf https://astral.sh/uv/install.sh | sh` (see the
    [uv install docs](https://docs.astral.sh/uv/getting-started/installation/)).

## Install

```bash
git clone https://github.com/NeLy-EPFL/octacam.git
cd octacam
uv tool install .            # puts an `octacam` command on your PATH
octacam doctor               # diagnose the install and list detected cameras
```

A fresh clone is on `main`, the stable branch: the latest release and any fix made
since. `uv tool install` manages an isolated Python and every dependency for you; the
`octacam` command then works from any directory.

## Prepare the machine (once)

A new Linux machine needs four settings before it can drive a rig. `octacam doctor`
says which of the last three are missing for the cameras and boards plugged in.

```bash
# 1. The USB library
sudo apt install libusb-1.0-0

# 2. Let your user open USB cameras (2676 is Basler, 1e10 is FLIR)
sudo tee /etc/udev/rules.d/70-octacam-cameras.rules <<'EOF'
SUBSYSTEM=="usb", ATTR{idVendor}=="2676", MODE="0666"
SUBSYSTEM=="usb", ATTR{idVendor}=="1e10", MODE="0666"
EOF
sudo udevadm control --reload && sudo udevadm trigger

# 3. Let your user open the trigger board (then log out and in again)
sudo usermod -aG dialout $USER

# 4. USB memory for several cameras: until the next restart
echo 1000 | sudo tee /sys/module/usbcore/parameters/usbfs_memory_mb
```

To keep the last one after a restart, add `usbcore.usbfs_memory_mb=1000` to
`GRUB_CMDLINE_LINUX_DEFAULT` in `/etc/default/grub`, then run `sudo update-grub`.

Then set up the rig itself: [`octacam config`](quickstart.md#3-what-is-a-config-directory)
writes its config, `octacam doctor <config_dir>` checks it, and a trigger board is
flashed as in [Plugins](guide/plugins.md).

## Update

Run this from inside your octacam clone (the folder you `git clone`d into):

```bash
git pull && uv tool install --force .
```

`git pull` advances your clone to the latest `main`; `--force` rebuilds the
tool so the `octacam` command matches what you just pulled. Check what you are
running with `octacam --version`. octacam never updates itself — you choose when to
pull. Using a FLIR camera? Read [Keep PySpin across updates](#cameras) first — a
plain reinstall drops the vendor wheel.

`octacam doctor` reports when a newer release is available and prints the right
upgrade command for how you installed it (uv tool / pip / pipx / conda); the web
GUI shows the same as a dismissible banner. The check is read-only and
fail-silent — it never updates anything for you, and it stays silent until
octacam has a release on PyPI. Disable it with `OCTACAM_NO_UPDATE_CHECK=1` (or the
cross-tool `DO_NOT_TRACK`).

## Pin to a release, or follow development

`main` is the latest release and any fix made since. From inside your clone, check out a
different ref and reinstall to hold a rig on a specific release:

```bash
git checkout v0.3.0 && uv tool install --force .   # pin to a tagged release
git checkout main   && uv tool install --force .   # back to the stable branch
```

Releases are tagged `vX.Y.Z` — see the
[releases page](https://github.com/NeLy-EPFL/octacam/releases) and the repository
root's `CHANGELOG.md`. To follow active development instead, check out the
`develop` branch before installing.

## Cameras

The drivers for Basler cameras (pypylon) and for any other USB3-Vision camera
(pycameleon) come with octacam, so a machine [prepared](#prepare-the-machine-once) as
above needs nothing more. octacam auto-detects the best driver per camera — run `octacam doctor` to see which
backend each camera would use.

FLIR / Teledyne cameras additionally need Teledyne's Spinnaker SDK, plus the PySpin
wheel for the default FLIR tier (its cp314 build, as octacam runs on Python 3.14; the SDK's C-API backend works without
it). See [Camera backends](guide/backends.md) for the setup.

!!! warning "Keep PySpin across updates"
    PySpin is a manually installed vendor wheel, **not** a declared dependency, so
    rebuilding or syncing the environment on update drops it unless you re-include
    it. Point `spinnaker_python-*.whl` at the wheel you installed the Spinnaker SDK
    from:

    - **Tool install (the default):** pass the wheel every time you install or
      update — `uv tool install --force . --with spinnaker_python-*.whl`.
    - **Development checkout:** install it once with
      `uv pip install spinnaker_python-*.whl`, then update with `uv sync --inexact`.
      A plain `uv sync` prunes packages that aren't declared dependencies;
      `--inexact` keeps them, and `uv run octacam` never prunes.

## Develop octacam

To hack on octacam, work from the clone with an editable environment instead of the
tool install:

```bash
uv sync                              # venv with runtime + dev dependencies
uv run octacam --help                # run from the checkout
uv run pytest                        # test suite
uv run --group docs mkdocs serve     # docs with live reload → http://127.0.0.1:8000
```

## Next steps

Head to the [Quickstart](quickstart.md) to record your first trial — no cameras
required.
