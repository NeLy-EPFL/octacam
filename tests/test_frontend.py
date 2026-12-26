"""Browser-driven tests for the vanilla-JS Record tab.

Loads the *real* ES modules (`web/static/js/record.js` and its imports) in a
headless Chromium against the *real* `index.html` DOM, so the GUI wiring --
which fields exist, when they enable/disable, applySettings round-trips -- is
exercised the way a browser actually runs it. This is the automated counterpart
to the manual "GUI headless render" recipe in CLAUDE.md, and it is what catches
the class of bug where a backend setting ships without a GUI control.

Opt-in: conftest collects this module only when the command line names it, and
the `playwright` package lives in the `frontend` dependency group (the
module skips without it). Run it with::

    uv run --group frontend pytest tests/test_frontend.py

The first time also needs a browser: `uv run --group frontend playwright
install chromium`. If no usable Chromium is present the tests skip rather than
fail, so CI without the browser stays green.
"""

from __future__ import annotations

import functools
import http.server
import json
import socketserver
import threading
import time
import types
from pathlib import Path

import pytest
from helpers import wait_until

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import (
    Error as PlaywrightError,
)
from playwright.sync_api import (
    Page,
    sync_playwright,
)

STATIC = Path(__file__).resolve().parents[1] / "src" / "octacam" / "web" / "static"
# Plugin UI bundles live in each plugin's own folder, served at /plugins/<name>/;
# the static server above only covers web/static, so a test that loads one routes
# it in from here (see the triggerbox timing-plot test).
TRIGGERBOX_JS = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "octacam"
    / "plugins"
    / "triggerbox"
    / "web"
    / "triggerbox.js"
)
FLYWHEEL_JS = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "octacam"
    / "plugins"
    / "flywheel"
    / "web"
    / "flywheel.js"
)

# The save-method dropdown is populated from these (mirrors writer.FORMATS as the
# server serializes it). NVENC_FORMATS adds the GPU method for the nvenc tests.
DEFAULT_FORMATS = [
    {"save_method": "ffmpeg", "label": "x264 mkv (ffmpeg)"},
    {"save_method": "raw", "label": "raw Mono8 (transcode later)"},
]
NVENC_FORMATS = [
    {"save_method": "ffmpeg", "label": "x264 mkv (ffmpeg)"},
    {"save_method": "nvenc", "label": "H.264 NVENC GPU (ffmpeg)"},
    {"save_method": "raw", "label": "raw Mono8 (transcode later)"},
]


@pytest.fixture(scope="session")
def static_server():
    """Serve web/static over HTTP so the browser can load ES modules (file://
    origins can't `import`).
    """
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler, directory=str(STATIC)
    )
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(headless=True)
        except PlaywrightError as e:  # no/incompatible browser installed
            pytest.skip(f"Playwright Chromium unavailable: {e}")
        try:
            yield b
        finally:
            b.close()


@pytest.fixture
def page(static_server, browser):
    page = browser.new_page()
    # Stub the app.js entry so the SPA never boots its WebSocket/plugin loader;
    # we only want the DOM plus the record.js module under test.
    page.route(
        "**/js/app.js",
        lambda route: route.fulfill(
            status=200, content_type="text/javascript", body=""
        ),
    )
    page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")
    try:
        yield page
    finally:
        page.close()


def make_tab(page: Page, formats=DEFAULT_FORMATS) -> None:
    """Construct the real RecordTab against the loaded DOM, exposed as
    `window.__tab`. Uses no-op plugin/notify deps so no network is touched.
    """
    page.evaluate(
        """async (formats) => {
            const m = await import('./js/record.js');
            window.__tab = new m.RecordTab({
                formats,
                getPluginParams: () => ({}),
                notify: () => {},
            });
        }""",
        formats,
    )


def prop(page: Page, selector: str, expr: str):
    return page.eval_on_selector(selector, expr)


# --------------------------------------------------------------------------- #


def test_save_method_dropdown_populated_from_formats(page):
    make_tab(page)
    values = page.eval_on_selector_all("#format option", "els => els.map(e => e.value)")
    assert values == ["ffmpeg", "raw"]


def test_ffmpeg_params_shown_for_ffmpeg_hidden_for_raw(page):
    # Even without nvenc in the dropdown, the CPU box shows for ffmpeg and hides
    # for raw (the encoder-params blocks swap by save method).
    make_tab(page)
    page.evaluate("() => window.__tab.applySettings({ save_method: 'ffmpeg' })")
    assert prop(page, "#ffmpeg-params-row", "e => e.hidden") is False
    page.evaluate("() => window.__tab.applySettings({ save_method: 'raw' })")
    assert prop(page, "#ffmpeg-params-row", "e => e.hidden") is True


def test_writer_queue_size_round_trips_from_settings(page):
    make_tab(page)
    page.evaluate("() => window.__tab.applySettings({ writer_queue_size: 128 })")
    assert prop(page, "#writer-queue-size", "e => e.value") == "128"


def test_writer_queue_size_change_rounds_to_int(page):
    """A typed non-integer must be rounded before the PUT (the server rejects a
    float writer_queue_size), and the rounded value written back to the input.
    """
    make_tab(page)
    body = page.evaluate(
        """async () => {
            let sent = null;
            window.fetch = async (url, opts) => {
                sent = JSON.parse(opts.body);
                return { ok: true, status: 200, json: async () => ({}) };
            };
            const el = document.getElementById('writer-queue-size');
            el.value = '64.7';
            el.dispatchEvent(new Event('change'));
            await new Promise((r) => setTimeout(r, 0));
            await new Promise((r) => setTimeout(r, 0));
            return sent;
        }"""
    )
    assert body == {"writer_queue_size": 65}
    assert prop(page, "#writer-queue-size", "e => e.value") == "65"


# --- nvenc-specific GUI wiring --------------------------------------------- #


def _rows(page):
    return page.evaluate(
        """() => ({
            ffmpeg: document.getElementById('ffmpeg-params-row').hidden,
            nvenc: document.getElementById('nvenc-params-row').hidden,
            sessions: document.getElementById('nvenc-sessions-row').hidden,
        })"""
    )


def test_save_method_swaps_param_boxes(page):
    """The core fix: exactly the selected method's encoder box shows -- the CPU
    box for ffmpeg, the GPU box + session cap for nvenc, neither for raw.
    """
    make_tab(page, formats=NVENC_FORMATS)
    page.evaluate("() => window.__tab.applySettings({ save_method: 'ffmpeg' })")
    assert _rows(page) == {"ffmpeg": False, "nvenc": True, "sessions": True}
    page.evaluate("() => window.__tab.applySettings({ save_method: 'nvenc' })")
    assert _rows(page) == {"ffmpeg": True, "nvenc": False, "sessions": False}
    page.evaluate("() => window.__tab.applySettings({ save_method: 'raw' })")
    assert _rows(page) == {"ffmpeg": True, "nvenc": True, "sessions": True}


def test_nvenc_params_round_trips_from_settings(page):
    make_tab(page, formats=NVENC_FORMATS)
    page.evaluate(
        "() => window.__tab.applySettings("
        "{ save_method: 'nvenc', nvenc_params: '-c:v h264_nvenc -cq 20' })"
    )
    assert prop(page, "#nvenc-params", "e => e.value") == "-c:v h264_nvenc -cq 20"


def test_max_nvenc_sessions_auto_and_override(page):
    make_tab(page, formats=NVENC_FORMATS)
    # null => auto-detect: checkbox on, manual box disabled.
    page.evaluate(
        "() => window.__tab.applySettings("
        "{ save_method: 'nvenc', max_nvenc_sessions: null })"
    )
    assert prop(page, "#nvenc-auto", "e => e.checked") is True
    assert prop(page, "#max-nvenc-sessions", "e => e.disabled") is True
    # an int => manual override: checkbox off, box enabled and showing the value.
    page.evaluate(
        "() => window.__tab.applySettings("
        "{ save_method: 'nvenc', max_nvenc_sessions: 4 })"
    )
    assert prop(page, "#nvenc-auto", "e => e.checked") is False
    assert prop(page, "#max-nvenc-sessions", "e => e.disabled") is False
    assert prop(page, "#max-nvenc-sessions", "e => e.value") == "4"


def test_nvenc_capabilities_displayed_and_default_filled(page):
    """Selecting nvenc lazily fetches the detected GPU cap, shows it, and (in auto
    mode) mirrors it into the disabled session box.
    """
    make_tab(page, formats=NVENC_FORMATS)
    result = page.evaluate(
        """async () => {
            window.fetch = async () => ({
                ok: true,
                status: 200,
                json: async () => ({
                    available: true, max_sessions: 8,
                    encoder: 'h264_nvenc', default_params: 'x',
                }),
            });
            window.__tab.applySettings({ save_method: 'nvenc', max_nvenc_sessions: null
            });
            await new Promise((r) => setTimeout(r, 0));
            await new Promise((r) => setTimeout(r, 0));
            return {
                text: document.getElementById('nvenc-detected').textContent,
                sessions: document.getElementById('max-nvenc-sessions').value,
            };
        }"""
    )
    assert "8" in result["text"]
    assert result["sessions"] == "8"


def test_nvenc_auto_toggle_change_sends_null_then_number(page):
    """The #nvenc-auto change handler: checking sends max_nvenc_sessions:null and
    disables the box; unchecking with a blank box seeds the detected cap (never a
    silent 0) and PUTs it.
    """
    make_tab(page, formats=NVENC_FORMATS)
    result = page.evaluate(
        """async () => {
            const sent = [];
            window.fetch = async (url, opts) => {
                sent.push(JSON.parse(opts.body));
                return { ok: true, status: 200, json: async () => ({}) };
            };
            const auto = document.getElementById('nvenc-auto');
            const num = document.getElementById('max-nvenc-sessions');
            window.__tab._nvencCaps = { available: true, max_sessions: 8 };
            auto.checked = true;
            num.value = '';
            auto.checked = false;                 // turn auto OFF, box blank
            auto.dispatchEvent(new Event('change'));
            await new Promise((r) => setTimeout(r, 0));
            const afterUncheck = { disabled: num.disabled, value: num.value };
            auto.checked = true;                  // turn auto back ON
            auto.dispatchEvent(new Event('change'));
            await new Promise((r) => setTimeout(r, 0));
            return { sent, afterUncheck, disabledWhenAuto: num.disabled };
        }"""
    )
    assert result["afterUncheck"] == {"disabled": False, "value": "8"}
    assert result["disabledWhenAuto"] is True
    assert result["sent"] == [
        {"max_nvenc_sessions": 8},
        {"max_nvenc_sessions": None},
    ]


def test_max_nvenc_sessions_change_rounds_to_int(page):
    make_tab(page, formats=NVENC_FORMATS)
    body = page.evaluate(
        """async () => {
            let sent = null;
            window.fetch = async (url, opts) => {
                sent = JSON.parse(opts.body);
                return { ok: true, status: 200, json: async () => ({}) };
            };
            const el = document.getElementById('max-nvenc-sessions');
            el.value = '3.7';
            el.dispatchEvent(new Event('change'));
            await new Promise((r) => setTimeout(r, 0));
            await new Promise((r) => setTimeout(r, 0));
            return sent;
        }"""
    )
    assert body == {"max_nvenc_sessions": 4}


# --- advanced-options toggle ----------------------------------------------- #


def _toggle_section(page, name: str, on: bool) -> None:
    page.evaluate(
        """([name, on]) => {
            const d = document.querySelector(`details[data-section="${name}"]`);
            d.open = on;
            d.dispatchEvent(new Event('toggle'));
        }""",
        [name, on],
    )


# The exact essentials/advanced partition from the spec. Parametrized below so a
# regression that pushes an essential into the advanced block (or leaves an
# advanced knob among the essentials) fails a named case -- not just the two-field
# spot-check the toggle test would otherwise give.
# The base and transfer directories come from the rig and the user: they sit
# under Advanced, for a one-session change.
ESSENTIAL_IDS = [
    "user-select",
    "duration-value",
    "fps",
    "take-experiment",
    "take-fly",
    "take-take",
    "next-fly-btn",
    "relative-dir",
]
ADVANCED_IDS = [
    "record-dir",
    "transfer-dir",
    "trigger-source",
    "preview-trigger-source",
    "format",
    "ffmpeg-params",
    "nvenc-params",
    "nvenc-auto",
    "max-nvenc-sessions",
    "record-form",
    "save-frame-timestamps",
    "writer-queue-size",
    "transcode-ffmpeg-params",
    "transfer-checksum",
]


def test_every_section_starts_collapsed(page):
    """Only what a recording needs shows at first: each section is closed."""
    make_tab(page)
    opened = page.eval_on_selector_all(
        "#record-advanced details", "els => els.map(e => [e.dataset.section, e.open])"
    )
    assert opened == [
        ["paths", False],
        ["triggering", False],
        ["encoding", False],
        ["postprocessing", False],
    ]


@pytest.mark.parametrize("field_id", ESSENTIAL_IDS)
def test_essential_fields_are_outside_advanced(page, field_id):
    """Each always-visible essential must live outside the advanced block."""
    make_tab(page)
    inside = prop(page, f"#{field_id}", "e => !!e.closest('#record-advanced')")
    assert inside is False


@pytest.mark.parametrize("field_id", ADVANCED_IDS)
def test_advanced_fields_are_inside_advanced(page, field_id):
    """Every non-essential knob must be nested under the advanced toggle."""
    make_tab(page)
    inside = prop(page, f"#{field_id}", "e => !!e.closest('#record-advanced')")
    assert inside is True


# --- keyboard shortcuts ---------------------------------------------------- #


def init_shortcuts(page: Page) -> None:
    """Install the real shortcut layer against the loaded DOM. `window.__calls`
    records every method the (fake) grid receives, as `[name, ...args]`.
    """
    page.evaluate(
        """async () => {
            const m = await import('./js/shortcuts.js');
            const t = await import('./js/tabs.js');
            window.__calls = [];
            const grid = new Proxy({}, {
                get: (_, k) => (...args) => { window.__calls.push([k, ...args]); },
            });
            m.initShortcuts({ grid, tabs: new t.TabBar(document.getElementById("tabs"))
            });
        }"""
    )


def key(page: Page, k: str, *, target: str | None = None, **mods) -> None:
    """Dispatch a keydown. With `target`, the event originates on that element
    (so the typing-suppression guard sees it); otherwise on `document`.
    """
    page.evaluate(
        """({ k, target, mods }) => {
            const el = target ? document.querySelector(target) : document;
            el.dispatchEvent(new KeyboardEvent('keydown', {
                key: k, bubbles: true, cancelable: true,
                ctrlKey: !!mods.ctrl, shiftKey: !!mods.shift, metaKey: !!mods.meta,
            }));
        }""",
        {"k": k, "target": target, "mods": mods},
    )


def _hidden(page: Page, selector: str) -> bool:
    return prop(page, selector, "e => e.classList.contains('hidden')")


def test_bare_key_shortcut_fires_and_is_suppressed_while_typing(page):
    """`t` toggles the theme via the real button -- but never while a text
    field holds focus (the edit-heavy GUI must not let bare keys eat input).
    """
    init_shortcuts(page)
    page.evaluate(
        """() => {
            window.__c = 0;
            document.getElementById('theme-toggle')
                .addEventListener('click', () => window.__c++);
        }"""
    )
    key(page, "t")
    assert page.evaluate("() => window.__c") == 1
    # Same key, but originating from an input: suppressed.
    key(page, "t", target="#fps")
    assert page.evaluate("() => window.__c") == 1


def test_record_shortcut_respects_disabled(page):
    """Ctrl+Enter drives #record-button, and is a no-op while it's disabled -- so
    it inherits the app's connected/finishing/pending gating for free.
    """
    init_shortcuts(page)
    disabled = page.evaluate(
        """() => {
            const btn = document.getElementById('record-button');
            window.__n = 0;
            btn.addEventListener('click', () => window.__n++);
            return btn.disabled;  // starts disabled in index.html
        }"""
    )
    assert disabled is True
    key(page, "Enter", ctrl=True)
    assert page.evaluate("() => window.__n") == 0
    page.evaluate("() => (document.getElementById('record-button').disabled = false)")
    key(page, "Enter", ctrl=True)
    assert page.evaluate("() => window.__n") == 1


def test_global_preview_shortcuts_call_grid(page):
    """[, ], f, 0 drive the grid's selection/zoom regardless of the active tab."""
    init_shortcuts(page)
    for k in ("[", "]", "f", "0"):
        key(page, k)
    names = page.evaluate("() => window.__calls.map(c => c[0])")
    assert names == [
        "selectPrev",
        "selectNext",
        "toggleMaximizeSelected",
        "resetZoomSelected",
    ]


def test_view_shortcut_scoped_to_active_tab(page):
    """`r` rotates only while the View tab is active; on another tab it's inert
    (so the same letter is free to mean other things per tab).
    """
    init_shortcuts(page)
    key(page, "r")  # Record tab is active by default
    assert page.evaluate("() => window.__calls.length") == 0
    page.evaluate(
        """() => document.querySelectorAll('#tabs button[data-tab]').forEach(
            b => b.classList.toggle('active', b.dataset.tab === 'view'))"""
    )
    key(page, "r")
    assert page.evaluate("() => window.__calls") == [
        ["applyView", {"rotateDelta": 90}, "selected"]
    ]


def test_digit_switches_tab_by_tab_order(page):
    """Digit 3 clicks the View tab button (3rd in the tab bar's order),
    independent of overflow-menu packing.
    """
    init_shortcuts(page)
    clicks = page.evaluate(
        """() => {
            const clicks = {};
            for (const b of document.querySelectorAll('#tabs button[data-tab]')) {
                b.addEventListener('click', () => {
                    clicks[b.dataset.tab] = (clicks[b.dataset.tab] || 0) + 1;
                });
            }
            document.dispatchEvent(new KeyboardEvent('keydown',
                { key: '3', bubbles: true, cancelable: true }));
            return clicks;
        }"""
    )
    assert clicks == {"view": 1}


def test_help_overlay_toggles_and_lists_bindings(page):
    """`?` opens the help overlay (rendered from the binding table), Escape
    closes it; it lists the sections and real keycaps.
    """
    init_shortcuts(page)
    assert _hidden(page, "#shortcuts-overlay") is True
    key(page, "?")
    assert _hidden(page, "#shortcuts-overlay") is False
    info = page.evaluate(
        """() => {
            const c = document.querySelector('#shortcuts-overlay .shortcuts-card');
            return {
                groups: [...c.querySelectorAll('.shortcuts-group-head')].map(e =>
                e.textContent),
                kbds: [...c.querySelectorAll('kbd')].map(k => k.textContent),
                text: c.textContent,
            };
        }"""
    )
    assert "Recording" in info["groups"]
    assert "Enter" in info["kbds"]
    assert "Switch tab" in info["text"]
    key(page, "Escape")
    assert _hidden(page, "#shortcuts-overlay") is True


def test_record_button_gets_shortcut_title_hint(page):
    """The layer appends the shortcut to anchor buttons' tooltips for discovery."""
    init_shortcuts(page)
    title = prop(page, "#record-button", "e => e.title")
    assert "(Ctrl+Enter)" in title


def test_grid_keyboard_helpers_drive_selection_and_zoom(page):
    """The new CameraGrid helpers the shortcuts call: selectNext/Prev wrap the
    selection, zoomSelected/resetZoomSelected move zoom (and notify the server),
    and toggleMaximizeSelected maximizes the current tile.
    """
    result = page.evaluate(
        """async () => {
            const m = await import('./js/grid.js');
            const cams = [0, 1, 2].map((i) => ({
                serial: 'S' + i, name: 'C' + i, width: 640, height: 480,
                transform: {}, layout: {},
            }));
            let views = 0;
            const grid = new m.CameraGrid(
                document.getElementById('grid'), cams, { onViewChange: () => views++ });
            grid.select(0);
            grid.selectNext();                    // 0 -> 1
            const afterNext = grid.selected;
            grid.selectPrev(); grid.selectPrev(); // 1 -> 0 -> 2 (wrap)
            const afterWrap = grid.selected;
            grid.zoomSelected(2);
            const zoomed = grid.tiles[grid.selected].zoom;
            grid.resetZoomSelected();
            const reset = grid.tiles[grid.selected].zoom;
            grid.toggleMaximizeSelected();
            const maxed = grid.tiles[grid.selected].maximized;
            return { afterNext, afterWrap, zoomed, reset, maxed, views };
        }"""
    )
    assert result["afterNext"] == 1
    assert result["afterWrap"] == 2  # wrapped past 0
    assert result["zoomed"] > 1
    assert result["reset"] == 1
    assert result["maxed"] is True
    assert result["views"] > 0  # zoom/maximize pushed a fresh view spec


def test_a_section_remembers_being_opened(page):
    """Opening a section is remembered per browser, and restored."""
    make_tab(page)
    _toggle_section(page, "encoding", True)
    key = "octacam.record.section.encoding"
    assert page.evaluate(f"() => localStorage.getItem('{key}')") == "1"
    _toggle_section(page, "encoding", False)
    assert page.evaluate(f"() => localStorage.getItem('{key}')") == "0"
    page.evaluate(f"() => localStorage.setItem('{key}', '1')")
    make_tab(page)
    assert prop(page, 'details[data-section="encoding"]', "e => e.open") is True
    assert prop(page, 'details[data-section="paths"]', "e => e.open") is False


# --- update-available banner (update.js) ----------------------------------- #

UPDATE_AVAILABLE = {
    "available": True,
    "current": "0.3.0",
    "latest": "0.9.0",
    "command": "uv tool upgrade octacam",
}


def _init_banner(page, payload):
    """Call the real initUpdateBanner against the loaded DOM; returns its bool."""
    return page.evaluate(
        """async (payload) => {
            const m = await import('./js/update.js');
            return m.initUpdateBanner(payload);
        }""",
        payload,
    )


def test_update_banner_shows_command_when_available(page):
    assert _init_banner(page, UPDATE_AVAILABLE) is True
    assert prop(page, "#update-banner", "e => e.classList.contains('hidden')") is False
    assert "0.9.0" in prop(page, "#update-banner", "e => e.textContent")
    assert (
        prop(page, "#update-banner .update-cmd", "e => e.textContent")
        == "uv tool upgrade octacam"
    )


def test_update_banner_hidden_when_no_update(page):
    payload = {"available": False, "current": "0.3.0", "latest": None, "command": ""}
    assert _init_banner(page, payload) is False
    assert prop(page, "#update-banner", "e => e.classList.contains('hidden')") is True


def test_update_banner_dismiss_persists_until_newer(page):
    page.evaluate("() => localStorage.removeItem('octacam.updateDismissed')")
    assert _init_banner(page, UPDATE_AVAILABLE) is True
    page.click("#update-dismiss-btn")
    assert prop(page, "#update-banner", "e => e.classList.contains('hidden')") is True
    assert (
        page.evaluate("() => localStorage.getItem('octacam.updateDismissed')")
        == "0.9.0"
    )
    # Same version stays dismissed; a newer release re-shows the banner.
    assert _init_banner(page, UPDATE_AVAILABLE) is False
    assert _init_banner(page, {**UPDATE_AVAILABLE, "latest": "1.0.0"}) is True


# --- shutdown dialog (shut down & process) --------------------------------- #


def _make_shutdown(page: Page) -> None:
    """Construct the real ShutdownDialog against the loaded DOM as window.__sd."""
    page.evaluate(
        """async () => {
            const m = await import('./js/shutdown.js');
            window.__sd = new m.ShutdownDialog();
        }"""
    )


def test_shutdown_offers_three_way_choice_when_work_exists(page):
    _make_shutdown(page)
    result = page.evaluate(
        """async () => {
            const p = window.__sd.confirm({ recordingActive: false, hasWork: true,
            peerCount: 1 });
            const visible =
            !document.getElementById('shutdown-dialog').classList.contains('hidden');
            const btns = ['shutdown-cancel', 'shutdown-plain', 'shutdown-process']
                .every(id => document.getElementById(id) !== null);
            document.getElementById('shutdown-process').click();
            return { visible, btns, choice: await p };
        }"""
    )
    assert result == {"visible": True, "btns": True, "choice": "process"}


def test_shutdown_plain_button_resolves_shutdown(page):
    _make_shutdown(page)
    choice = page.evaluate(
        """async () => {
            const p = window.__sd.confirm({ recordingActive: false, hasWork: true,
            peerCount: 1 });
            document.getElementById('shutdown-plain').click();
            return await p;
        }"""
    )
    assert choice == "shutdown"


def test_shutdown_confirms_even_when_nothing_recorded(page):
    """The no-work path still asks before killing the server.

    It used to return "shutdown" immediately, so the one path /api/shutdown
    actually honours had no confirmation at all -- from a bare icon button sitting
    next to save-config. The three-way modal stays out of the way (there is
    nothing to process), but a plain confirm is not optional.
    """
    _make_shutdown(page)
    result = page.evaluate(
        """async () => {
            const asked = [];
            window.confirm = (m) => { asked.push(m); return true; };
            const choice = await window.__sd.confirm({ recordingActive: false, hasWork:
            false });
            const hidden =
            document.getElementById('shutdown-dialog').classList.contains('hidden');
            return { choice, hidden, asked: asked.length };
        }"""
    )
    assert result == {"choice": "shutdown", "hidden": True, "asked": 1}


def test_shutdown_declined_when_nothing_recorded_cancels(page):
    _make_shutdown(page)
    choice = page.evaluate(
        """async () => {
            window.confirm = () => false;  // operator backs out
            return await window.__sd.confirm({ recordingActive: false, hasWork: false
            });
        }"""
    )
    assert choice == "cancel"


def test_shutdown_warns_about_other_browsers_on_every_path(page):
    """The peer warning used to exist only on the recordingActive path, which the
    server rejects with 409 -- so in practice nobody ever saw it.
    """
    _make_shutdown(page)
    message = page.evaluate(
        """async () => {
            let seen = "";
            window.confirm = (m) => { seen = m; return true; };
            await window.__sd.confirm({ recordingActive: false, hasWork: false,
            peerCount: 3 });
            return seen;
        }"""
    )
    assert "2 other browsers are connected" in message


def test_shutdown_while_recording_uses_binary_confirm(page):
    _make_shutdown(page)
    result = page.evaluate(
        """async () => {
            window.confirm = () => true;  // operator accepts the speed-bump
            const modalShown = [];
            const choice = await window.__sd.confirm({ recordingActive: true, hasWork:
            false, peerCount: 2 });
            const hidden =
            document.getElementById('shutdown-dialog').classList.contains('hidden');
            return { choice, hidden };  // no 3-way modal while recording
        }"""
    )
    assert result == {"choice": "shutdown", "hidden": True}


def test_shortcuts_suppressed_while_shutdown_dialog_open(page):
    """Every modal must mute the bare-key layer, not just the two hard-coded ids.

    #shutdown-dialog was added without being listed in suppressed(), so with the
    Shut down / Shut down & process dialog open and awaiting a choice, `t`/`f`/`x`
    and friends still acted on the app behind it -- and Ctrl+Enter clicked
    #record-button, starting a recording that made the pending shutdown 409.
    """
    init_shortcuts(page)
    page.evaluate(
        "() => document.getElementById('shutdown-dialog').classList.remove('hidden')"
    )
    key(page, "f")
    key(page, "x")
    key(page, "]")
    assert page.evaluate("() => window.__calls") == []


def test_shortcuts_resume_when_shutdown_dialog_closes(page):
    init_shortcuts(page)
    dlg = "() => document.getElementById('shutdown-dialog').classList"
    page.evaluate(f"{dlg}.remove('hidden')")
    key(page, "f")
    page.evaluate(f"{dlg}.add('hidden')")
    key(page, "f")
    assert len(page.evaluate("() => window.__calls")) == 1


def test_ctrl_enter_does_not_record_while_shutdown_dialog_open(page):
    """The specific damage: Ctrl+Enter is bound to the record button."""
    init_shortcuts(page)
    clicked = page.evaluate(
        """async () => {
            const hits = [];
            document.getElementById('record-button')
                .addEventListener('click', () => hits.push('record'));
            document.getElementById('shutdown-dialog').classList.remove('hidden');
            document.dispatchEvent(new KeyboardEvent('keydown', {
                key: 'Enter', ctrlKey: true, bubbles: true, cancelable: true,
            }));
            return hits;
        }"""
    )
    assert clicked == []


def test_save_config_button_disabled_until_cameras_exist(page):
    """It is wired in buildCameras(), so before that (and forever, if camera init
    fails) clicking it or pressing Ctrl+S silently did nothing while it looked
    live. It must read as disabled until it actually works.
    """
    assert prop(page, "#save-config-btn", "e => e.disabled") is True


def test_shutdown_cancel_button_resolves_cancel(page):
    _make_shutdown(page)
    choice = page.evaluate(
        """async () => {
            const p = window.__sd.confirm({ recordingActive: false, hasWork: true,
            peerCount: 1 });
            document.getElementById('shutdown-cancel').click();
            return await p;
        }"""
    )
    assert choice == "cancel"


# --- deferred startup: shell renders first, grid fills in later ------------- #

# Replaces window.WebSocket before app.js boots so main()'s socket never hits a
# real server; window.__pushWs(obj) delivers a JSON message to the live socket.
_WS_STUB = """
window.__wsSockets = [];
class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.binaryType = "blob";
    window.__wsSockets.push(this);
    setTimeout(() => this.onopen && this.onopen({}), 0);
  }
  send() {}
  close() { this.readyState = 3; this.onclose && this.onclose({}); }
}
FakeWebSocket.CONNECTING = 0;
FakeWebSocket.OPEN = 1;
FakeWebSocket.CLOSING = 2;
FakeWebSocket.CLOSED = 3;
window.WebSocket = FakeWebSocket;
window.__pushWs = (obj) => {
  const ws = window.__wsSockets[window.__wsSockets.length - 1];
  if (ws && ws.onmessage) ws.onmessage({ data: JSON.stringify(obj) });
};
"""


def _system_payload(*, ready, plugins=None):
    payload = {
        "session": "s1",
        "version": "test",
        "update": None,
        "ready": ready,
        "init_error": None,
        "missing_cameras": [],
        "config_dir": "/x",
        "plugins": plugins or {},
        "managed_trigger_available": False,
        "display_refresh_interval_ms": 100,
        "theme": "dark",
        "formats": [
            {"save_method": "ffmpeg", "label": "H.264"},
            {"save_method": "raw", "label": "Raw"},
        ],
        "cameras": [],
    }
    if ready:
        payload["cameras"] = [
            {
                "index": 0,
                "serial": "S0",
                "name": "cam0",
                "width": 640,
                "height": 480,
                "layout": {
                    "window_x": -1.0,
                    "window_y": -1.0,
                    "window_width": -1.0,
                    "window_height": -1.0,
                },
                "transform": {"scale_x": 1.0, "scale_y": 1.0, "rotation_deg": 0.0},
                "saved_transform": {
                    "scale_x": 1.0,
                    "scale_y": 1.0,
                    "rotation_deg": 0.0,
                },
                "center_x": False,
                "center_y": False,
            }
        ]
    return payload


def _state_payload(*, ready):
    return {
        "state": "idle",
        "ready": ready,
        "init_error": None,
        "remaining_ms": None,
        "recording_id": None,
        "recordings_made": 0,
        "save_dir": "/x",
        "disk_free_bytes": 0,
        "settings": {"fps": 50.0, "duration_s": 20.0, "save_dir": "/x"},
        "cameras": [],
    }


def test_grid_placeholder_shows_then_fills_on_system_push(static_server, browser):
    """The real main() serves the shell immediately against a not-ready system
    (loading placeholder, no tiles), then builds the grid when a ready `system`
    message arrives over the socket -- the whole point of deferred startup.
    """
    page = browser.new_page()
    ready = {"v": False}

    def json_route(builder):
        return lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(builder()),
        )

    # Catch-all first so specific routes (registered after) win; anything else
    # the SPA fetches at load (e.g. nvenc capabilities) just gets {}.
    page.route("**/api/**", json_route(dict))
    page.route("**/api/system", json_route(lambda: _system_payload(ready=ready["v"])))
    page.route("**/api/state", json_route(lambda: _state_payload(ready=ready["v"])))
    page.add_init_script(_WS_STUB)

    try:
        page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")

        # Shell served against the not-ready system: a placeholder, zero tiles.
        page.wait_for_selector(".grid-placeholder", timeout=5000)
        assert page.eval_on_selector_all("#grid .tile", "els => els.length") == 0
        assert "Connecting" in page.eval_on_selector(
            ".grid-placeholder", "el => el.textContent"
        )

        # Cameras finished opening on the server: push the ready `system` message.
        ready["v"] = True
        page.evaluate(
            "(sys) => window.__pushWs(sys)",
            {"type": "system", **_system_payload(ready=True)},
        )

        # The grid fills in and the placeholder is gone -- no reload.
        page.wait_for_selector("#grid .tile", timeout=5000)
        assert page.eval_on_selector_all("#grid .tile", "els => els.length") == 1
        assert page.eval_on_selector_all(".grid-placeholder", "els => els.length") == 0
    finally:
        page.close()


# The triggerbox tab's status slice: one Auto (cover exposure) strobe on ch1, so
# the timing plot has a light row whose on-time comes from the live exposures.
_TRIGGERBOX_STATUS = {
    "ready": True,
    "device": "/dev/ttyACM0",
    "arduino_state": "idle",
    "firmware": "TRIGGERBOX 4 abc1234",
    "firmware_ok": True,
    "firmware_state": "current",
    "needs_flash": False,
    "error": None,
    "guard_us": 100,
    "cameras": [{"pin": "D13", "pulse_us": 500, "delay_us": 0}],
    "lights": [
        {
            "channel": 1,
            "pin": "D5",
            "mode": "strobe",
            "duty_mode": "auto",
            "duty_percent": 20,
            "delay_us": 0,
        }
    ],
    "web": {"module": "/plugins/triggerbox/triggerbox.js"},
}


def test_triggerbox_auto_strobe_updates_when_the_camera_system_attaches(
    static_server, browser
):
    """An Auto strobe's on-time reaches the timing plot after deferred startup.

    Serve-first startup means the triggerbox tab is constructed -- and reads
    /api/triggerbox/exposures -- while the server still holds the hardware-free
    placeholder camera system, so it sees zero exposures and every Auto (cover
    exposure) strobe falls back to its manual duty percent. The `system` push
    that fills the grid in must also make the tab re-read the exposures, or the
    plot disagrees with the on-time the board is actually armed with for the
    whole session.
    """
    page = browser.new_page()
    ready = {"v": False}
    exposure_reads = {"n": 0}

    def json_route(builder):
        return lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(builder()),
        )

    def exposures():
        exposure_reads["n"] += 1
        # Before the cameras open the endpoint reports no cameras at all (it
        # iterates controller.camera_system, which is CameraSystem.pending()).
        cameras = (
            [
                {
                    "index": 0,
                    "name": "cam0",
                    "exposure_us": 5000.0,
                    "trigger_delay_us": 0.0,
                }
            ]
            if ready["v"]
            else []
        )
        return {"guard_us": 100, "duty_auto_default": False, "cameras": cameras}

    plugins = {"triggerbox": _TRIGGERBOX_STATUS}
    # Catch-all first so the specific routes registered after it win.
    page.route("**/api/**", json_route(dict))
    page.route(
        "**/api/system",
        json_route(lambda: _system_payload(ready=ready["v"], plugins=plugins)),
    )
    page.route("**/api/state", json_route(lambda: _state_payload(ready=ready["v"])))
    page.route("**/api/triggerbox/exposures", json_route(exposures))
    # The plugin's UI bundle lives outside web/static; serve the real file.
    page.route(
        "**/plugins/triggerbox/triggerbox.js",
        lambda route: route.fulfill(
            status=200,
            content_type="text/javascript",
            body=TRIGGERBOX_JS.read_text(),
        ),
    )
    page.add_init_script(_WS_STUB)

    try:
        page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")

        # No exposures yet: the Auto strobe is drawn at its manual duty (20% of
        # the 20 ms period = 4 ms) and the summary says so.
        page.wait_for_function(
            """() => document.getElementById('triggerbox-timing-summary')
                     ?.textContent.includes('no camera exposures yet')""",
            timeout=5000,
        )
        assert (
            page.eval_on_selector(
                "#triggerbox-timing-viz rect.tb-led title", "el => el.textContent"
            )
            == "on 4.00 ms"
        )

        # Cameras finished opening on the server: push the ready `system`, which
        # carries each plugin's status slice through to its tab.
        ready["v"] = True
        page.evaluate(
            "(sys) => window.__pushWs(sys)",
            {"type": "system", **_system_payload(ready=True, plugins=plugins)},
        )

        # The Auto strobe now brackets the longest exposure + the guard band.
        page.wait_for_function(
            """() => document.getElementById('triggerbox-timing-summary')
                     ?.textContent.includes(
                         'longest exposure 5.00 ms + 100 \N{MICRO SIGN}s guard')""",
            timeout=5000,
        )
        assert (
            page.eval_on_selector(
                "#triggerbox-timing-viz rect.tb-led title", "el => el.textContent"
            )
            == "on 5.10 ms"  # 5 ms exposure + 100 us guard
        )
        # ...and the guard band is drawn past the exposure it covers.
        assert (
            page.eval_on_selector_all(
                "#triggerbox-timing-viz rect.tb-guard", "els => els.length"
            )
            == 1
        )
        # The reads are debounced: a page load must not turn into a fetch storm.
        assert 2 <= exposure_reads["n"] <= 4, exposure_reads["n"]
    finally:
        page.close()


def _make_triggerbox_tab(page: Page, status: dict) -> None:
    """The real TriggerboxTab in a fresh panel as window.__tb, against a fetch
    stub that records each request in window.__reqs and answers
    /api/triggerbox/dim from window.__dimReply (status, body).
    """
    page.route(
        "**/plugins/triggerbox/triggerbox.js",
        lambda route: route.fulfill(
            status=200, content_type="text/javascript", body=TRIGGERBOX_JS.read_text()
        ),
    )
    page.evaluate(
        """async (status) => {
            window.__reqs = [];
            window.__notes = [];
            window.__dimReply = null;
            window.fetch = async (url, opts) => {
                const body = opts?.body ? JSON.parse(opts.body) : null;
                window.__reqs.push([opts?.method || 'GET', url, body]);
                if (url === '/api/triggerbox/dim') {
                    const [code, data] = window.__dimReply ||
                        [200, { dim: [{ pin: body.pin, percent: body.percent }] }];
                    return { ok: code < 300, status: code, json: async () => data };
                }
                return { ok: true, status: 200, json: async () => ({}) };
            };
            const { default: Tab } = await import('/plugins/triggerbox/triggerbox.js');
            const panel = document.createElement('section');
            document.body.appendChild(panel);
            window.__tb = new Tab({
                name: 'triggerbox', panel, status,
                send: () => {},
                notify: (level, msg) => window.__notes.push([level, msg]),
                getRecordSettings: () => ({ fps: 50, duration_s: 10 }),
            });
            window.__tb.setConnected(true);
            await new Promise((r) => setTimeout(r, 0));
        }""",
        status,
    )


def test_triggerbox_dim_slider_sets_follows_and_snaps_back(page):
    """A configured dim output gets a 0-100 % control: an edit posts the level,
    a push from another client moves it, and a level the board refuses snaps
    back to the one it holds.
    """
    status = {
        **_TRIGGERBOX_STATUS,
        "dim": [{"pin": "D9", "percent": 40}],
    }
    # The IR strobe on the driver board's line: the tab keeps the config's pin.
    status["lights"] = [{**status["lights"][0], "pin": "D10"}]
    _make_triggerbox_tab(page, status)
    assert page.evaluate(
        "() => window.__tb.getStartParams().lights.map((l) => l.pin)"
    ) == ["D10"]
    row = "#triggerbox-dims .tb-dim-row[data-pin='D9']"
    assert not _hidden(page, "#triggerbox-dim-section")
    assert prop(page, f"{row} .tb-dim-range", "e => e.value") == "40"
    assert prop(page, f"{row} .tb-dim-range", "e => e.disabled") is False

    def set_number(value: str) -> None:
        page.evaluate(
            """async ([sel, value]) => {
                const input = document.querySelector(sel);
                input.value = value;
                input.dispatchEvent(new Event('change'));
                await new Promise((r) => setTimeout(r, 0));
            }""",
            [f"{row} .tb-dim-number", value],
        )

    set_number("125")  # clamped to the input's max
    dims = [r for r in page.evaluate("() => window.__reqs") if r[1].endswith("/dim")]
    assert dims == [["POST", "/api/triggerbox/dim", {"pin": "D9", "percent": 100}]]
    assert prop(page, f"{row} .tb-dim-range", "e => e.value") == "100"

    page.evaluate("() => window.__tb.applyState({ dim: [{ pin: 'D9', percent: 60 }] })")
    assert prop(page, f"{row} .tb-dim-number", "e => e.value") == "60"

    page.evaluate("() => { window.__dimReply = [409, { detail: 'D9 is in use' }]; }")
    set_number("10")
    assert prop(page, f"{row} .tb-dim-range", "e => e.value") == "60"
    assert ["error", "D9 is in use"] in page.evaluate("() => window.__notes")

    # A camera line on the dimmed pin is flagged before the board refuses it.
    page.evaluate(
        """() => {
            window.__tb.cameras[0].pin = 'D9';
            window.__tb._renderTiming();
        }"""
    )
    assert "pin D9 is dimmed" in prop(
        page, "#triggerbox-timing-summary", "e => e.textContent"
    )

    page.evaluate("() => window.__tb.setConnected(false)")
    assert prop(page, f"{row} .tb-dim-range", "e => e.disabled") is True


def test_triggerbox_offers_a_flash_during_the_preview_but_not_during_a_take(page):
    _make_triggerbox_tab(page, _TRIGGERBOX_STATUS)
    running = {"ready": True, "needs_flash": True, "state": "running"}
    push = "(state) => window.__tb.applyState(state)"
    page.evaluate(push, {**running, "busy": False})
    assert not _hidden(page, "#triggerbox-fw-flash")
    page.evaluate(push, {**running, "busy": True})
    assert _hidden(page, "#triggerbox-fw-flash")


def test_triggerbox_dim_section_hidden_without_dim_outputs(page):
    _make_triggerbox_tab(page, _TRIGGERBOX_STATUS)
    assert _hidden(page, "#triggerbox-dim-section")


def test_flywheel_tab_seeds_its_loop_from_the_configured_command(
    static_server, browser
):
    """A rig's configured loop program shows up in the tab.

    The loop command used to live only in these fields, so it could not be
    configured per rig and a recording's config snapshot had nothing to restore.
    The plugin now publishes it in its status; the tab must seed the fields from
    it (the sign of n_steps being the initial direction), or a snapshot-restored
    program would silently run with the markup's defaults instead.
    """
    page = browser.new_page()
    status = {
        "ready": True,
        "device": "/dev/ttyACM0",
        "firmware": "FLYWHEEL 1 abc1234",
        "firmware_ok": True,
        "firmware_state": "current",
        "needs_flash": False,
        "error": None,
        "command": {
            "n_steps": -2048,  # negative: starts counter-clockwise
            "step_interval_us": 1200,
            "rest_duration_ms": 500,
            "n_repeats": 5,
            "init_wait_duration_s": 2,
        },
        "web": {"module": "/plugins/flywheel/flywheel.js"},
    }
    plugins = {"flywheel": status}
    page.route(
        "**/api/**",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body="{}"
        ),
    )
    page.route(
        "**/api/system",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_system_payload(ready=True, plugins=plugins)),
        ),
    )
    page.route(
        "**/api/state",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_state_payload(ready=True)),
        ),
    )
    page.route(
        "**/plugins/flywheel/flywheel.js",
        lambda route: route.fulfill(
            status=200,
            content_type="text/javascript",
            body=FLYWHEEL_JS.read_text(),
        ),
    )
    page.add_init_script(_WS_STUB)

    try:
        page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")
        page.wait_for_function(
            "() => document.getElementById('loop-steps')?.value === '2048'",
            timeout=5000,
        )
        values = page.evaluate(
            """() => ({
                steps: document.getElementById('loop-steps').value,
                interval: document.getElementById('loop-interval').value,
                rest: document.getElementById('loop-rest').value,
                repeats: document.getElementById('loop-repeats').value,
                wait: document.getElementById('loop-wait').value,
                ccw: document.getElementById('loop-dir-ccw').checked,
                cw: document.getElementById('loop-dir-cw').checked,
            })"""
        )
        assert values == {
            "steps": "2048",  # the field is unsigned; the sign picked the direction
            "interval": "1200",
            "rest": "500",
            "repeats": "5",
            "wait": "2",
            "ccw": True,
            "cw": False,
        }
        # The module owns its tab: the button is added after the core tabs.
        assert page.eval_on_selector_all(
            "#tabs button[data-tab]", "els => els.map(e => e.textContent)"
        ) == ["Record", "Camera", "View", "Benchmark", "Flywheel"]
    finally:
        page.close()


def test_incomplete_rig_warning_names_each_missing_camera(static_server, browser):
    """A rig that opened fewer cameras than its config asks for must not look
    like a healthy one with a smaller grid: a persistent warning names each
    missing camera and why. The cameras open after the page is served, so the
    shortfall arrives with the `system` push that fills the grid in.
    """
    page = browser.new_page()

    def json_route(builder):
        return lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(builder()),
        )

    page.route("**/api/**", json_route(dict))
    page.route("**/api/system", json_route(lambda: _system_payload(ready=False)))
    page.route("**/api/state", json_route(lambda: _state_payload(ready=False)))
    page.add_init_script(_WS_STUB)
    missing = [
        {"serial": "S1", "reason": "not found"},
        {"serial": "S2", "reason": "failed to open: device busy"},
    ]

    try:
        page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")
        page.wait_for_selector(".grid-placeholder", timeout=5000)
        assert _hidden(page, "#rig-alert")

        page.evaluate(
            "(sys) => window.__pushWs(sys)",
            {
                "type": "system",
                **_system_payload(ready=True),
                "missing_cameras": missing,
            },
        )
        page.wait_for_selector("#rig-alert", state="visible", timeout=5000)
        text = page.eval_on_selector("#rig-alert", "el => el.textContent")
        assert "1 of 3 configured cameras" in text
        assert "S1: not found" in text
        assert "S2: failed to open: device busy" in text

        # It stays up on every tab, not only the Record tab.
        page.click('#tabs button[data-tab="view"]')
        assert page.is_visible("#rig-alert")
    finally:
        page.close()


# --- benchmark report (diagnose.js) ----------------------------------------- #


def _bench_trial(name, achieved_fps, max_queue_depth):
    return {
        "serial": name.upper(),
        "name": name,
        "width": 160,
        "height": 120,
        "target_fps": 60.0,
        "achieved_fps": achieved_fps,
        "grabbed": 300,
        "dropped": 0,
        "drop_rate": 0.0,
        "max_queue_depth": max_queue_depth,
        "stages": {},
    }


def test_benchmark_queue_peaks_are_of_the_benchmarked_writer_queue(page):
    """Each queue peak is shown against the writer queue the benchmark ran
    with (the rig's record.writer_queue_size), not a hard-coded bound.
    """
    report = {
        "backend": "fake",
        "n_cameras": 1,
        "target_fps": 60.0,
        "trigger_source": "software",
        "save_method": "ffmpeg",
        "ffmpeg_params": "-c:v libx264",
        "writer_queue_size": 7,
        "duration_s": 5.0,
        "trials": [_bench_trial("cam0", 60.0, 3)],
        "achieved_fps": 60.0,
        "drop_rate": 0.0,
        "achievable": True,
        "bottleneck": "none",
        "bottleneck_label": "none",
        "ceilings": None,
        "predicted_max_fps": 90.0,
        "measured_max_fps": None,
        "max_confirmed": False,
        "freerun_max_fps": None,
        "hardware_max_fps": 85.0,
        "transfer_bound": False,
        "throughput_mbps": {},
        "throughput_mbps_total": None,
        "freerun_trials": [_bench_trial("cam0", 85.0, 5)],
        "system_cpu_percent": None,
        "load_per_core": None,
        "recommendations": [],
        "jitter_p99_ms": None,
        "cpu_percent": None,
        "notes": [],
    }
    cells = page.evaluate(
        """async (report) => {
            const m = await import('./js/diagnose.js');
            new m.BenchmarkTab({ notify: () => {} }).applyReport(report);
            return [...document.querySelectorAll('#bench-results td')]
                .map((td) => td.textContent);
        }""",
        report,
    )
    assert "3 of 7" in cells  # the end-to-end trial
    assert "5 of 7" in cells  # the free-run trial


def test_benchmark_progress_only_grows_and_the_verdict_names_the_reports_label(page):
    """The bar eases toward each step's end of the seconds budget and never
    moves back; the verdict shows the label the report ships.
    """
    out = page.evaluate(
        """async () => {
            const m = await import('./js/diagnose.js');
            const tab = new m.BenchmarkTab({ notify: () => {} });
            const fill = document.getElementById('bench-progress-fill');
            const widths = [];
            for (const [elapsed_s, step_s] of [[0, 2], [2, 3], [1, 1]]) {
                tab.applyProgress(
                    { phase: 'P', detail: '', elapsed_s, step_s, total_s: 10 });
                widths.push(fill.style.width);
            }
            const label = document.getElementById('bench-progress-label').textContent;
            tab.applyReport({
                target_fps: 60, achievable: false, bottleneck: 'encode',
                bottleneck_label: 'encoding (x)', ceilings: null, trials: [],
                writer_queue_size: 7,
            });
            const verdict = document.querySelector('.bench-verdict').textContent;
            return { widths, label, verdict };
        }"""
    )
    assert out["widths"] == ["20%", "50%", "50%"]
    assert out["label"] == "P \N{MIDDLE DOT} about 9 s left"
    assert out["verdict"].endswith("limited by encoding (x)")


# --- shared helpers (util.js) and the plugin-tab base (serial.js) ----------- #


def test_store_never_throws_when_storage_is_unavailable(page):
    """A private window or sandbox makes localStorage throw: a read is null and
    a write is dropped, so a remembered preference can never break a tab.
    """
    result = page.evaluate(
        """async () => {
            const { store } = await import('./js/util.js');
            const saved = Object.getOwnPropertyDescriptor(window, 'localStorage');
            Object.defineProperty(window, 'localStorage', {
                configurable: true, get() { throw new Error('denied'); },
            });
            try {
                store.set('octacam.x', 1);
                return store.get('octacam.x');
            } finally {
                Object.defineProperty(window, 'localStorage', saved);
            }
        }"""
    )
    assert result is None


def test_request_returns_the_body_or_notifies_and_returns_null(page):
    result = page.evaluate(
        """async () => {
            const { request } = await import('./js/util.js');
            const notes = [];
            const notify = (level, msg) => notes.push([level, msg]);
            const opts = { action: 'Thing', notify };
            const reply = (ok, status, body) => async () =>
                ({ ok, status, json: async () => body });
            window.fetch = reply(true, 200, { a: 1 });
            const ok = await request('GET', '/x', undefined, opts);
            window.fetch = reply(false, 422, { detail: 'bad value' });
            const rejected = await request('PUT', '/x', {}, opts);
            window.fetch = reply(false, 500, null);
            const failed = await request('PUT', '/x', {}, opts);
            window.fetch = async () => { throw new TypeError('offline'); };
            const unreachable = await request('PUT', '/x', {}, opts);
            return { ok, rejected, failed, unreachable, notes };
        }"""
    )
    assert result["ok"] == {"a": 1}
    assert result["rejected"] is result["failed"] is result["unreachable"] is None
    assert result["notes"] == [
        ["error", "bad value"],
        ["error", "Thing failed (HTTP 500)"],
        ["error", "Thing failed: server unreachable"],
    ]


def test_modal_dismisses_on_escape_and_backdrop_and_returns_focus(page):
    result = page.evaluate(
        """async () => {
            const { Modal } = await import('./js/util.js');
            const overlay = document.getElementById('dir-dialog');
            const modal = new Modal(overlay);
            const opener = document.getElementById('shutdown-btn');
            opener.focus();
            modal.open();
            const inside = overlay.contains(document.activeElement);
            document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape',
            bubbles: true }));
            const afterEscape = { hidden: !modal.isOpen, focus: document.activeElement
            === opener };
            modal.open();
            overlay.dispatchEvent(new MouseEvent('click', { bubbles: true }));
            return { inside, afterEscape, afterBackdrop: !modal.isOpen };
        }"""
    )
    assert result == {
        "inside": True,
        "afterEscape": {"hidden": True, "focus": True},
        "afterBackdrop": True,
    }


def _make_serial_tab(page: Page, status: dict) -> None:
    """A minimal SerialTab subclass ("probe") in a fresh panel as window.__st,
    against a fetch stub that records each request in window.__reqs.
    """
    page.evaluate(
        """async (status) => {
            window.__reqs = [];
            window.__notes = [];
            window.__replies = {
                '/api/serial/ports': { ports: [
                    { device: '/dev/ttyS0', board_name: 'UART', likely_microcontroller:
                    false },
                    { device: '/dev/ttyUSB0', board_name: 'CH340',
                    likely_microcontroller: true },
                    { device: '/dev/ttyACM0', board_name: 'Nano',
                    likely_microcontroller: true,
                      likely_arduino: true },
                ] },
                '/api/probe/firmware': { state: 'outdated', needs_flash: true,
                    can_flash: true, needed_build: 'b2' },
                '/api/probe/reconnect': { ready: true, device: '/dev/ttyACM0', error:
                null },
            };
            window.fetch = async (url, opts) => {
                window.__reqs.push([opts?.method || 'GET', url, opts?.body ?
                JSON.parse(opts.body) : null]);
                return { ok: true, status: 200, json: async () => window.__replies[url]
                ?? {} };
            };
            const { SerialTab } = await import('/js/serial.js');
            class Probe extends SerialTab {
                constructor(ctx) { super(ctx, '<p id="probe-body"></p>'); this.busy =
                false; this.start(ctx.status); }
                boardBusy() { return this.busy; }
            }
            const panel = document.createElement('section');
            document.body.appendChild(panel);
            window.__st = new Probe({
                name: 'probe', panel, status,
                notify: (level, msg) => window.__notes.push([level, msg]),
            });
            await new Promise((r) => setTimeout(r, 0));
        }""",
        status,
    )


def test_serial_tab_renders_the_link_block_ports_and_reconnects(page):
    """The shared block every plugin tab shows: a not-open notice naming the
    device, a port picker listing microcontrollers Arduinos first (the current
    device always present), and a Reconnect that posts the picked port.
    """
    _make_serial_tab(page, {"ready": False, "device": "/dev/ttyACM9"})
    assert not _hidden(page, "#probe-status")
    assert "(/dev/ttyACM9) is not open" in prop(
        page, "#probe-status-msg", "e => e.textContent"
    )
    assert page.eval_on_selector_all(
        "#probe-port option", "els => els.map(e => e.value)"
    ) == [
        "/dev/ttyACM9",
        "/dev/ttyACM0",
        "/dev/ttyUSB0",
    ]
    assert prop(page, "#probe-body", "e => e !== null")

    page.evaluate(
        """async () => {
            document.getElementById('probe-port').value = '/dev/ttyACM0';
            await window.__st.reconnect();
        }"""
    )
    assert [
        "POST",
        "/api/probe/reconnect",
        {"device": "/dev/ttyACM0"},
    ] in page.evaluate("() => window.__reqs")
    assert _hidden(page, "#probe-status")
    assert page.evaluate("() => window.__notes") == [
        ["info", "Serial port /dev/ttyACM0 connected."]
    ]


def test_serial_tab_firmware_banner_follows_readiness_and_busy_board(page):
    _make_serial_tab(
        page, {"ready": True, "device": "/dev/ttyACM0", "needs_flash": True}
    )
    assert not _hidden(page, "#probe-fw-flash")
    assert "current build b2" in prop(page, "#probe-fw-flash-msg", "e => e.textContent")
    assert prop(page, "#probe-fw-flash-btn", "e => e.disabled") is False
    # A busy board (armed, jogging, running) hides it: a flash would interrupt it.
    page.evaluate("() => { window.__st.busy = true; window.__st.refresh(); }")
    assert _hidden(page, "#probe-fw-flash")
    page.evaluate("() => window.__st.applyState({ ready: false })")
    page.evaluate("() => { window.__st.busy = false; window.__st.refresh(); }")
    assert _hidden(page, "#probe-fw-flash")


def test_grid_title_drag_moves_only_past_the_threshold(page):
    """A press that travels under the drag threshold stays a click (it selects
    the tile and leaves the layout alone); a real drag moves the window and
    swallows its trailing click.
    """
    page.evaluate(
        """async () => {
            const m = await import('./js/grid.js');
            const cam = {
                serial: 'S0', name: 'C0', width: 640, height: 480, transform: {},
                layout: { window_x: 0.1, window_y: 0.1, window_width: 0.3,
                window_height: 0.3 },
            };
            window.__grid = new m.CameraGrid(document.getElementById('grid'), [cam]);
        }"""
    )
    box = page.locator(".tile-title").bounding_box()
    x, y = box["x"] + 40, box["y"] + box["height"] / 2
    layout = "() => ({ ...window.__grid.tiles[0].cam.layout })"

    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 2, y + 1)
    page.mouse.up()
    assert page.evaluate(layout)["window_x"] == 0.1
    assert page.evaluate("() => window.__grid.selected") == 0

    page.evaluate("() => { window.__grid.selected = -1; }")
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 60, y + 30, steps=4)
    page.mouse.up()
    moved = page.evaluate(layout)
    assert moved["window_x"] > 0.1 and moved["window_y"] > 0.1
    assert moved["window_width"] == 0.3
    assert (
        page.evaluate("() => window.__grid.selected") == -1
    )  # the drag's click is swallowed


def test_plugin_ended_take_shows_elapsed_time_not_a_countdown(page):
    # A take a plugin ends itself (snap.elapsed_ms, no remaining_ms): the
    # status counts up and names who ends it.
    make_tab(page)
    text = page.evaluate(
        """() => {
            window.__tab.applyState({
                state: "recording", remaining_ms: null, elapsed_ms: 65000,
                ended_by_plugin: "twophoton", recording_id: 1, cameras: [],
            });
            return document.getElementById('record-status').textContent;
        }"""
    )
    assert text.startswith("Recording (twophoton ends it)")
    assert "1:05" in text and "elapsed" in text


# --- background-processing notice (jobs.js) --------------------------------- #

RUNNING_JOB = {
    "job_id": "j1",
    "state": "running",
    "phase": "grid",
    "paused": False,
    "paused_reason": None,
    "current_file": "003",
    "files_done": 2,
    "files_total": 16,
    "item_percent": 40.0,
    "eta_s": 600,
}


def _jobs_notice(page):
    """Construct the real JobsNotice as window.__jobs; notifications land in
    window.__notes as [level, message].
    """
    page.evaluate(
        """async () => {
            const m = await import('./js/jobs.js');
            window.__notes = [];
            window.__jobs = new m.JobsNotice({
                notify: (level, message) => window.__notes.push([level, message]),
            });
        }"""
    )


def _apply_jobs(page, live, ended=()):
    page.evaluate(
        "(jobs) => window.__jobs.apply(jobs)",
        {"live": list(live), "ended": list(ended)},
    )


def test_jobs_banner_shows_running_step_then_pause_then_end(page):
    _jobs_notice(page)
    _apply_jobs(page, [])
    assert prop(page, "#jobs-banner", "e => e.classList.contains('hidden')") is True

    _apply_jobs(page, [RUNNING_JOB])
    text = prop(page, "#jobs-banner", "e => e.textContent")
    assert prop(page, "#jobs-banner", "e => e.classList.contains('hidden')") is False
    assert "building a grid video" in text
    assert "003, 3 of 16, ~10 min left" in text
    assert "pauses once this step is done" in text
    assert page.evaluate("window.__jobs.busyMessage()").startswith(
        "Background processing is still building a grid video (003, ~10 min left)"
    )

    paused = {
        **RUNNING_JOB,
        "paused": True,
        "paused_reason": "capture-active",
        "files_done": 3,
    }
    _apply_jobs(page, [paused])
    text = prop(page, "#jobs-banner", "e => e.textContent")
    assert "paused (building a grid video, 3 of 16 done)" in text
    assert "resumes when you close octacam" in text
    assert page.evaluate("window.__jobs.busyMessage()") is None
    paused = "Background processing paused \u2014 it resumes when you close octacam."
    assert page.evaluate("window.__notes") == [["info", paused]]

    _apply_jobs(page, [], [{"job_id": "j1", "state": "done", "error": None}])
    assert prop(page, "#jobs-banner", "e => e.classList.contains('hidden')") is True
    assert page.evaluate("window.__notes")[-1] == [
        "info",
        "Background processing finished.",
    ]
    _apply_jobs(page, [], [{"job_id": "j1", "state": "done", "error": None}])
    assert len(page.evaluate("window.__notes")) == 2  # announced once


def test_jobs_already_paused_or_ended_at_page_load_are_not_announced(page):
    _jobs_notice(page)
    paused = {**RUNNING_JOB, "paused": True, "paused_reason": "capture-active"}
    _apply_jobs(page, [paused], [{"job_id": "j0", "state": "failed", "error": "x"}])
    assert page.evaluate("window.__notes") == []
    assert "paused" in prop(page, "#jobs-banner", "e => e.textContent")


def test_manual_pause_says_how_to_resume(page):
    _jobs_notice(page)
    _apply_jobs(page, [{**RUNNING_JOB, "paused": True, "paused_reason": "manual"}])
    assert "octacam jobs resume" in prop(page, "#jobs-banner", "e => e.textContent")


@pytest.mark.parametrize("confirmed", [False, True])
def test_record_start_asks_while_a_background_step_runs(page, confirmed):
    page.evaluate(
        """async (confirmed) => {
            const m = await import('./js/record.js');
            window.__calls = [];
            window.__asked = null;
            window.confirm = (msg) => { window.__asked = msg; return confirmed; };
            window.fetch = async (url, opts) => {
                window.__calls.push(url);
                return { ok: true, status: 202, json: async () => ({}) };
            };
            window.__tab = new m.RecordTab({
                formats: [], getPluginParams: () => ({}), notify: () => {},
                backgroundJobWarning: () => 'still building a grid',
            });
            await window.__tab._start();
        }""",
        confirmed,
    )
    assert page.evaluate("window.__asked") == "still building a grid"
    started = [u for u in page.evaluate("window.__calls") if "recording/start" in u]
    assert bool(started) is confirmed


@pytest.mark.parametrize("allowed", [False, True])
def test_a_plugin_can_hold_a_recording_start(page, allowed):
    # A plugin tab's confirmStart() (a reminder) runs before the start request;
    # false cancels the start.
    page.evaluate(
        """async (allowed) => {
            const m = await import('./js/record.js');
            window.__calls = [];
            window.__asked = 0;
            window.fetch = async (url, opts) => {
                window.__calls.push(url);
                return { ok: true, status: 202, json: async () => ({}) };
            };
            window.__tab = new m.RecordTab({
                formats: [], getPluginParams: () => ({}), notify: () => {},
                confirmPlugins: async () => { window.__asked += 1; return allowed; },
            });
            await window.__tab._start();
        }""",
        allowed,
    )
    assert page.evaluate("window.__asked") == 1
    started = [u for u in page.evaluate("window.__calls") if "recording/start" in u]
    assert bool(started) is allowed


def test_a_plugin_check_that_throws_cancels_the_start_and_says_so(page):
    # Tommy's review: it read "Request failed: server unreachable".
    page.evaluate(
        """async () => {
            const m = await import('./js/record.js');
            window.__calls = [];
            window.__notes = [];
            window.fetch = async (url) => {
                window.__calls.push(url);
                return { ok: true, status: 202, json: async () => ({}) };
            };
            window.__tab = new m.RecordTab({
                formats: [], getPluginParams: () => ({}),
                notify: (level, message) => window.__notes.push([level, message]),
                confirmPlugins: async () => {
                    throw new Error('2-photon: share offline');
                },
            });
            await window.__tab._onButton();
        }"""
    )
    assert not [u for u in page.evaluate("window.__calls") if "recording/start" in u]
    ((level, message),) = page.evaluate("window.__notes")
    assert level == "error"
    assert "plugin's check failed" in message and "share offline" in message
    assert "unreachable" not in message


def test_record_start_does_not_ask_when_no_job_is_busy(page):
    page.evaluate(
        """async () => {
            const m = await import('./js/record.js');
            window.__asked = false;
            window.confirm = () => { window.__asked = true; return true; };
            window.fetch = async () =>
                ({ ok: true, status: 202, json: async () => ({}) });
            window.__tab = new m.RecordTab({
                formats: [], getPluginParams: () => ({}), notify: () => {},
                backgroundJobWarning: () => null,
            });
            await window.__tab._start();
        }"""
    )
    assert page.evaluate("window.__asked") is False


def test_jobs_notice_counts_warnings_and_reports_them_at_the_end(page):
    _jobs_notice(page)
    _apply_jobs(page, [{**RUNNING_JOB, "warning_count": 2}])
    banner = prop(page, "#jobs-banner", "e => e.textContent")
    assert "\u26a0 2 warnings so far" in banner
    _apply_jobs(
        page,
        [],
        [
            {
                "job_id": "j1",
                "state": "done",
                "error": None,
                "warning_count": 2,
                "warnings": [
                    "WARNING: ThorSync recording SyncData167 stopped at its 320 s limit"
                ],
            }
        ],
    )
    level, message = page.evaluate("window.__notes")[-1]
    assert level == "warning"
    assert message.startswith(
        "Background processing finished with 2 warnings \u2014 first: WARNING: ThorSync"
    )
    assert "octacam jobs attach j1" in message


def test_a_plugin_can_replace_the_duration_with_a_checkbox(page):
    # A plugin that ends the take itself (twophoton: "Synced with ThorImage")
    # offers a checkbox; ticked hides Duration, unticked brings it back, and the
    # flip is reported to the plugin. Withdrawn, the plain Duration returns.
    make_tab(page)
    state = page.evaluate(
        """() => {
            const flips = [];
            const shown = (id) => !document.getElementById(id).hidden;
            const read = () => ({
                sync: shown('duration-sync-row'),
                duration: shown('duration-row'),
                warning: shown('duration-sync-warning')
                    ? document.getElementById('duration-sync-warning').textContent
                    : null,
                label: document.getElementById('duration-sync-label').textContent,
            });
            const before = read();
            window.__tab.setDurationSync({
                label: 'Synced with ThorImage:', checked: true,
                warning: 'ThorSync stops first', onChange: (c) => flips.push(c),
            });
            const offered = read();
            const box = document.getElementById('duration-sync');
            box.checked = false;
            box.dispatchEvent(new Event('change'));
            const unticked = read();
            window.__tab.setDurationSync(null);
            return {before, offered, unticked, withdrawn: read(), flips};
        }"""
    )
    assert state["before"] == {
        "sync": False,
        "duration": True,
        "warning": None,
        "label": "Synced:",
    }
    assert state["offered"] == {
        "sync": True,
        "duration": False,
        "warning": "ThorSync stops first",
        "label": "Synced with ThorImage:",
    }
    assert state["unticked"]["duration"] is True
    assert state["flips"] == [False]
    assert state["withdrawn"]["sync"] is False
    assert state["withdrawn"]["duration"] is True
    assert state["withdrawn"]["warning"] is None


TWOPHOTON_JS = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "octacam"
    / "plugins"
    / "twophoton"
    / "web"
    / "twophoton.js"
)


def test_twophoton_offers_synced_with_thorimage(static_server, browser):
    """An armed 2-Photon tab replaces the Record tab's Duration with "Synced with
    ThorImage" (the config's default), gives Duration back when unticked, and
    withdraws the offer when "Arm with recording" is unticked. The ThorSync
    check is the Ready? strip's alone: not repeated under the checkbox.
    """
    page = browser.new_page()
    plugins = {
        "twophoton": {
            "ready": True,
            "device": "/dev/arduinoCams",
            "arduino_state": "idle",
            "match_thorimage": True,
            "max_duration_s": 3600,
            "stop_idle_ms": 2000,
            "thorsync": {
                "folder": "PAM7xCI80/SyncData184",
                "limit_s": 320,
                "planned_folder": "PAM7xCI80/Fly5_Streaming",
                "planned_s": 390,
            },
            "web": {"module": "/plugins/twophoton/twophoton.js"},
        }
    }

    def json_route(builder):
        return lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(builder())
        )

    page.route("**/api/**", json_route(dict))
    page.route(
        "**/api/system",
        json_route(lambda: _system_payload(ready=True, plugins=plugins)),
    )
    page.route("**/api/state", json_route(lambda: _state_payload(ready=True)))
    page.route(
        "**/plugins/twophoton/twophoton.js",
        lambda route: route.fulfill(
            status=200, content_type="text/javascript", body=TWOPHOTON_JS.read_text()
        ),
    )
    page.add_init_script(_WS_STUB)
    try:
        page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")
        page.wait_for_function(
            "() => !document.getElementById('duration-sync-row').hidden", timeout=5000
        )
        assert page.evaluate(
            "() => document.getElementById('duration-sync-label').textContent"
        ) == ("Synced with ThorImage:")
        assert page.evaluate("() => document.getElementById('duration-row').hidden")
        assert page.evaluate(
            "() => document.getElementById('duration-sync-warning').hidden"
        )

        page.evaluate(
            """() => {
                const box = document.getElementById('duration-sync');
                box.checked = false;
                box.dispatchEvent(new Event('change'));
            }"""
        )
        assert not page.evaluate("() => document.getElementById('duration-row').hidden")
        page.evaluate(
            """() => {
                const arm = document.getElementById('twophoton-arm-with-recording');
                arm.disabled = false;
                arm.checked = false;
                arm.dispatchEvent(new Event('change'));
            }"""
        )
        assert page.evaluate(
            "() => document.getElementById('duration-sync-row').hidden"
        )
        assert not page.evaluate("() => document.getElementById('duration-row').hidden")
    finally:
        page.close()


def test_twophoton_reminds_about_thorsync_and_announces_a_missed_take(
    static_server, browser
):
    """ThorImage records ThorSync only with its box ticked: the session's first
    armed take asks first (Cancel keeps it from starting), and a take ThorSync
    did not record is announced in a popup, once.
    """
    page = browser.new_page()
    plugins = {
        "twophoton": {
            "ready": True,
            "device": "/dev/arduinoCams",
            "arduino_state": "idle",
            "match_thorimage": True,
            "max_duration_s": 3600,
            "stop_idle_ms": 2000,
            "thorsync": None,
            "thorsync_remind": True,
            "thorsync_missing": None,
            "web": {"module": "/plugins/twophoton/twophoton.js"},
        }
    }
    starts = []

    def json_route(builder):
        return lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(builder())
        )

    page.route("**/api/**", json_route(dict))
    page.route(
        "**/api/system",
        json_route(lambda: _system_payload(ready=True, plugins=plugins)),
    )
    page.route("**/api/state", json_route(lambda: _state_payload(ready=True)))
    page.route(
        "**/api/recording/start",
        lambda route: (
            starts.append(json.loads(route.request.post_data or "{}")),
            route.fulfill(status=202, content_type="application/json", body="{}"),
        ),
    )
    page.route(
        "**/plugins/twophoton/twophoton.js",
        lambda route: route.fulfill(
            status=200, content_type="text/javascript", body=TWOPHOTON_JS.read_text()
        ),
    )
    page.add_init_script(_WS_STUB)
    shown = (
        "() => !document.getElementById('twophoton-dialog')"
        ".classList.contains('hidden')"
    )
    try:
        page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")
        page.wait_for_function(
            "() => !document.getElementById('duration-sync-row').hidden", timeout=5000
        )
        page.wait_for_function(
            "() => !document.getElementById('record-button').disabled", timeout=5000
        )
        page.click("#record-button")
        page.wait_for_function(shown, timeout=5000)
        assert "ThorSync box ticked" in page.text_content("#twophoton-dialog-msg")
        page.click("#twophoton-dialog-cancel")
        page.wait_for_function(f"() => !({shown})()", timeout=5000)
        page.wait_for_timeout(200)
        assert starts == []

        page.click("#record-button")
        page.wait_for_function(shown, timeout=5000)
        page.click("#twophoton-dialog-ok")
        page.wait_for_timeout(300)
        assert len(starts) == 1
        assert starts[0]["plugin_params"]["twophoton"]["match_thorimage"] is True

        missing = {
            "capture": "Fly1_Streaming",
            "message": "ThorSync did not record ThorImage's last capture",
        }
        state = {"type": "twophoton_state", "state": "idle", "ready": True}
        page.evaluate(
            "(m) => window.__pushWs(m)",
            {**state, "thorsync_remind": True, "thorsync_missing": missing},
        )
        page.wait_for_function(shown, timeout=5000)
        assert page.text_content("#twophoton-dialog-msg") == missing["message"]
        assert page.is_hidden("#twophoton-dialog-cancel")
        page.click("#twophoton-dialog-ok")
        # The same missed capture again (every state push carries it): no popup.
        page.evaluate(
            "(m) => window.__pushWs(m)",
            {**state, "thorsync_remind": True, "thorsync_missing": missing},
        )
        page.wait_for_timeout(200)
        assert not page.evaluate(shown)
    finally:
        page.close()


# --- users, recording name, readiness ---------------------------------------- #


def test_the_recording_name_is_experiment_fly_take_with_next_fly(page):
    sent = []
    page.route(
        "**/api/settings",
        lambda route: (
            sent.append(json.loads(route.request.post_data or "{}")),
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"relative_directory": sent[-1]["relative_directory"]}),
            ),
        ),
    )
    make_tab(page)
    shown = page.evaluate(
        """() => {
            window.__tab.setConnected(true);
            window.__tab.applySettings({relative_directory: '261016_Exp/Fly2/005'});
            const v = (id) => document.getElementById(id).value;
            return {
                parts: [v('take-experiment'), v('take-fly'), v('take-take')],
                split: !document.getElementById('take-name').hidden,
                raw: !document.getElementById('relative-row').hidden,
            };
        }"""
    )
    assert shown == {
        "parts": ["261016_Exp", "Fly2", "005"],
        "split": True,
        "raw": False,
    }
    page.click("#next-fly-btn")
    page.wait_for_function("() => document.getElementById('take-fly').value === 'Fly3'")
    assert sent[-1] == {"relative_directory": "261016_Exp/Fly3/001"}
    # A folder without three levels keeps the raw field.
    raw = page.evaluate(
        """() => {
            window.__tab.applySettings({relative_directory: 'test_take'});
            return !document.getElementById('relative-row').hidden
                && document.getElementById('take-name').hidden;
        }"""
    )
    assert raw


def test_next_fly_logic(page):
    page.goto(page.url)
    result = page.evaluate(
        """async () => {
            const m = await import('./js/record.js');
            return [
                m.nextFly({experiment: 'E', fly: 'Fly9', take: '012'}),
                m.nextFly({experiment: 'E', fly: 'fly', take: 'take3'}),
                m.nextFly({experiment: 'E', fly: 'Fly1', take: '003-w1118'}),
                m.nextFly({experiment: 'E', fly: 'Fly1', take: '002_250uM'}),
                m.nextFly({experiment: 'E', fly: 'Fly1', take: 'opto_V2'}),
                m.splitRecording('E/Fly1/001'),
                m.splitRecording('a/b/Fly1/001'),
            ];
        }"""
    )
    assert result == [
        {"experiment": "E", "fly": "Fly10", "take": "001"},
        {"experiment": "E", "fly": "fly2", "take": "take1"},
        # The number of a line, a dose or a version is not the take's.
        {"experiment": "E", "fly": "Fly2", "take": "001-w1118"},
        {"experiment": "E", "fly": "Fly2", "take": "001_250uM"},
        {"experiment": "E", "fly": "Fly2", "take": "opto_V2"},
        {"experiment": "E", "fly": "Fly1", "take": "001"},
        # Deeper: the raw field (Tommy's review: the 2P walk expects
        # <day>/<fly>/<take>, so the Experiment field holds one folder).
        None,
    ]


def test_experiment_fly_and_take_are_one_folder_each(page):
    make_tab(page)
    warned = page.evaluate(
        """() => {
            const tab = window.__tab;
            tab.applySettings({relative_directory: 'E/Fly1/001'});
            const notes = [];
            tab.notify = (level, message) => notes.push(message);
            let put = null;
            tab._put = (partial) => { put = partial; };
            tab._commitTakeName({experiment: 'a/b', fly: 'Fly1', take: '001'});
            return {notes, put};
        }"""
    )
    assert warned["put"] is None
    assert any("one folder name" in n for n in warned["notes"])


def test_next_fly_bumps_the_fly_number_not_a_genotype_after_it(page):
    page.goto(page.url)
    flies = page.evaluate(
        """async () => {
            const m = await import('./js/record.js');
            const next = (fly) => m.nextFly({experiment: 'E', fly, take: '3'}).fly;
            return ['Fly1_GCaMP6s', 'Fly2_MDN3', 'R57C10_Fly03', 'P9_fly2',
                    'Larva1_x2', 'R57C10_1', 'R57C10-07', '3_MDN'].map(next);
        }"""
    )
    assert flies == [
        "Fly2_GCaMP6s",
        "Fly3_MDN3",
        "R57C10_Fly04",
        "P9_fly3",
        "Larva2_x2",
        # A Janelia line name keeps its digits (Tommy's review).
        "R57C10_2",
        "R57C10-08",
        "4_MDN",
    ]


_USERS = {
    "users": [
        {
            "initials": "MD",
            "name": "Matthias",
            "transfer_directory": "/nas/MD/BallPushing",
            "plugins": {"twophoton": {"source": "/share/MD"}},
        }
    ],
    "active": "",
    "discovered": ["MA"],
    "user_options": {"twophoton": {"source": "Your 2P data on the share"}},
}


def test_users_are_picked_and_added_from_the_record_tab(static_server, browser):
    page = browser.new_page()
    calls = []
    state = {"users": json.loads(json.dumps(_USERS))}

    def json_route(builder):
        def handle(route):
            calls.append((route.request.method, route.request.url.split("/api/")[1]))
            body = builder(route)
            route.fulfill(
                status=200, content_type="application/json", body=json.dumps(body)
            )

        return handle

    def select(route):
        active = json.loads(route.request.post_data)["initials"]
        state["users"]["active"] = active
        own = {u["initials"]: u["transfer_directory"] for u in state["users"]["users"]}
        settings = {"user": active, "transfer_directory": own.get(active, "")}
        return {**state["users"], "settings": settings}

    def add(route):
        new = json.loads(route.request.post_data)
        state["users"]["users"].append({**new, "name": new["name"]})
        state["users"]["discovered"] = []
        state["users"]["active"] = new["initials"]
        return {**state["users"], "settings": {"user": new["initials"]}}

    page.route("**/api/**", json_route(lambda r: {}))
    page.route("**/api/system", json_route(lambda r: _system_payload(ready=True)))
    page.route("**/api/state", json_route(lambda r: _state_payload(ready=True)))
    page.route(
        "**/api/users",
        json_route(lambda r: add(r) if r.request.method == "POST" else state["users"]),
    )
    page.route("**/api/users/select", json_route(select))
    page.route(
        "**/api/users/suggest*",
        json_route(
            lambda r: {
                "transfer_directory": "/nas/MA",
                "transfer_status": "ok",
                "plugins": {
                    "twophoton": {"source": {"path": "/share/MA", "status": "ok"}}
                },
            }
        ),
    )
    page.route("**/api/paths/status*", json_route(lambda r: {"status": "ok"}))
    page.route(
        "**/api/ready*",
        json_route(
            lambda r: {
                "checks": [
                    {"status": "ok", "label": "Cameras", "detail": "1 open"},
                    {
                        "status": "warn",
                        "label": "twophoton",
                        "detail": "ThorSync stops after 320 s",
                    },
                ]
            }
        ),
    )
    page.add_init_script(_WS_STUB)
    try:
        page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")
        page.wait_for_function(
            "() => document.querySelectorAll('#user-select option').length > 2"
        )
        labels = page.eval_on_selector_all(
            "#user-select option", "els => els.map(e => e.textContent)"
        )
        assert labels == [
            "Choose who you are\N{HORIZONTAL ELLIPSIS}",
            "MD \N{EM DASH} Matthias",
            "MA (on the NAS \N{EM DASH} set up\N{HORIZONTAL ELLIPSIS})",
            "+ Add yourself\N{HORIZONTAL ELLIPSIS}",
        ]
        # The strip says what needs attention before recording.
        page.wait_for_function("() => !document.getElementById('ready-strip').hidden")
        strip = page.text_content("#ready-strip")
        assert "1 thing to check before recording" in strip
        assert "ThorSync stops after 320 s" in strip

        page.select_option("#user-select", "MD")
        page.wait_for_function(
            "() => document.getElementById('user-hint').title === '/nas/MD/BallPushing'"
        )
        assert ("POST", "users/select") in calls
        # Paths say they follow the user, and when they were changed.
        assert page.text_content("#paths-source") == "\N{EM DASH} from MD"
        assert page.eval_on_selector("#paths-reset", "e => e.hidden")
        page.evaluate(
            """() => window.__pushWs({type: 'settings', user: 'MD',
                transfer_directory: '/elsewhere', relative_directory: 'a/b/001'})"""
        )
        page.wait_for_function(
            "() => document.getElementById('paths-source').textContent"
            ".includes('changed for this session')"
        )
        assert not page.eval_on_selector("#paths-reset", "e => e.hidden")
        page.evaluate("() => document.getElementById('paths-reset').click()")
        page.wait_for_function(
            "() => document.getElementById('paths-source').textContent"
            ".includes('from MD')"
        )

        # A NAS folder not set up yet opens the dialog with its folders guessed.
        page.evaluate(
            "() => { document.getElementById('record-fields').disabled = false; }"
        )
        page.select_option("#user-select", "__new__:MA")
        page.wait_for_function(
            "() => document.getElementById('user-transfer').value === '/nas/MA'"
        )
        assert page.input_value("#user-initials") == "MA"
        assert page.input_value("#user-twophoton-source") == "/share/MA"
        page.wait_for_function(
            "() => document.querySelector('[data-status-for=user-transfer]')"
            ".textContent === '\N{CHECK MARK}'"
        )
        page.fill("#user-name", "Someone")
        page.click("#user-create")
        page.wait_for_function(
            "() => document.getElementById('user-select').value === 'MA'"
        )
        assert page.eval_on_selector(
            "#user-dialog", "e => e.classList.contains('hidden')"
        )
    finally:
        page.close()


# --------------------------------------------- the page on canned server messages


def _fulfill(answer: dict, route) -> None:
    route.fulfill(json=answer)


@pytest.fixture
def stubbed(static_server, browser):
    """The whole page over canned answers for `cameras` cameras: the server's
    messages come from the test, `_push(page, type, **fields)`.
    """
    pages = []

    def open_page(cameras: int = 2) -> Page:
        page = browser.new_page()
        pages.append(page)
        page.clock.install()
        system = _system_payload(ready=True)
        first = system["cameras"][0]
        system["cameras"] = [
            {**first, "index": i, "serial": f"S{i}", "name": f"cam{i}"}
            for i in range(cameras)
        ]
        for url, answer in (
            ("**/api/**", {}),
            ("**/api/system", system),
            ("**/api/state", _state_payload(ready=True)),
        ):
            page.route(url, functools.partial(_fulfill, answer))
        page.add_init_script(_WS_STUB)
        page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")
        page.wait_for_function(
            "(n) => document.querySelectorAll('#grid .tile').length === n", arg=cameras
        )
        page.wait_for_function("() => window.__wsSockets?.at(-1)?.onmessage")
        return page

    yield open_page
    for page in pages:
        page.close()


def _push(page: Page, kind: str, **fields) -> None:
    page.evaluate("(m) => window.__pushWs(m)", {"type": kind, **fields})


def _take(*cameras: dict, **fields) -> dict:
    """The telemetry of a running take; `cameras` are changes to a healthy one."""
    healthy = {"fps": 50.0, "frames": 500, "dropped": 0, "missed": 0}
    return {
        **_state_payload(ready=True),
        "state": "recording",
        "recording_id": 1,
        "take_began": 1000.0,
        "remaining_ms": 3_600_000,
        "disk_free_bytes": 201_000_000_000,
        "cameras": [
            {"name": f"cam{i}", "serial": f"S{i}", "writer_failed": False}
            | healthy
            | camera
            for i, camera in enumerate(cameras)
        ],
        **fields,
    }


def _stalled(page: Page) -> list[bool]:
    return page.eval_on_selector_all(
        "#grid .tile", "els => els.map(e => e.classList.contains('stalled'))"
    )


def test_a_camera_that_stops_during_a_take_is_marked_on_its_tile(stubbed):
    page = stubbed()
    silent = {"fps": 0}
    _push(page, "telemetry", **_take({}, {**silent, "missed": 3, "dropped": 5}))
    assert _stalled(page) == [False, True]
    assert page.locator(".tile-stall").nth(1).is_visible()
    assert page.text_content(".tile:nth-child(2) .tile-dropped") == (
        "5 dropped (3 missed)"
    )
    _push(page, "telemetry", **_take({}, {}))
    assert _stalled(page) == [False, False]
    # Not before its second frame, which gives the first rate, nor in the preview.
    for frames in (0, 1):
        _push(page, "telemetry", **_take({}, {**silent, "frames": frames}))
        assert _stalled(page) == [False, False]
    _push(page, "telemetry", **_take({}, silent, state="preview"))
    assert _stalled(page) == [False, False]
    # An external trigger, or a plugin's source, may pause: all cameras at once.
    external = {"fps": 50.0, "duration_s": 20.0, "trigger_source": "external"}
    _push(page, "telemetry", **_take(silent, silent, settings=external))
    assert _stalled(page) == [False, False]
    _push(page, "telemetry", **_take({}, silent, settings=external))
    assert _stalled(page) == [False, True]
    _push(page, "telemetry", **_take(silent, silent))
    assert _stalled(page) == [True, True]


def test_the_take_bar_says_how_long_the_disk_lasts(stubbed):
    page = stubbed()
    _push(page, "telemetry", **_take({}, {}))
    assert page.text_content("#take-disk") == "disk: 201 GB free"
    page.clock.fast_forward(60_000)
    # 2 GB a minute, 198 GB of it to use: longer than the hour left.
    left = _take({}, {}, disk_free_bytes=199_000_000_000, remaining_ms=3_540_000)
    _push(page, "telemetry", **left)
    assert page.text_content("#take-disk") == "disk: 99 min left"
    assert not page.locator("#take-disk.bad").count()
    page.clock.fast_forward(60_000)
    left = _take({}, {}, disk_free_bytes=101_000_000_000, remaining_ms=3_480_000)
    _push(page, "telemetry", **left)
    assert page.text_content("#take-disk") == "disk: 2 min left"
    assert page.locator("#take-disk.bad").count()


def test_a_full_disk_stays_on_the_take_bar(stubbed):
    page = stubbed()
    _push(page, "telemetry", **_take({}, {}, disk_free_bytes=0))
    assert page.text_content("#take-disk") == "disk: 0 B free"
    assert page.locator("#take-disk.bad").is_visible()
    # A folder that does not answer is not a full disk.
    _push(page, "telemetry", **_take({}, {}, disk_free_bytes=None))
    assert page.text_content("#take-disk") == ""


def test_the_take_bar_does_not_count_on_without_the_server(stubbed):
    page = stubbed()
    _push(page, "telemetry", **_take({}, {}))
    assert page.text_content("#take-state") == "REC"
    page.evaluate("() => window.__wsSockets.at(-1).onclose()")
    assert page.text_content("#take-state") == "Not connected"
    assert page.text_content("#take-time") == ""
    assert "not connected" in page.title()


def test_the_pages_own_remarks_are_not_the_takes_trouble(stubbed):
    page = stubbed()
    _push(page, "telemetry", **_take({}, {}))
    _click(page, "[data-tab=view]")
    page.keyboard.press("r")  # refused during a take, and the page says so
    page.wait_for_function(
        "() => document.getElementById('events').textContent.includes('locked')"
    )
    page.clock.run_for(300)  # the bar draws itself four times a second
    assert page.text_content("#take-note") == ""
    assert not page.title().startswith("\N{WARNING SIGN}")
    missed = "Camera cam0 missed 2"
    _push(page, "event", id=1, time=1001.0, level="warning", message=missed)
    assert page.text_content("#take-note") == missed


@pytest.mark.parametrize(
    ("change", "state", "says"),
    [
        ({}, "Saved", "500 frames each, all aligned"),
        ({"start_checked": False}, "Saved", "alignment at the start not checked"),
        (
            {"aborted": True, "in_sync": False, "warnings": ["cam0's writer failed"]},
            "Aborted",
            "cam0's writer failed",
        ),
        (
            {
                "aborted": True,
                "in_sync": False,
                "warnings": ["cam0 recorded no frame"],
                "frames": {"cam0": 0, "cam1": 0},
            },
            "Aborted",
            "0 frames each",
        ),
    ],
    ids=["saved", "unlike-cameras", "aborted-with-a-failure", "given-up"],
)
def test_the_take_bar_says_how_a_take_ended(stubbed, change, state, says):
    page = stubbed()
    ended = {
        "save_dir": "/data/261226_test/Fly1/001",
        "aborted": False,
        "in_sync": True,
        "start_checked": True,
        "warnings": [],
        "frames": {"cam0": 500, "cam1": 500},
    }
    _push(page, "state", **_take({}, {}, state="preview", last_take=ended | change))
    assert page.text_content("#take-state") == state
    assert page.text_content("#take-note").endswith(says)
    failed = change.get("warnings") and "frames" not in change
    assert page.locator("#take-bar.bad").count() == bool(failed)


def test_the_worst_message_of_a_take_stays_until_the_next(stubbed):
    page = stubbed()

    def status() -> str:
        return page.text_content("#record-status")

    def event(i, time, level, message):
        _push(page, "event", id=i, time=time, level=level, message=message)

    ended = {
        "save_dir": "/data/261226_test/Fly1/001",
        "aborted": False,
        "in_sync": False,
        "start_checked": True,
        "warnings": ["Camera cam1 recorded no frame", "Camera cam0 missed 2"],
        "frames": {"cam0": 500, "cam1": 0},
    }
    _push(page, "telemetry", **_take({}, {}))
    event(1, 1001.0, "error", "Camera cam1 stopped")
    event(2, 1002.0, "warning", "Camera cam0 missed 2")
    assert page.text_content("#take-note") == "Camera cam1 stopped"
    assert page.title().startswith("\N{WARNING SIGN} 1:00:00 left")
    _push(page, "state", **_take({}, {}, state="preview", last_take=ended))
    event(3, 1003.0, "info", "Recording finished")
    assert status() == "Camera cam1 stopped"
    assert page.text_content("#take-state") == "Check this take"
    note = page.text_content("#take-note")
    assert "261226_test/Fly1/001" in note and "0 to 500 frames" in note
    assert "recorded no frame (and 1 more" in note
    assert page.title() == "octacam"
    # A clean take after it: nothing of the last one is left.
    _push(page, "telemetry", **_take({}, {}, take_began=2000.0, recording_id=2))
    assert page.text_content("#take-note") == ""
    clean = {**ended, "in_sync": True, "warnings": []}
    _push(page, "state", **_take(state="preview", take_began=2000.0, last_take=clean))
    event(4, 2003.0, "info", "Recording finished")
    assert status() == "Recording finished"
    assert page.text_content("#take-note").endswith("all aligned")


def test_events_replayed_on_a_reconnect_are_shown_once(stubbed):
    page = stubbed()
    for i in (1, 2, 1, 2, 3):
        _push(page, "event", id=i, time=1.0, level="info", message=f"event {i}")
    shown = page.eval_on_selector_all(
        "#events .event span", "els => els.map(e => e.textContent)"
    )
    assert shown == ["event 1", "event 2", "event 3"]


# --------------------------------------------------- the page on a real server


@pytest.fixture
def live(tmp_path):
    """`live(**kwargs)` serves the real app on fake cameras, as `octacam gui` does,
    and returns its `url`, `controller`, `app`, `config_dir` and `stop()`.
    """
    import uvicorn

    from octacam.cameras import CameraSystem
    from octacam.config import RecordingSettings, load_config_dir
    from octacam.controller import RecordingController
    from octacam.plugins.base import PluginManager
    from octacam.web.app import create_app

    running = []

    def serve(
        serials=("FAKE-0", "FAKE-1"), *, config="", port=0, plugins=(), **settings
    ):
        config_dir = tmp_path / "-".join(serials)
        config_dir.mkdir(exist_ok=True)
        if not (config_dir / "octacam_config.toml").exists():
            names = "".join(
                f'[[cameras]]\nserial_number = "{s}"\nname = "{s}-name"\n'
                for s in serials
            )
            (config_dir / "octacam_config.toml").write_text(
                f'backend = "fake"\n{config}\n{names}'
            )
        config = load_config_dir(config_dir)
        system = CameraSystem.for_config(config, config_dir)
        values = {"fps": 50.0, "duration_s": 60.0, "save_dir": str(tmp_path / "001")}
        controller = RecordingController(
            system,
            RecordingSettings(**{**values, **settings}),
            PluginManager(list(plugins)),
            config_dir=config_dir,
        )
        controller.start_preview()
        app = create_app(controller, config)
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                port=port,
                log_level="warning",
                ws="websockets-sansio",
                timeout_graceful_shutdown=2,
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        wait_until(lambda: server.started, timeout=10)
        port = server.servers[0].sockets[0].getsockname()[1]

        def stop():
            if server.should_exit:
                return
            server.should_exit = True
            thread.join(10)
            controller.close()

        rig = types.SimpleNamespace(
            url=f"http://127.0.0.1:{port}",
            port=port,
            controller=controller,
            app=app,
            config_dir=config_dir,
            save_dir=Path(controller.get_settings().save_dir),
            stop=stop,
        )
        running.append(rig)
        return rig

    yield serve
    for rig in running:
        rig.stop()


def _open(browser, rig) -> Page:
    """The rig's page, connected, with its tiles."""
    page = browser.new_page()
    page.goto(f"{rig.url}/", wait_until="domcontentloaded")
    page.wait_for_selector("#conn-state.online")
    page.wait_for_selector("#grid .tile")
    return page


def _shown_rotation(page: Page, index: int = 0) -> str:
    return page.evaluate(
        "(i) => document.querySelectorAll('#grid canvas')[i].style.transform"
        ".match(/rotate\\((-?\\d+)deg/)[1]",
        index,
    )


def _wait_for_rotation(page: Page, deg: int) -> None:
    page.wait_for_function(
        "(deg) => document.querySelector('#grid canvas').style.transform"
        ".includes(`rotate(${deg}deg)`)",
        arg=deg,
    )


def _click(page: Page, selector: str) -> None:
    """Click a control in a tab that need not be the open one."""
    page.eval_on_selector(selector, "e => e.click()")


def test_a_rotation_is_the_servers_in_every_browser_and_is_said_to_be_unsaved(
    live, browser
):
    """Recordings bake in the server's rotation: every page must show that one."""
    rig = live()
    one, two = _open(browser, rig), _open(browser, rig)
    assert one.eval_on_selector("#unsaved-note", "e => e.offsetParent === null")

    _click(one, "#rotate-cw")
    _wait_for_rotation(two, 90)  # the other browser
    assert "FAKE-0-name" in one.text_content("#unsaved-note")
    one.reload()
    one.wait_for_selector("#grid .tile")
    _wait_for_rotation(one, 90)  # and this one, after a reload
    assert rig.controller.camera_system.cameras[0].display_transform.rotation_deg == 90

    # Reset goes back to the config's, which a save makes this one.
    one.click("#save-config-btn")
    one.click("#save-confirm")
    for page in (one, two):
        page.wait_for_selector("#unsaved-note", state="hidden")
    _click(two, "#rotate-cw")
    _wait_for_rotation(one, 180)
    _click(two, "#view-reset")
    _wait_for_rotation(one, 90)
    for page in (one, two):
        page.close()


def test_a_rotation_during_a_take_is_refused_on_screen_too(live, browser):
    """The running video cannot have it, and the page must not show it, nor carry
    it on screen only into the next take.
    """
    rig = live()
    page = _open(browser, rig)
    page.click("#record-button")
    page.wait_for_function(
        "() => document.getElementById('record-button').textContent"
        " === 'Stop recording'"
    )
    _click(page, "[data-tab=view]")
    assert page.is_disabled("#rotate-cw")
    assert page.is_visible("#view-locked")
    page.keyboard.press("r")  # the shortcut does not go through the button
    page.wait_for_function(
        "() => document.getElementById('events').textContent"
        ".includes('part of its video')"
    )
    assert _shown_rotation(page) == "0"

    rig.controller.stop_recording()
    page.wait_for_function("() => !document.getElementById('rotate-cw').disabled")
    page.keyboard.press("r")
    _wait_for_rotation(page, 90)
    wait_until(
        lambda: (
            rig.controller.camera_system.cameras[0].display_transform.rotation_deg == 90
        )
    )
    page.close()


def test_a_refused_rotation_goes_back_to_the_servers(live, browser, monkeypatch):
    # A take another browser just started: this page does not know yet.
    rig = live()
    page = _open(browser, rig)

    def refuse(*args):
        raise RuntimeError("Camera transforms are locked while recording")

    monkeypatch.setattr(rig.controller, "set_camera_transform", refuse)
    _click(page, "#rotate-cw")
    page.wait_for_function(
        "() => document.getElementById('events').textContent.includes('are locked')"
    )
    _wait_for_rotation(page, 0)
    page.close()


def test_a_page_left_open_reloads_for_another_octacam_run(live, browser):
    """Its camera names, layout and light program are the old run's: a Save or an
    edit would put them into the new run's config.
    """
    first = live()
    page = _open(browser, first)
    dialogs = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))
    page.click("#record-button")  # so that leaving the page would ask
    page.wait_for_function(
        "() => document.getElementById('record-button').textContent"
        " === 'Stop recording'"
    )
    first.stop()
    page.wait_for_selector("#banner:not(.hidden)")

    second = live(("FAKE-1",), port=first.port)
    page.wait_for_function(
        """() => [...document.querySelectorAll('#grid .tile-name')]
            .map((e) => e.textContent).join() === 'FAKE-1-name'""",
        timeout=15000,
    )
    assert page.get_attribute("#version", "title") == str(second.config_dir)
    assert dialogs == []
    page.close()


def _light_mode(page: Page, channel: int = 1) -> str:
    return page.eval_on_selector_all(
        ".tb-light-mode", "(els, i) => els[i].value", channel - 1
    )


def _set_light_mode(page: Page, mode: str, channel: int = 1) -> None:
    page.locator(".tb-light-mode").nth(channel - 1).select_option(mode)


def _wait_for_light_mode(page: Page, mode: str, channel: int = 1) -> None:
    page.wait_for_function(
        "([i, mode]) => document.querySelectorAll('.tb-light-mode')[i].value === mode",
        arg=[channel - 1, mode],
    )


def test_every_browser_shows_and_records_the_servers_light_program(live, browser):
    """An edit in one page shows in the other; opening or redrawing a page edits
    nothing; and a take arms that program whichever page starts it.
    """
    from test_triggerbox_plugin import _arms, _last_arm, _plugin_with_fake

    plugin, link = _plugin_with_fake(
        lights=[{"channel": 1, "mode": "strobe", "duty_percent": 30}]
    )
    rig = live(plugins=[plugin])
    one, two = _open(browser, rig), _open(browser, rig)
    for page in (one, two):
        _click(page, "[data-tab=triggerbox]")  # a redraw
    _set_light_mode(one, "off")
    _wait_for_light_mode(two, "off")

    # Two redraws in the page that did not make the edit, then another edit there.
    two.set_viewport_size({"width": 900, "height": 700})
    _click(two, "[data-tab=record]")
    _click(two, "[data-tab=triggerbox]")
    _set_light_mode(two, "continuous", channel=2)
    _wait_for_light_mode(one, "continuous", channel=2)
    assert _light_mode(one) == _light_mode(two) == "off"
    assert plugin.status()["spec_rev"] == 2

    # Started within the edit's debounce, from the page that made it.
    _set_light_mode(one, "continuous", channel=3)
    _click(one, "#record-button")
    wait_until(lambda: _arms(link), timeout=10)
    armed = {channel for channel, *_ in _last_arm(link)["lights"]}
    assert len(armed) == 2 and _light_mode(two) == "off"
    assert [lt["mode"] for lt in plugin.status()["lights"]] == [
        "off",
        "continuous",
        "continuous",
    ]
    for page in (one, two):
        page.close()


def test_a_light_edit_the_server_does_not_take_is_undone_and_holds_the_start(
    live, browser, monkeypatch
):
    from test_triggerbox_plugin import _plugin_with_fake

    plugin, _link = _plugin_with_fake(lights=[{"channel": 1, "mode": "off"}])
    rig = live(plugins=[plugin])
    page = _open(browser, rig)
    page.route("**/api/triggerbox/spec", lambda route: route.fulfill(status=500))
    _click(page, "[data-tab=triggerbox]")
    _set_light_mode(page, "continuous")
    _click(page, "#record-button")
    _wait_for_light_mode(page, "off")
    page.wait_for_function(
        "() => document.getElementById('events').textContent.includes('Start cancel')"
    )
    assert rig.controller.state == "preview"
    page.close()


def test_typing_a_light_value_is_not_interrupted_by_another_browsers_edit(
    live, browser
):
    from test_triggerbox_plugin import _plugin_with_fake

    plugin, _link = _plugin_with_fake(
        lights=[{"channel": 1, "mode": "strobe", "duty_percent": 30}]
    )
    rig = live(plugins=[plugin])
    page = _open(browser, rig)
    _click(page, "[data-tab=triggerbox]")
    page.focus(".tb-l-duty")
    spec = {**plugin.status(), "fps": 50}
    plugin.set_spec({**spec, "lights": [{"channel": 1, "mode": "continuous"}]})
    page.wait_for_timeout(300)
    assert page.evaluate("() => document.activeElement.className") == "tb-l-duty"
    page.evaluate("() => document.activeElement.blur()")
    _wait_for_light_mode(page, "continuous")
    page.close()


def test_a_take_started_from_a_light_field_arms_what_the_server_holds(live, browser):
    from test_triggerbox_plugin import _arms, _last_arm, _plugin_with_fake

    plugin, link = _plugin_with_fake(
        lights=[
            {"channel": 1, "mode": "strobe", "duty_percent": 30},
            {"channel": 2, "mode": "strobe", "duty_percent": 30},
        ]
    )
    rig = live(plugins=[plugin])
    page = _open(browser, rig)
    _click(page, "[data-tab=triggerbox]")
    page.focus(".tb-l-duty")
    status = plugin.status()
    off = [status["lights"][0], {**status["lights"][1], "mode": "off"}]
    plugin.set_spec({**status, "fps": 50, "lights": off})  # another browser's edit
    page.wait_for_timeout(300)
    assert _light_mode(page, 2) == "strobe"  # held back while the field is in use
    page.keyboard.press("Control+Enter")
    wait_until(lambda: _arms(link), timeout=10)
    assert len(_last_arm(link)["lights"]) == 1
    assert _light_mode(page, 2) == "off"
    page.close()


def test_a_light_edit_does_not_undo_another_browsers(live, browser):
    from test_triggerbox_plugin import _plugin_with_fake

    plugin, _link = _plugin_with_fake(
        lights=[
            {"channel": 1, "mode": "strobe", "duty_percent": 30},
            {"channel": 2, "mode": "strobe", "duty_percent": 30},
        ]
    )
    rig = live(plugins=[plugin])
    page = _open(browser, rig)
    _click(page, "[data-tab=triggerbox]")
    page.focus(".tb-l-duty")
    status = plugin.status()
    off = [status["lights"][0], {**status["lights"][1], "mode": "off"}]
    plugin.set_spec({**status, "lights": off})
    page.wait_for_timeout(300)
    page.locator(".tb-l-duty").first.fill("35")
    page.keyboard.press("Enter")
    page.wait_for_function(
        "() => document.getElementById('events').textContent"
        ".includes('Another browser')"
    )
    _wait_for_light_mode(page, "off", channel=2)
    # Made again, on what the other browser set, it is taken; and so is the next one.
    for duty in (35.0, 40.0):
        page.locator(".tb-l-duty").first.fill(str(duty))
        page.keyboard.press("Enter")
        wait_until(
            lambda duty=duty: plugin.status()["lights"][0]["duty_percent"] == duty
        )
    assert plugin.status()["lights"][1]["mode"] == "off"
    page.close()


def test_holding_the_record_shortcut_starts_one_take(live, browser):
    rig = live()
    page = _open(browser, rig)
    page.keyboard.down("Control")
    page.keyboard.down("Enter")
    wait_until(lambda: rig.controller.state == "recording", timeout=10)
    for _ in range(10):
        page.keyboard.down("Enter")  # the system repeats a held key
        page.wait_for_timeout(30)
    assert rig.controller.state == "recording"
    page.keyboard.up("Enter")
    page.keyboard.up("Control")
    page.close()


def test_a_field_with_the_focus_shows_what_another_browser_set(live, browser):
    rig = live()
    page = _open(browser, rig)
    page.locator("#fps").fill("60")
    page.keyboard.press("Enter")  # commits, and keeps the focus
    wait_until(lambda: rig.controller.get_settings().fps == 60)
    settings = f"{rig.url}/api/settings"
    page.request.put(settings, data={"fps": 20.0})  # another browser
    page.wait_for_function("() => document.getElementById('fps').value === '20'")
    assert page.evaluate("() => document.activeElement.id") == "fps"
    # But not over an edit that is being typed.
    page.keyboard.type("5")
    page.request.put(settings, data={"fps": 30.0})
    page.wait_for_timeout(300)
    assert "5" in page.input_value("#fps")
    page.close()


def test_a_take_can_be_aborted_before_its_start_is_answered(live, browser):
    rig = live()
    page = _open(browser, rig)
    held = []
    page.route("**/api/recording/start", lambda route: held.append(route))
    page.click("#record-button")
    wait_until(lambda: page.wait_for_timeout(50) or held)
    assert page.is_disabled("#record-button")  # one start at a time
    rig.controller.start_recording()  # what the held request does, without its answer
    page.wait_for_function(
        "() => ['Abort recording', 'Stop recording'].includes("
        "document.getElementById('record-button').textContent)"
    )
    assert page.is_enabled("#record-button")
    page.click("#record-button")
    wait_until(lambda: rig.controller.state == "preview", timeout=15)
    page.close()


def test_a_start_waits_for_a_second_rotation(live, browser):
    """It is sent once the first one is answered."""
    rig = live()
    page = _open(browser, rig)

    def slowly(route):
        page.wait_for_timeout(200)
        route.continue_()

    page.route("**/api/cameras/*/transform", slowly)
    _click(page, "[data-tab=view]")
    _click(page, "#rotate-cw")
    _click(page, "#rotate-cw")
    _click(page, "#record-button")
    camera = rig.controller.camera_system.cameras[0]
    wait_until(
        lambda: page.wait_for_timeout(50) or rig.controller.recording_active, timeout=15
    )
    assert camera.display_transform.rotation_deg == 180
    page.close()


def test_a_readiness_check_that_hangs_holds_one_connection_of_the_page(live, browser):
    """The browser opens six connections to the server: checks that never answer
    must leave the ones that Stop needs.
    """
    rig = live()
    page = _open(browser, rig)
    held = []
    page.route("**/api/ready*", lambda route: held.append(route))
    for _ in range(10):
        page.evaluate("() => document.querySelector('.ready-refresh').click()")
    page.wait_for_timeout(300)
    assert len(held) == 1
    # Given up after a few seconds; then what was asked meanwhile, once.
    wait_until(lambda: page.wait_for_timeout(100) or len(held) == 2, timeout=10)
    page.close()


def test_the_ready_strip_follows_the_folder_and_leaves_during_a_take(
    live, browser, tmp_path
):
    rig = live()
    page = _open(browser, rig)
    page.wait_for_selector("#ready-strip:not([hidden])")
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    page.evaluate(
        "(dir) => fetch('/api/settings', {method: 'PUT',"
        " headers: {'Content-Type': 'application/json'},"
        " body: JSON.stringify({record_directory: dir})})",
        str(locked / "x"),
    )
    page.wait_for_function(
        "() => document.getElementById('ready-strip').textContent"
        ".includes('cannot be created or written')"
    )
    # Its details open from the keyboard, and stay focused.
    page.focus(".ready-summary")
    page.keyboard.press("Enter")
    page.wait_for_function(
        "() => document.activeElement.getAttribute('aria-expanded') === 'true'"
    )
    page.evaluate(
        "(dir) => fetch('/api/settings', {method: 'PUT',"
        " headers: {'Content-Type': 'application/json'},"
        " body: JSON.stringify({record_directory: dir})})",
        str(tmp_path / "ok"),
    )
    page.wait_for_function(
        "() => !document.getElementById('ready-strip').className.includes('--error')"
    )
    _click(page, "#record-button")
    page.wait_for_selector("#ready-strip", state="hidden")
    wait_until(lambda: rig.controller.state == "recording", timeout=10)
    rig.controller.stop_recording()
    page.wait_for_selector("#ready-strip:not([hidden])")
    page.close()


def test_a_take_is_readable_and_stopped_from_any_tab(live, browser):
    rig = live()
    page = _open(browser, rig)
    _click(page, "[data-tab=camera]")
    assert not page.is_visible("#take-bar")
    page.keyboard.press("Control+Enter")
    page.wait_for_function(
        "() => document.getElementById('take-time').textContent.endsWith(' left')"
    )
    page.wait_for_function("() => /^0:\\d\\d:\\d\\d left/.test(document.title)")
    assert page.text_content("#take-state") == "REC"
    assert page.text_content("#take-live") == "Recording"
    page.click("#take-stop")
    page.wait_for_function(
        "() => document.getElementById('take-state').textContent === 'Saved'"
    )
    note = page.text_content("#take-note")
    (frames,) = set(rig.controller.snapshot()["last_take"]["frames"].values())
    assert note == f"\N{HORIZONTAL ELLIPSIS}/{'/'.join(rig.save_dir.parts[-3:])}: " + (
        f"2 cameras, {frames} frames each, all aligned"
    )
    assert not page.is_visible("#take-stop") and page.title() == "octacam"
    page.reload()
    page.wait_for_selector("#conn-state.online")
    assert page.text_content("#take-note") == note
    page.close()


def test_a_blank_number_goes_back_to_the_value_in_force(live, browser):
    rig = live(fps=30.0, duration_s=90.0)
    page = _open(browser, rig)
    page.select_option("#duration-unit", "60")
    for field, shown in (("#fps", "30"), ("#duration-value", "1.5")):
        page.fill(field, "")
        page.press(field, "Tab")
        page.wait_for_function(
            "([id, v]) => document.querySelector(id).value === v", arg=[field, shown]
        )
    page.fill("#fps", "0.05")  # a slow time-lapse is a value like any other
    page.press("#fps", "Tab")
    wait_until(lambda: rig.controller.get_settings().fps == 0.05)
    assert rig.controller.get_settings().duration_s == 90.0
    page.close()


def test_a_late_answer_does_not_overwrite_the_next_edit(live, browser):
    rig = live(fps=30.0)
    page = _open(browser, rig)
    held = []
    page.route("**/api/settings", held.append)
    page.fill("#fps", "40")
    with page.expect_request("**/api/settings"):
        page.press("#fps", "Enter")
    page.fill("#fps", "50")  # typed before the server answered
    with page.expect_response("**/api/settings") as answer:
        held[0].continue_()
    assert answer.value.json()["fps"] == 40.0
    page.wait_for_timeout(50)
    assert page.input_value("#fps") == "50"
    page.unroute("**/api/settings")
    page.press("#fps", "Tab")
    wait_until(lambda: rig.controller.get_settings().fps == 50.0)
    page.close()


def test_camera_settings_follow_the_lock_of_a_take(live, browser):
    rig = live()
    page = _open(browser, rig)
    _click(page, "[data-tab=camera]")
    page.wait_for_selector(".cam-feat")
    exposure = "[data-feature=ExposureTime] input"
    assert page.is_enabled(exposure)
    # Its name labels it, for a screen reader and for a click.
    assert page.get_by_label(page.text_content("[data-feature=ExposureTime] label"))
    page.focus(exposure)
    page.keyboard.press("Control+Enter")
    page.wait_for_selector(f"{exposure}:disabled")
    page.focus("#cam-filter")
    rig.controller.stop_recording()
    page.wait_for_selector(f"{exposure}:enabled")
    assert page.evaluate("() => document.activeElement.id") == "cam-filter"

    page.wait_for_selector("#record-button.start:enabled", state="attached")
    page.keyboard.press("Control+Enter")
    page.wait_for_selector(f"{exposure}:disabled")
    page.click("#grid .tile:nth-child(2) .tile-title")  # drawn during the take
    page.wait_for_selector(f"{exposure}:disabled")
    page.click("#take-stop")
    page.wait_for_selector(f"{exposure}:enabled")
    page.close()


def test_ctrl_enter_commits_the_field_and_starts_with_its_value(live, browser):
    rig = live(duration_s=60.0)
    page = _open(browser, rig)

    def late(route):
        time.sleep(0.3)  # the start would overtake it
        route.continue_()

    page.route("**/api/settings", late)
    page.fill("#duration-value", "45")
    page.keyboard.press("5")  # typed: a tab's shortcut elsewhere
    page.keyboard.press("Control+Enter")
    wait_until(lambda: page.wait_for_timeout(50) or rig.controller.recording_active)
    assert rig.controller.get_settings().duration_s == 455.0
    page.click("#take-stop")
    page.wait_for_selector("#record-button.start:enabled")

    # A change that is refused holds the start.
    page.unroute("**/api/settings")
    page.route("**/api/settings", lambda route: route.fulfill(status=500))
    page.fill("#duration-value", "30")
    page.keyboard.press("Control+Enter")
    page.wait_for_function(
        "() => document.getElementById('events').textContent.includes('Start cancel')"
    )
    assert not rig.controller.recording_active
    page.close()


def test_shortcuts_work_from_a_checkbox_but_not_from_a_tiles_name(live, browser):
    rig = live()
    page = _open(browser, rig)
    page.dblclick("#grid .tile-name")
    page.wait_for_selector(".tile-name-edit")
    page.keyboard.press("Control+Enter")  # Enter is the name's
    page.wait_for_timeout(300)
    assert rig.controller.state == "preview"
    page.click("[data-tab=view]")
    page.focus("#display-cross")
    page.keyboard.press("1")
    assert "active" in page.get_attribute("[data-tab=record]", "class")
    page.close()


def test_a_hidden_tab_asks_for_no_frames(stubbed):
    page = stubbed()
    page.evaluate(
        """() => {
          window.__sent = [];
          WebSocket.prototype.send = (text) => window.__sent.push(JSON.parse(text));
          window.__hide = (hidden) => {
            Object.defineProperty(
              document, 'hidden', {value: hidden, configurable: true});
            document.dispatchEvent(new Event('visibilitychange'));
          };
        }"""
    )

    def wanted(hidden: bool) -> list[bool]:
        page.evaluate("(hidden) => window.__hide(hidden)", hidden)
        sent = page.evaluate("() => window.__sent.at(-1)")
        assert sent["type"] == "view"
        return [view["want"] for view in sent["cameras"].values()]

    assert wanted(True) == [False, False]
    assert wanted(False) == [True, True]


def test_escape_closes_only_the_top_dialog(page):
    page.evaluate(
        """async () => {
          const { el, Modal } = await import('/js/util.js');
          window.modals = ['lower', 'upper'].map((id) => {
            const overlay = el('div', 'modal hidden');
            overlay.id = id;
            const card = el('div', 'modal-card');
            card.append(el('button', null, id));
            overlay.append(card);
            document.body.append(overlay);
            const modal = new Modal(overlay);
            modal.open();
            return modal;
          });
        }"""
    )
    shown = "() => window.modals.map((m) => m.isOpen)"
    page.keyboard.press("Escape")
    assert page.evaluate(shown) == [True, False]
    page.keyboard.press("Escape")
    assert page.evaluate(shown) == [False, False]
