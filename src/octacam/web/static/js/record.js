// Record tab: settings inputs, start/stop button state machine, status line.

import {
  api,
  clamp,
  clampInput,
  el,
  formatBytes,
  formatHMS,
  request,
  settingsSaved,
  store,
} from "./util.js";

const BUSY_STATES = new Set(["waiting", "recording", "finishing"]);
const RANK = { error: 0, warning: 1, info: 2 };

// Each collapsible section's open state, per browser: `${SECTION_KEY}<name>`.
const SECTION_KEY = "octacam.record.section.";

// A recording folder `<experiment>/<fly>/<take>` as its three parts, or null
// for any other depth (then the raw field is shown): each part is one folder,
// the layout the 2P processing walks (<day>/<fly>/<take>).
export function splitRecording(relative) {
  const parts = (relative || "").split("/").filter(Boolean);
  if (parts.length !== 3) return null;
  const [experiment, fly, take] = parts;
  return { experiment, fly, take };
}

// Where a take name keeps its number, as [start, end], or null: the same rule as
// config.py `increment_take_number` (a longer number is a date, one with a unit
// such as 250uM a condition).
export function takeNumber(take) {
  const patterns = [
    /^()(\d{3})(?![0-9A-Za-z])/,
    /^(.*(?<!\d))(\d{3})(?![0-9A-Za-z])/,
    /^((?:take|trial|run|rec)?[ _-]?)(\d{1,4})$/i,
  ];
  for (const pattern of patterns) {
    const match = pattern.exec(take);
    if (match) return [match[1].length, match[1].length + match[2].length];
  }
  return null;
}

// The next fly: its number +1 (Fly2 -> Fly3, else "<fly>2"), the take's number
// back to 1 at the same width (005 -> 001). The fly's number is the one right
// after "Fly", else a number standing alone between "_"/"-" (a line name keeps
// its digits: R57C10_1 -> R57C10_2), else its first: a genotype after it stays
// (Fly1_GCaMP6s -> Fly2_GCaMP6s, not Fly1_GCaMP7s).
export function nextFly({ experiment, fly, take }) {
  const bump = (text, pattern, to) =>
    text.replace(pattern, (whole, head, digits) =>
      head + String(to(Number(digits))).padStart(digits.length, "0")
    );
  const alone = /(^|[_-])(\d+)(?=$|[_-])/;
  const flyNumber = /fly\d/i.test(fly)
    ? /(fly)(\d+)/i
    : alone.test(fly)
      ? alone
      : /()(\d+)/;
  const nextFlyName = /\d/.test(fly) ? bump(fly, flyNumber, (n) => n + 1) : `${fly}2`;
  const number = takeNumber(take);
  if (!number) return { experiment, fly: nextFlyName, take };
  const [start, end] = number;
  const first = "1".padStart(end - start, "0");
  return {
    experiment,
    fly: nextFlyName,
    take: take.slice(0, start) + first + take.slice(end),
  };
}

function trimNum(v) {
  return String(Math.round(v * 1000) / 1000);
}

// How each kind of input shows a server value (one of its type) and reads an
// edit (`current`, the server's value, for a blank number).
const KINDS = {
  number: {
    accepts: (v) => typeof v === "number",
    show: (input, v) => (input.value = trimNum(v)),
    read: (input, current) => clampInput(input, current),
  },
  // Clamped and rounded, and written back: the server rejects a non-integer.
  int: {
    accepts: (v) => typeof v === "number",
    show: (input, v) => (input.value = trimNum(v)),
    read: (input, current) => {
      const v = Math.round(clampInput(input, current));
      input.value = String(v);
      return v;
    },
  },
  text: {
    accepts: (v) => typeof v === "string",
    show: (input, v) => (input.value = v),
    read: (input) => input.value,
  },
  path: {
    accepts: (v) => typeof v === "string",
    show: (input, v) => (input.value = v),
    read: (input) => input.value.trim(),
  },
  select: {
    accepts: (v) => Boolean(v),
    show: (input, v) => (input.value = v),
    read: (input) => input.value,
  },
  checkbox: {
    accepts: (v) => typeof v === "boolean",
    show: (input, v) => (input.checked = v),
    read: (input) => input.checked,
  },
};

// The plain settings: [server key, input id, kind]. A change PUTs that key.
// Duration, the two record-directory halves and the NVENC session cap are
// wired by hand below.
const FIELDS = [
  ["fps", "fps", "number"],
  ["trigger_source", "trigger-source", "select"],
  ["preview_trigger_source", "preview-trigger-source", "select"],
  ["save_method", "format", "select"],
  ["ffmpeg_params", "ffmpeg-params", "text"],
  ["nvenc_params", "nvenc-params", "text"],
  ["record_form", "record-form", "select"],
  ["save_frame_timestamps", "save-frame-timestamps", "checkbox"],
  ["writer_queue_size", "writer-queue-size", "int"],
  // The Process section: baked into each recording's config snapshot for
  // `octacam process`.
  ["transcode_ffmpeg_params", "transcode-ffmpeg-params", "text"],
  ["transfer_directory", "transfer-dir", "path"],
  ["transfer_checksum", "transfer-checksum", "checkbox"],
];

export class RecordTab {
  constructor({ formats, getPluginParams, confirmPlugins, notify, backgroundJobWarning }) {
    this.getPluginParams = getPluginParams; // () => {name: start-params slice}
    // async () => whether every plugin lets the start go ahead (its reminders).
    this.confirmPlugins = confirmPlugins;
    // A confirmation message while a background `octacam process` job is
    // still mid-step (it pauses once that step is done), else null.
    this.backgroundJobWarning = backgroundJobWarning;
    this.notify = notify;
    this.settings = null;
    this.state = "idle";
    // The countdown's end in performance.now() time (see _anchor).
    this.deadline = null;
    this.totalMs = null;
    // The recording the deadline belongs to: a new one re-anchors even if the
    // states between them were never seen (coalesced sends, a reconnect).
    this.recordingId = null;
    // Skip the bar's width transition once, so a fresh countdown never sweeps
    // backward to its start.
    this.barJump = false;
    this.lastEvent = null; // see handleEvent
    this.worstEvent = null;
    this.typing = null; // the field holding an edit not committed yet
    this.takeBegan = null; // the running or last take's start, in the events' time
    this.connected = false;
    this.pending = new Set(); // the button's requests not answered yet, by _action

    this.fields = document.getElementById("record-fields");
    document.addEventListener("input", (e) => (this.typing = e.target), true);
    for (const type of ["change", "focusout"]) {
      document.addEventListener(type, () => (this.typing = null), true);
    }
    this.durationValue = document.getElementById("duration-value");
    this.durationRow = document.getElementById("duration-row");
    this.durationSyncRow = document.getElementById("duration-sync-row");
    this.durationSyncLabel = document.getElementById("duration-sync-label");
    this.durationSync = document.getElementById("duration-sync");
    this.durationSyncWarning = document.getElementById("duration-sync-warning");
    this._durationSyncSpec = null;
    this.durationSync.addEventListener("change", () => {
      this._durationSyncSpec?.onChange?.(this.durationSync.checked);
      this._syncDurationRows();
    });
    this.durationUnit = document.getElementById("duration-unit");
    // The server composes save_dir from these two halves.
    this.recordDir = document.getElementById("record-dir");
    this.relativeDir = document.getElementById("relative-dir");
    this.relativeRow = document.getElementById("relative-row");
    this.takeName = document.getElementById("take-name");
    this.takeParts = {
      experiment: document.getElementById("take-experiment"),
      fly: document.getElementById("take-fly"),
      take: document.getElementById("take-take"),
    };
    for (const input of Object.values(this.takeParts)) {
      input.addEventListener("change", () => this._commitTakeName());
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") input.blur();
      });
    }
    document.getElementById("next-fly-btn").addEventListener("click", () => {
      const parts = splitRecording(this.settings?.relative_directory);
      if (parts) this._commitTakeName(nextFly(parts));
    });
    this.diskFree = document.getElementById("disk-free");
    this.sections = [...document.querySelectorAll("#record-advanced details[data-section]")];
    this.trigger = document.getElementById("trigger-source");
    this.format = document.getElementById("format");
    // One encoder-params box per save method (see _syncSaveMethodFields).
    this.ffmpegParamsRow = document.getElementById("ffmpeg-params-row");
    this.nvencParamsRow = document.getElementById("nvenc-params-row");
    this.nvencSessionsRow = document.getElementById("nvenc-sessions-row");
    this.nvencAuto = document.getElementById("nvenc-auto");
    this.maxNvencSessions = document.getElementById("max-nvenc-sessions");
    this.nvencDetected = document.getElementById("nvenc-detected");
    this._nvencCaps = null; // see _ensureNvencCaps
    this._nvencCapsPending = false;
    this.button = document.getElementById("record-button");
    this.writerAlert = document.getElementById("record-writer-alert");
    this.status = document.getElementById("record-status");
    this.progress = document.getElementById("record-progress");
    this.progressBar = document.getElementById("record-progress-bar");

    for (const f of formats) {
      const opt = el("option", null, f.save_method);
      opt.value = f.save_method;
      this.format.appendChild(opt);
    }

    this._fields = FIELDS.map(([key, id, kind]) => {
      const input = document.getElementById(id);
      input.addEventListener("change", () =>
        this._put({ [key]: KINDS[kind].read(input, this.settings?.[key]) }, [input])
      );
      return { key, input, kind: KINDS[kind] };
    });
    this.format.addEventListener("change", () => this._syncSaveMethodFields());

    this.durationValue.addEventListener("change", () => this._commitDuration());
    this.durationUnit.addEventListener("change", () => this._reexpressDuration());
    for (const input of [this.recordDir, this.relativeDir]) {
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          input.blur(); // triggers change
        }
      });
    }
    this.recordDir.addEventListener("change", () => this._commitRecordDir());
    this.relativeDir.addEventListener("change", () => this._commitRelativeDir());
    // Auto-detect sends null (the server probes the GPU cap); turning it off
    // commits the box as an explicit cap, seeded from the detected cap when
    // blank, never 0 (which would put every camera on the CPU).
    this.nvencAuto.addEventListener("change", () => {
      const auto = this.nvencAuto.checked;
      this.maxNvencSessions.disabled = auto;
      if (auto) {
        this._put({ max_nvenc_sessions: null }, [this.nvencAuto]);
        return;
      }
      const v =
        this.maxNvencSessions.value.trim() === ""
          ? (this._nvencCaps?.max_sessions ?? 1)
          : KINDS.int.read(this.maxNvencSessions);
      this.maxNvencSessions.value = String(v);
      this._put({ max_nvenc_sessions: v }, [this.nvencAuto, this.maxNvencSessions]);
    });
    this.maxNvencSessions.addEventListener("change", () =>
      this._put(
        {
          max_nvenc_sessions: KINDS.int.read(
            this.maxNvencSessions,
            this.settings?.max_nvenc_sessions ?? this._nvencCaps?.max_sessions
          ),
        },
        [this.maxNvencSessions]
      )
    );
    this.button.addEventListener("click", () => this._onButton());
    this._initSections();

    // Re-render between telemetry updates; this only reads `this.deadline`.
    setInterval(() => {
      if (this.state === "recording" && this.deadline != null) {
        this.renderStatus();
      }
    }, 250);
  }

  // The rows inside keep their own `hidden` state (_syncSaveMethodFields).
  _initSections() {
    // Closed by default: only what a recording needs shows at first.
    for (const section of this.sections) {
      const key = SECTION_KEY + section.dataset.section;
      section.open = store.get(key) === "1";
      section.addEventListener("toggle", () => store.set(key, section.open ? "1" : "0"));
    }
  }

  // ------------------------------------------------------ server -> UI

  // "managed" needs a loaded trigger-generating plugin (the server says).
  setManagedAvailable(available) {
    if (available) this._enableManagedOption();
  }

  _enableManagedOption() {
    this.trigger.querySelector('option[value="managed"]').disabled = false;
  }

  // Never overwrite an input that holds an edit not committed yet, unless it is
  // listed in `force` (the input that originated the change). One that only has the
  // focus shows what another browser set: a start from it would use that.
  applySettings(s, force = []) {
    this.settings = s;
    const canSet = (input) => force.includes(input) || this.typing !== input;
    // The server may promote external to "managed"; the option must be enabled.
    if (s.trigger_source === "managed") this._enableManagedOption();
    for (const { key, input, kind } of this._fields) {
      if (kind.accepts(s[key]) && canSet(input)) kind.show(input, s[key]);
    }
    if (
      typeof s.duration_s === "number" &&
      canSet(this.durationValue) &&
      canSet(this.durationUnit)
    ) {
      const factor = Number(this.durationUnit.value) || 1;
      this.durationValue.value = trimNum(s.duration_s / factor);
    }
    for (const [key, input] of [
      ["record_directory", this.recordDir],
      ["relative_directory", this.relativeDir],
    ]) {
      if (KINDS.path.accepts(s[key]) && canSet(input)) input.value = s[key];
    }
    this._showTakeName(s.relative_directory, canSet);
    // max_nvenc_sessions is null when auto-detecting the GPU cap, else an int cap.
    if (
      "max_nvenc_sessions" in s &&
      canSet(this.nvencAuto) &&
      canSet(this.maxNvencSessions)
    ) {
      const auto = s.max_nvenc_sessions == null;
      this.nvencAuto.checked = auto;
      this.maxNvencSessions.disabled = auto;
      if (!auto) this.maxNvencSessions.value = trimNum(s.max_nvenc_sessions);
    }
    this._syncSaveMethodFields();
  }

  // Show the selected method's encoder params (none for "raw"); each method
  // keeps its own field, so switching never clobbers the other preset.
  _syncSaveMethodFields() {
    const method = this.format.value;
    this.ffmpegParamsRow.hidden = method !== "ffmpeg";
    this.nvencParamsRow.hidden = method !== "nvenc";
    this.nvencSessionsRow.hidden = method !== "nvenc";
    if (method === "nvenc") this._ensureNvencCaps();
  }

  // Fetch the detected NVENC session cap once, only when nvenc is selected
  // (the server probe briefly loads the GPU). Best-effort.
  async _ensureNvencCaps() {
    if (this._nvencCaps) {
      this._applyNvencCaps();
      return;
    }
    // applySettings runs on every telemetry tick: one request in flight at most.
    if (this._nvencCapsPending) return;
    this._nvencCapsPending = true;
    const caps = await request("GET", "/api/nvenc/capabilities");
    this._nvencCapsPending = false;
    if (caps) {
      this._nvencCaps = caps;
      this._applyNvencCaps();
    }
  }

  _applyNvencCaps() {
    const caps = this._nvencCaps;
    if (!caps) return;
    if (!caps.available) {
      this.nvencDetected.textContent =
        "GPU NVENC unavailable — every camera will encode on the CPU (libx264).";
      return;
    }
    this.nvencDetected.textContent = `GPU: ${caps.max_sessions} concurrent NVENC session(s) detected.`;
    // Auto-detecting: show the cap that will be used in the disabled box.
    if (this.nvencAuto.checked && document.activeElement !== this.maxNvencSessions) {
      this.maxNvencSessions.value = String(caps.max_sessions);
    }
  }

  applyState(snap) {
    this.state = snap.state;
    this.takeBegan = snap.take_began ?? null;
    // Settings first: _syncCountdown reads duration_s to size the progress bar.
    if (snap.settings) this.applySettings(snap.settings);
    this._syncCountdown(snap);
    if (snap.disk_free_bytes !== undefined) {
      const free = snap.disk_free_bytes; // null: the folder does not answer
      this.diskFree.textContent = free === null ? "free space unknown" : `${formatBytes(free)} free`;
    }
    this.updateControls();
    this.renderStatus();
  }

  // The newest message, except that the worst one since the take began stays until
  // the next take: "Recording finished" must not hide what went wrong in it. The
  // page's own remarks (no `id`, and this machine's clock) say nothing of the take.
  handleEvent(evt) {
    const worst = this.trouble();
    if (evt.id != null && evt.level !== "info" && !(RANK[evt.level] > RANK[worst?.level])) {
      this.worstEvent = evt;
    }
    if (!worst || RANK[evt.level] <= RANK[worst.level]) this.lastEvent = evt;
    this.renderStatus();
  }

  // The latest take's worst message, or null (takebar.js).
  trouble() {
    const evt = this.worstEvent;
    return evt && this.takeBegan != null && evt.time >= this.takeBegan ? evt : null;
  }

  // The running take's time in ms: `left`, or `elapsed` when a plugin ends it.
  clock() {
    const elapsed =
      this.elapsedStart != null ? Math.max(0, performance.now() - this.elapsedStart) : null;
    return { left: this._remainingMs(), elapsed };
  }

  setConnected(connected) {
    this.connected = connected;
    this.updateControls();
  }

  // A persistent banner naming the cameras whose writer failed (data may be
  // lost); an empty list hides it.
  setWriterFailure(failedNames) {
    const failed = failedNames.length > 0;
    this.writerAlert.classList.toggle("hidden", !failed);
    this.writerAlert.textContent = failed
      ? `⚠ Save failed: ${failedNames.join(", ")} — the recording may be ` +
        "incomplete. See the event log / server log."
      : "";
  }

  // ------------------------------------------------------------ render

  updateControls() {
    this.fields.disabled = BUSY_STATES.has(this.state) || !this.connected;
    const btn = this.button;
    btn.classList.remove("start", "stop");
    if (this.state === "waiting") {
      btn.textContent = "Abort recording";
      btn.classList.add("stop");
    } else if (this.state === "recording") {
      btn.textContent = "Stop recording";
      btn.classList.add("stop");
    } else if (this.state === "finishing") {
      btn.textContent = "Finishing…";
    } else {
      btn.textContent = "Start recording";
      btn.classList.add("start");
    }
    btn.disabled =
      !this.connected || this.state === "finishing" || this.pending.has(this._action());
  }

  // What the button does now. A take that is still being armed can be aborted, though
  // its start request has no answer yet.
  _action() {
    return { waiting: "abort", recording: "stop" }[this.state] || "start";
  }

  // A plugin that can end the take itself offers a checkbox in place of the
  // Duration field: spec = {label, title, checked, onChange(checked),
  // warning?}, null withdraws it. Ticked hides the Duration row; unticked the
  // duration applies. The plugin owns the choice (it builds the start params);
  // this renders it, reports flips back, and shows `warning` under the rows.
  setDurationSync(spec) {
    this._durationSyncSpec = spec || null;
    if (spec) {
      this.durationSyncLabel.textContent = spec.label;
      this.durationSyncRow.title = spec.title || "";
      this.durationSync.checked = Boolean(spec.checked);
    }
    this.durationSyncWarning.textContent = spec?.warning || "";
    this.durationSyncWarning.hidden = !spec?.warning;
    this._syncDurationRows();
  }

  _syncDurationRows() {
    const offered = this._durationSyncSpec != null;
    this.durationSyncRow.hidden = !offered;
    this.durationRow.hidden = offered && this.durationSync.checked;
  }

  // null when no recording is counting down.
  _remainingMs() {
    if (this.deadline == null) return null;
    return Math.max(0, this.deadline - performance.now());
  }

  _syncCountdown(snap) {
    // A take a plugin ends itself (snap.ended_by_plugin) has no countdown, only
    // elapsed time: anchor its start locally so the re-render ticks smoothly.
    if (snap.state === "recording" && snap.elapsed_ms != null) {
      if (snap.recording_id !== this.recordingId || this.elapsedStart == null) {
        this.recordingId = snap.recording_id;
        this.elapsedStart = performance.now() - snap.elapsed_ms;
      }
      this.endedBy = snap.ended_by_plugin || null;
      this.deadline = null;
      this.totalMs = null;
      return;
    }
    this.elapsedStart = null;
    this.endedBy = null;
    if (snap.state !== "recording" || snap.remaining_ms == null) {
      this.deadline = null;
      this.totalMs = null;
      this.recordingId = null;
      return;
    }
    // A new recording must not inherit the last one's elapsed deadline, which
    // Math.min would latch onto at 0:00.
    if (snap.recording_id !== this.recordingId) {
      this.recordingId = snap.recording_id;
      this.deadline = null;
      this.totalMs = null;
    }
    this._anchor(snap.remaining_ms);
  }

  // Turn a server-reported remaining time into an absolute deadline. A
  // recording's deadline is fixed, so once anchored it only moves earlier
  // (Math.min) and telemetry jitter can't make the countdown tick back up.
  _anchor(ms) {
    const target = performance.now() + ms;
    if (this.deadline == null) {
      // duration_s sizes the bar when connecting partway through a recording.
      this.deadline = target;
      this.totalMs = Math.max(ms, (this.settings?.duration_s ?? 0) * 1000);
      this.barJump = true;
    } else {
      this.deadline = Math.min(this.deadline, target);
    }
  }

  renderStatus() {
    const { left: remaining, elapsed } = this.clock();
    let text = "";
    let level = "";
    if (this.state === "waiting") {
      text = "Waiting for first trigger...";
    } else if (this.state === "recording") {
      if (elapsed != null) {
        text = `Recording (${this.endedBy} ends it) \u2014 ${formatHMS(elapsed)} elapsed`;
      } else {
        text =
          remaining != null
            ? `Remaining time: ${formatHMS(remaining)}`
            : "Recording...";
      }
    } else if (this.state === "finishing") {
      text = "Finishing…";
    } else if (this.lastEvent) {
      text = this.lastEvent.message;
      level = this.lastEvent.level;
    }
    this.status.textContent = text;
    this.status.className =
      level === "error" ? "error" : level === "warning" ? "warning" : "";
    this._renderProgress(remaining);
  }

  _renderProgress(remaining) {
    const prog = this.progress;
    const bar = this.progressBar;
    if (this.state === "recording" && this.deadline != null) {
      const frac =
        this.totalMs > 0 ? clamp(1 - remaining / this.totalMs, 0, 1) : 1;
      // Jump, don't animate, out of the indeterminate sweep or a stale width.
      const jump =
        this.barJump ||
        prog.classList.contains("hidden") ||
        prog.classList.contains("indeterminate");
      this.barJump = false;
      prog.classList.remove("hidden", "indeterminate");
      const width = `${(frac * 100).toFixed(1)}%`;
      if (jump) {
        bar.style.transition = "none";
        bar.style.width = width;
        void bar.offsetWidth; // commit the jump before re-enabling the glide
        bar.style.transition = "";
      } else {
        bar.style.width = width;
      }
    } else if (this.state === "waiting") {
      // No deadline yet: an indeterminate sweep (the CSS rule sets the width).
      bar.style.width = "";
      prog.classList.remove("hidden");
      prog.classList.add("indeterminate");
    } else if (this.state === "finishing") {
      prog.classList.remove("hidden", "indeterminate");
      bar.style.width = "100%";
    } else {
      bar.style.width = "";
      prog.classList.add("hidden");
      prog.classList.remove("indeterminate");
    }
  }

  // ------------------------------------------------------ UI -> server

  _commitDuration() {
    const factor = Number(this.durationUnit.value) || 1;
    const v = clampInput(this.durationValue, this.settings?.duration_s / factor);
    this._put({ duration_s: v * factor }, [
      this.durationValue,
      this.durationUnit,
    ]);
  }

  // A unit change re-expresses the same duration (20 s -> 0.333 min) and sends
  // nothing; only editing the value commits a new duration.
  _reexpressDuration() {
    const factor = Number(this.durationUnit.value) || 1;
    const seconds = this.settings?.duration_s;
    if (typeof seconds === "number") {
      this.durationValue.value = trimNum(seconds / factor);
    }
  }

  // The base-directory text, possibly uncommitted (the picker opens there).
  getRecordDir() {
    return this.recordDir.value;
  }

  // Commit a folder chosen in the directory picker like a manual edit.
  setRecordDir(path) {
    this.recordDir.value = path;
    this._commitRecordDir();
  }

  async _commitRecordDir() {
    const path = this.recordDir.value.trim();
    if (this.settings && path === this.settings.record_directory) return;
    const ok = await this._put({ record_directory: path }, [this.recordDir]);
    if (ok) this._validateRecordDir();
  }

  // Experiment / fly / take fields when the folder has those three levels,
  // else the raw relative-directory field.
  _showTakeName(relative, canSet = () => true) {
    const parts = splitRecording(relative);
    this.takeName.hidden = !parts;
    this.relativeRow.hidden = Boolean(parts);
    if (!parts) return;
    for (const [key, input] of Object.entries(this.takeParts)) {
      if (canSet(input)) input.value = parts[key];
    }
  }

  _commitTakeName(parts) {
    const p = parts || {
      experiment: this.takeParts.experiment.value.trim(),
      fly: this.takeParts.fly.value.trim(),
      take: this.takeParts.take.value.trim(),
    };
    if (!p.experiment || !p.fly || !p.take) {
      this.notify("warning", "Experiment, fly and take all need a name");
      this._showTakeName(this.settings?.relative_directory);
      return;
    }
    if ([p.experiment, p.fly, p.take].some((part) => /[\\/]/.test(part))) {
      this.notify("warning", "Experiment, fly and take are each one folder name (no /)");
      this._showTakeName(this.settings?.relative_directory);
      return;
    }
    const rel = `${p.experiment}/${p.fly}/${p.take}`;
    if (this.settings && rel === this.settings.relative_directory) return;
    this._put({ relative_directory: rel }, Object.values(this.takeParts));
  }

  _commitRelativeDir() {
    const rel = this.relativeDir.value.trim();
    if (this.settings && rel === this.settings.relative_directory) return;
    this._put({ relative_directory: rel }, [this.relativeDir]);
  }

  // Non-fatal on failure: telemetry keeps disk free up to date.
  async _validateRecordDir() {
    const d = await request("POST", "/api/save-dir/validate", {
      path: this.settings.record_directory,
    });
    if (!d) return;
    this.diskFree.textContent = `${formatBytes(d.free_bytes)} free`;
    if (!d.exists && !d.creatable) {
      this.notify("warning", `Directory cannot be created: ${d.resolved}`);
    }
  }

  async _put(partial, force = []) {
    const s = await request("PUT", "/api/settings", partial, {
      action: "Settings update",
      notify: this.notify,
    });
    if (s) this.applySettings(s, force);
    else if (this.settings) this.applySettings(this.settings, force); // revert
    return Boolean(s);
  }

  async _onButton() {
    const action = this._action();
    if (this.pending.has(action)) return;
    this.pending.add(action);
    this.updateControls();
    try {
      if (action === "start") await this._start();
      else await api("POST", `/api/recording/${action}`);
    } catch {
      this.notify("error", "Request failed: server unreachable");
    } finally {
      this.pending.delete(action);
      this.updateControls();
    }
  }

  async _start() {
    // A field left by this click or shortcut commits now: the take is to use it.
    if (!(await settingsSaved())) {
      this.notify("error", "Start cancelled: the last change was not taken");
      return;
    }
    // Recording alongside a still-running processing step (a grid encode,
    // a transfer) shares the workstation with it: ask first.
    const busy = this.backgroundJobWarning?.();
    if (busy && !window.confirm(busy)) return;
    // A plugin's check that fails is not a dead server: say so, and do not start.
    let confirmed = true;
    try {
      confirmed = !this.confirmPlugins || (await this.confirmPlugins());
    } catch (e) {
      this.notify("error", `Start cancelled: a plugin's check failed (${e?.message || e})`);
      return;
    }
    if (!confirmed) return;
    const body = { confirm_overwrite: false };
    const pluginParams = this.getPluginParams?.() ?? {};
    if (Object.keys(pluginParams).length) body.plugin_params = pluginParams;
    let r = await api("POST", "/api/recording/start", body);
    // Asked again when another browser changed the folder meanwhile.
    while (r.status === 409 && r.data?.status === "needs_confirm") {
      if (!window.confirm(r.data.message)) return;
      r = await api("POST", "/api/recording/start", {
        ...body,
        confirm_overwrite: r.data.save_dir,
      });
    }
    if (!r.ok) {
      this.notify(
        "error",
        r.data?.message || `Recording start failed (HTTP ${r.status})`
      );
    }
  }
}
