// The bar over the cameras, on every tab: readable from the bench while a take
// runs (state, time left, lost frames, disk), then how the last take ended, until
// the next one starts. The time left is in the browser tab's title too.

import { formatBytes, formatHMS, lossText, shortPath } from "./util.js";

const BUSY_STATES = new Set(["waiting", "recording", "finishing"]);
// The take's disk use is measured over at least this long, and the last GB does
// not count (as in take.py, whose error event says when the disk will not last).
const DISK_RATE_AFTER_MS = 10_000;
const DISK_RESERVE = 1e9;
// A take that a plugin ends has no known end: call the disk short below this.
const DISK_SHORT_MS = 10 * 60_000;

const total = (cameras, key) => cameras.reduce((sum, c) => sum + (c[key] || 0), 0);

// How a finished take went (`last_take`): [state, detail, whether all is well].
export function describeTake(take) {
  const counts = Object.values(take.frames);
  const [fewest, most] = [Math.min(...counts), Math.max(...counts)];
  const frames = fewest === most ? `${most} frames each` : `${fewest} to ${most} frames`;
  const parts = [`${counts.length} camera${counts.length === 1 ? "" : "s"}, ${frames}`];
  const more = take.warnings.length - 1;
  if (take.warnings.length) {
    parts.push(take.warnings[0] + (more > 0 ? ` (and ${more} more, see the event log)` : ""));
  } else if (take.in_sync && counts.length > 1) {
    parts.push(take.start_checked ? "all aligned" : "alignment at the start not checked");
  }
  const where = `${shortPath(take.save_dir, 3)}: `;
  if (take.aborted) {
    // Given up before the first frame: that no camera has one is no news.
    if (!most) return ["Aborted", where + parts[0], true];
    return ["Aborted", where + parts.join(", "), take.in_sync];
  }
  return [take.in_sync ? "Saved" : "Check this take", where + parts.join(", "), take.in_sync];
}

export class TakeBar {
  constructor({ record }) {
    this.record = record; // the RecordTab: the time left, the take's worst message
    this.snap = null;
    this.connected = true;
    this.diskStart = null; // {id, at, free}: when this page first saw the take record
    const byId = (id) => document.getElementById(id);
    this.bar = byId("take-bar");
    this.stateEl = byId("take-state");
    this.timeEl = byId("take-time");
    this.lossEl = byId("take-loss");
    this.diskEl = byId("take-disk");
    this.noteEl = byId("take-note");
    this.stop = byId("take-stop");
    this.live = byId("take-live");
    this.button = byId("record-button");
    // The real button: its disabled states and confirmations apply.
    this.stop.addEventListener("click", () => this.button.click());
    setInterval(() => {
      if (BUSY_STATES.has(this.snap?.state)) this.render();
    }, 250);
  }

  applyState(snap) {
    this.snap = snap;
    if (snap.state !== "recording") this.diskStart = null;
    else if (this.diskStart?.id !== snap.recording_id && snap.disk_free_bytes != null) {
      this.diskStart = {
        id: snap.recording_id,
        at: performance.now(),
        free: snap.disk_free_bytes,
      };
    }
    this.render();
  }

  setConnected(connected) {
    this.connected = connected;
    this.render();
  }

  render() {
    const snap = this.snap;
    if (!snap) return;
    const busy = BUSY_STATES.has(snap.state);
    this.bar.hidden = !busy && !snap.last_take;
    this.bar.classList.toggle("live", busy);
    this.stop.hidden = !busy;
    if (busy && !this.connected) this._renderUnknown();
    else if (busy) this._renderRunning(snap);
    else if (snap.last_take) this._renderEnded(snap.last_take);
    if (!busy) document.title = "octacam";
  }

  // The server is gone, and what became of the take is not known.
  _renderUnknown() {
    this._show(this.stateEl, "Not connected");
    this._show(this.noteEl, "a take was running: see the octacam terminal");
    this.noteEl.className = "error";
    for (const node of [this.timeEl, this.lossEl, this.diskEl]) this._show(node, "");
    this.bar.classList.add("bad");
    this.stop.disabled = true;
    this._announce("Not connected");
    document.title = "⚠ not connected – octacam";
  }

  _renderRunning(snap) {
    const { left, elapsed } = this.record.clock();
    const trouble = this.record.trouble();
    const [state, time] =
      snap.state === "waiting"
        ? ["Waiting for the first trigger", ""]
        : snap.state === "finishing"
          ? ["Finishing", ""]
          : ["REC", left != null ? `${formatHMS(left)} left` : elapsed != null ? formatHMS(elapsed) : ""];
    this._show(this.stateEl, state);
    this._show(this.timeEl, time);
    const cameras = snap.cameras || [];
    this._show(this.lossEl, lossText(total(cameras, "dropped"), total(cameras, "missed")));
    this._renderDisk(snap, left);
    this._show(this.noteEl, trouble?.message || "");
    this.noteEl.className = trouble?.level || "";
    this.bar.classList.toggle("bad", trouble?.level === "error");
    this._show(this.stop, snap.state === "waiting" ? "Abort" : "Stop");
    this.stop.disabled = this.button.disabled;
    this._announce(snap.state === "recording" ? "Recording" : state);
    document.title = `${trouble ? "⚠ " : ""}${time || state} – octacam`;
  }

  _renderDisk(snap, left) {
    const free = snap.disk_free_bytes;
    const start = this.diskStart;
    const span = start ? performance.now() - start.at : 0;
    const known = free != null;
    const used = start && known ? start.free - free : 0;
    let text = known ? `disk: ${formatBytes(free, 0)} free` : "";
    let short = known && free < DISK_RESERVE;
    if (snap.state === "recording" && span >= DISK_RATE_AFTER_MS && used > 0) {
      const lasts = (Math.max(0, free - DISK_RESERVE) * span) / used;
      short = lasts < (left ?? DISK_SHORT_MS);
      if (lasts < 100 * 3_600_000) text = `disk: ${duration(lasts)} left`;
    }
    this._show(this.diskEl, text);
    this.diskEl.classList.toggle("bad", short);
  }

  _renderEnded(take) {
    const [state, note, good] = describeTake(take);
    this._show(this.stateEl, state);
    this._show(this.noteEl, note);
    this.noteEl.className = "";
    this.noteEl.title = [take.save_dir, ...take.warnings].join("\n");
    for (const node of [this.timeEl, this.lossEl, this.diskEl]) this._show(node, "");
    this.bar.classList.toggle("bad", !good);
    this._announce(`Take: ${state}`);
  }

  // Unchanged text is left alone: a selection survives, and nothing is announced.
  _show(node, text) {
    if (node.textContent !== text) node.textContent = text;
    node.hidden = !text;
    if (node === this.noteEl) node.title = text;
  }

  _announce(text) {
    if (this.live.textContent !== text) this.live.textContent = text;
  }
}

function duration(ms) {
  const minutes = Math.floor(ms / 60_000);
  return minutes < 120 ? `${minutes} min` : `${Math.floor(minutes / 60)} h`;
}
