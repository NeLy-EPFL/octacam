// Small shared helpers. Plugin tabs import this by the absolute path
// "/js/util.js" (a relative one resolves under /plugins/<name>/).

export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

// A long path as its last folders ("…/MD/BallPushing_Imaging"), for narrow
// spaces; show the whole one in a tooltip.
export function shortPath(path, keep = 2) {
  const parts = String(path || "").split("/").filter(Boolean);
  return parts.length > keep ? `\u2026/${parts.slice(-keep).join("/")}` : String(path || "");
}

// localStorage that never throws (it can in private mode or a sandbox): a
// failed read is null and a failed write is dropped.
export const store = {
  get(key) {
    try {
      return localStorage.getItem(key);
    } catch {
      return null;
    }
  },
  set(key, value) {
    try {
      localStorage.setItem(key, String(value));
    } catch {
      // not persisted
    }
  },
};

export function clamp(value, lo, hi) {
  return Math.min(hi, Math.max(lo, value));
}

// Clamp a number input to its min/max attributes; returns the clamped value
// and writes it back if it changed. A blank one gets `fallback`: the value in
// force, by default the one the page was made with.
export function clampInput(input, fallback = parseFloat(input.defaultValue)) {
  let v = parseFloat(input.value);
  const lo = input.min !== "" ? parseFloat(input.min) : -Infinity;
  const hi = input.max !== "" ? parseFloat(input.max) : Infinity;
  if (!Number.isFinite(v)) v = fallback;
  if (!Number.isFinite(v)) v = Number.isFinite(lo) ? lo : 0;
  const c = clamp(v, lo, hi);
  if (String(c) !== input.value) input.value = c;
  return c;
}

// Lost frames, of a camera or a take: `missed` trigger pulses gave no frame, and
// where the video is filled for them `dropped` counts them too.
export function lossText(dropped, missed) {
  if (!dropped) return missed ? `${missed} missed` : "";
  return `${dropped} dropped${missed ? ` (${missed} missed)` : ""}`;
}

export function formatBytes(n, digits = 2) {
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let v = Math.max(0, n);
  let i = 0;
  while (v >= 1000 && i < units.length - 1) {
    v /= 1000;
    i += 1;
  }
  return `${v.toFixed(digits)} ${units[i]}`;
}

export function formatHMS(ms) {
  const total = Math.max(0, Math.round(ms / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

const openModals = [];
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") openModals.at(-1)?.dismiss();
});

// A .modal overlay: open() shows it, moves focus into its card and traps Tab
// there; close() hides it and gives focus back to the opener. A backdrop click
// or Escape calls dismiss(), which a subclass overrides to resolve a choice; with
// one modal over another, Escape reaches the top one only.
export class Modal {
  constructor(overlay) {
    this.overlay = overlay;
    this.card = overlay.querySelector(".modal-card");
    this.opener = null;
    this._trapTab = (e) => {
      if (e.key !== "Tab") return;
      const items = this._focusable();
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay) this.dismiss();
    });
  }

  get isOpen() {
    return !this.overlay.classList.contains("hidden");
  }

  // Visible, enabled, focusable descendants in DOM order (offsetParent is null
  // for display:none subtrees, so a hidden row's field is skipped).
  _focusable() {
    const sel =
      'a[href], button:not(:disabled), input:not(:disabled), ' +
      'select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])';
    return [...this.card.querySelectorAll(sel)].filter(
      (n) => n.offsetParent !== null
    );
  }

  open(first) {
    if (this.isOpen) return;
    this.overlay.classList.remove("hidden");
    openModals.push(this);
    this.opener = document.activeElement;
    this.card.addEventListener("keydown", this._trapTab);
    (first || this._focusable()[0] || this.card).focus();
  }

  close() {
    if (!this.isOpen) return;
    this.overlay.classList.add("hidden");
    openModals.splice(openModals.indexOf(this), 1);
    this.card.removeEventListener("keydown", this._trapTab);
    const opener = this.opener;
    this.opener = null;
    if (opener && typeof opener.focus === "function") opener.focus();
  }

  dismiss() {
    this.close();
  }
}

// The settings changes on their way to the server (see settingsSaved).
const pendingChanges = new Set();

// Once no settings change is on its way: whether all were taken. An answer can send
// the next one (a second rotation waits for the first), before the timer runs.
export async function settingsSaved() {
  let saved = true;
  while (pendingChanges.size) {
    const answers = await Promise.allSettled([...pendingChanges]);
    saved &&= answers.every((a) => a.status === "fulfilled" && a.value.ok);
    await new Promise((resolve) => setTimeout(resolve));
  }
  return saved;
}

// fetch wrapper: returns {ok, status, data} where data is the parsed JSON
// body (or null). Network errors, and no answer within `timeoutMs` when given,
// propagate as exceptions.
export function api(method, url, body, options) {
  const answer = send(method, url, body, options);
  if (method === "PUT" || url === "/api/users/select") {
    pendingChanges.add(answer);
    const done = () => pendingChanges.delete(answer);
    answer.then(done, done);
  }
  return answer;
}

async function send(method, url, body, { timeoutMs } = {}) {
  const opts = { method };
  if (timeoutMs) opts.signal = AbortSignal.timeout(timeoutMs);
  if (body !== undefined) {
    opts.headers = { "Content-Type": "application/json" };
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(url, opts);
  let data = null;
  try {
    data = await resp.json();
  } catch {
    // empty or non-JSON body
  }
  return { ok: resp.ok, status: resp.status, data };
}

// api() for a caller that only needs the outcome: the JSON body on success
// ({} when empty), else null after notify("error", "<action> failed: ...").
export async function request(method, url, body, { action, notify, timeoutMs } = {}) {
  let r;
  try {
    r = await api(method, url, body, { timeoutMs });
  } catch {
    notify?.("error", `${action} failed: server unreachable`);
    return null;
  }
  if (r.ok) return r.data ?? {};
  notify?.("error", r.data?.detail || `${action} failed (HTTP ${r.status})`);
  return null;
}
