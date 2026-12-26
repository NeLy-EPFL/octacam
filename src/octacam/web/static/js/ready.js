// "Ready?": a strip over the Record tab with what the rig needs before a
// recording (GET /api/ready): cameras, boards, disk, destination and each
// plugin's own checks. Click it for the details.

import { el, request, shortPath } from "./util.js";

const ICONS = { ok: "✓", info: "ℹ", warn: "⚠", error: "✗" };
const RANK = { error: 0, warn: 1, info: 2, ok: 3 };
const REFRESH_MS = 60_000;
const PENDING_MS = 3_000; // while a check still runs
const ANSWER_MS = 5_000; // the server itself waits about a second for a check

export class ReadyStrip {
  constructor() {
    this.strip = document.getElementById("ready-strip");
    this.checks = [];
    this.pending = false; // one still runs
    this.open = false;
    this._busy = false; // a request is out: at most one, they hold a connection
    this._again = null; // asked for meanwhile: null, or whether forced
    this._soon = null;
    this.strip.addEventListener("click", (e) => {
      if (e.target.closest(".ready-refresh")) this.refresh(true);
      else {
        this.open = !this.open;
        this.render();
      }
    });
    this._timer = setInterval(() => this.refresh(), REFRESH_MS);
  }

  async refresh(force = false) {
    if (this._busy) {
      this._again = force || Boolean(this._again);
      return;
    }
    this._busy = true;
    clearTimeout(this._soon);
    const d = await request("GET", `/api/ready${force ? "?refresh=true" : ""}`, undefined, {
      timeoutMs: ANSWER_MS,
    });
    this._busy = false;
    if (d) {
      this.checks = d.checks || [];
      this.pending = Boolean(d.pending);
      this.render();
      if (d.pending) this._soon = setTimeout(() => this.refresh(), PENDING_MS);
    }
    if (this._again !== null) {
      const again = this._again;
      this._again = null;
      this.refresh(again);
    }
  }

  // The checks are for the next take: a running one has its own bar (takebar.js).
  setRecording(recording) {
    if (recording === this.recording) return;
    const ended = this.recording && !recording;
    this.recording = recording;
    this.render();
    if (ended) this.refresh(true);
  }

  render() {
    const strip = this.strip;
    if (this.recording || !this.checks.length) {
      strip.hidden = true;
      return;
    }
    const worst = this.checks.reduce(
      (w, c) => (RANK[c.status] < RANK[w] ? c.status : w),
      "ok"
    );
    const problems = this.checks.filter((c) => c.status === "error" || c.status === "warn");
    const head = el("div", "ready-head");
    const summary = el(
      "button",
      "ready-summary",
      problems.length
        ? `${problems.length} thing${problems.length > 1 ? "s" : ""} to check before recording`
        : this.pending
          ? "Checking\u2026"
          : "Ready to record"
    );
    summary.type = "button";
    summary.setAttribute("aria-expanded", String(this.open));
    head.append(el("span", `ready-icon ready--${worst}`, ICONS[worst]), summary);
    const refresh = el("button", "ready-refresh btn", "↻");
    refresh.type = "button";
    refresh.title = "Check again now";
    refresh.setAttribute("aria-label", refresh.title);
    head.append(refresh);
    const parts = [head];
    const shown = this.open ? this.checks : problems;
    if (shown.length) {
      const list = el("ul", "ready-list");
      for (const c of shown) {
        const item = el("li", `ready-item ready--${c.status}`);
        // Paths shortened to their last folders; the whole detail on hover.
        const detail = (c.detail || "").replace(/\/[^\s()]+/g, (p) => shortPath(p));
        item.title = c.detail || "";
        item.append(
          el("span", "ready-icon", ICONS[c.status]),
          el("b", null, c.label),
          el("span", "ready-detail", detail ? ` ${detail}` : "")
        );
        list.append(item);
      }
      parts.push(list);
    }
    strip.title = this.open ? "Click to show only what needs attention" : "Click for every check";
    strip.className = `ready-strip ready-strip--${worst}`;
    // Rebuilt: keep the keyboard on the button it was on.
    const focused = ["ready-summary", "ready-refresh"].find(
      (name) => strip.contains(document.activeElement) && document.activeElement.classList.contains(name)
    );
    strip.replaceChildren(...parts);
    if (focused) strip.querySelector(`.${focused}`).focus();
    strip.hidden = false;
  }
}
