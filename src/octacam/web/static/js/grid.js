// Camera grid: one window per camera, placed from the config's layout fractions
// (or auto-tiled 3 across), with JPEG preview, rotate/flip, zoom and crosshair.
// Drag the title bar to move, an edge or corner to resize; double-click the
// title (or click its button) to maximize. Clicking a tile raises it.

import { clamp, el, lossText, request } from "./util.js";

// A camera has a manual layout if it has a valid position or a valid size;
// each falls back to a default on its own.
const hasPos = (l) => l.window_x >= 0 && l.window_y >= 0;
const hasSize = (l) => l.window_width > 0 && l.window_height > 0;

// A pointer travel (px) below this is a click (select), not a drag.
const DRAG_THRESHOLD = 4;
// Deepest scroll-zoom. 1 is the tight fit (you can't zoom out smaller than
// that); each wheel notch multiplies by ZOOM_STEP.
const ZOOM_MAX = 8;
const ZOOM_STEP = 1.15;
const norm360 = (deg) => ((deg % 360) + 360) % 360;
const VIEW_LOCKED =
  "Rotation and flips are locked during a take: they are part of its video. " +
  "Change them after it.";

// A display transform as the server stores it, with a 0 scale read as 1.
const displayTransform = (v) => ({
  scale_x: v.scale_x || 1,
  scale_y: v.scale_y || 1,
  rotation_deg: norm360(v.rotation_deg || 0),
});
const sameTransform = (a, b) =>
  JSON.stringify(displayTransform(a)) === JSON.stringify(displayTransform(b));

export class CameraGrid {
  constructor(container, cameras, { onSelect, onRename, onViewChange, onTransform, notify } = {}) {
    this.container = container;
    this.onSelect = onSelect;
    this.onRename = onRename; // async (index, name) -> canonical name | null
    this.onTransform = onTransform; // a shown or saved transform may have changed
    this.notify = notify;
    // Called when the resolution/crop the server should send changes.
    this.onViewChange = onViewChange;
    this.tiles = [];
    this.indexBySerial = new Map();
    this.selected = -1;
    this._z = 0; // stacking counter for raising tiles
    // Inline rename is locked unless connected and not recording. Recording is
    // only known once a state message arrives, so a (re)connect mid-recording
    // keeps the lock until then.
    this._connected = false;
    this._recording = false;
    this._recordingKnown = false;
    this._renameLocked = true;
    this._nameEdit = null;

    // Auto-tile only when no camera has a manual layout: one unconfigured
    // camera must not discard everyone else's.
    this.autoTile = !cameras.some((c) => hasPos(c.layout) || hasSize(c.layout));
    container.classList.toggle("auto-tile", this.autoTile);

    for (const cam of cameras) this._buildTile(cam);

    new ResizeObserver(() => this._layoutAll()).observe(container);
    this._layoutAll();
  }

  _buildTile(cam) {
    const index = this.tiles.length;
    this.indexBySerial.set(cam.serial, index);

    const root = el("div", "tile");
    root.innerHTML = `
      <div class="tile-title" title="Drag to move; double-click to maximize">
        <span class="tile-name"></span>
        <span class="tile-stats">
          <span class="tile-dropped"></span>
          <span class="tile-fps">-- fps</span>
        </span>
      </div>
      <div class="tile-body">
        <canvas width="0" height="0"></canvas>
        <div class="tile-cross"><div class="cross-h"></div><div class="cross-v"></div></div>
        <div class="tile-badges">
          <div class="tile-fail hidden">⚠ SAVE FAILED</div>
          <div class="tile-stall hidden">⚠ NO FRAMES</div>
        </div>
      </div>
      <button type="button" class="tile-max" title="Maximize" tabindex="-1"></button>
      <div class="tile-resize n" data-dir="n"></div>
      <div class="tile-resize s" data-dir="s"></div>
      <div class="tile-resize e" data-dir="e"></div>
      <div class="tile-resize w" data-dir="w"></div>
      <div class="tile-resize se" data-dir="se" title="Drag to resize"></div>
      <div class="tile-resize sw" data-dir="sw" title="Drag to resize"></div>`;
    const nameEl = root.querySelector(".tile-name");
    nameEl.textContent = cam.name;
    nameEl.title = `serial ${cam.serial}`;
    this.container.appendChild(root);

    const canvas = root.querySelector("canvas");
    const tile = {
      cam,
      index,
      el: root,
      canvas,
      ctx: canvas.getContext("2d"),
      body: root.querySelector(".tile-body"),
      nameEl,
      fpsEl: root.querySelector(".tile-fps"),
      droppedEl: root.querySelector(".tile-dropped"),
      failEl: root.querySelector(".tile-fail"),
      stallEl: root.querySelector(".tile-stall"),
      missed: 0, // trigger pulses without a frame, this take
      maxBtn: root.querySelector(".tile-max"),
      // cam.transform is what is shown; this is the server's, which recordings
      // bake in. They differ only while an edit is on its way (_pushTransform).
      serverTransform: cam.transform,
      pushing: false,
      pushAgain: false,
      // natW/natH: the decoded JPEG's size; sensorW/sensorH: the full sensor,
      // used for all layout math; crop*: the sensor rectangle the frame covers
      // (the whole sensor unless the server crops a zoomed tile).
      natW: 0,
      natH: 0,
      sensorW: cam.width || 0,
      sensorH: cam.height || 0,
      cropX: 0,
      cropY: 0,
      cropW: cam.width || 0,
      cropH: cam.height || 0,
      // On-screen size of the fitted, un-zoomed full frame and the
      // sensor->screen scale k, for pan clamping and the visible crop.
      fitW: 0,
      fitH: 0,
      k: 0,
      zoom: 1,
      panX: 0,
      panY: 0,
      busy: false,
      pendingBlob: null,
      pendingMeta: null,
      suppressClick: false,
      maximized: false,
    };
    this.tiles.push(tile);

    // A click selects the tile; a drag sets suppressClick so it doesn't.
    root.addEventListener("click", () => {
      if (tile.suppressClick) {
        tile.suppressClick = false;
        return;
      }
      this.select(index);
    });
    root.addEventListener("pointerdown", () => this._raise(tile));

    const title = root.querySelector(".tile-title");
    title.addEventListener("pointerdown", (e) => this._onMoveStart(e, tile));
    // Double-click the title bar (but not the name, where it renames) maximizes.
    title.addEventListener("dblclick", (e) => {
      if (e.target.closest(".tile-name, .tile-name-edit")) return;
      this.toggleMaximize(tile);
    });
    nameEl.addEventListener("dblclick", (e) => {
      e.stopPropagation();
      this._startNameEdit(tile);
    });
    tile.maxBtn.addEventListener("pointerdown", (e) => e.stopPropagation());
    tile.maxBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      this.toggleMaximize(tile);
    });
    for (const h of root.querySelectorAll(".tile-resize")) {
      h.addEventListener("pointerdown", (e) =>
        this._onResizeStart(e, tile, h.dataset.dir)
      );
    }
    tile.body.addEventListener("wheel", (e) => this._onWheel(e, tile), {
      passive: false,
    });
    // Any size change re-fits the canvas and re-requests the tile's resolution.
    new ResizeObserver(() => {
      this._layoutCanvas(tile);
      this._notifyView();
    }).observe(tile.body);
    this._applyTransform(tile);
  }

  select(index) {
    this.selected = index;
    this.tiles.forEach((t, i) => t.el.classList.toggle("selected", i === index));
    this.onSelect?.(index);
  }

  // -------------------------------------------------- keyboard navigation

  // Step the selection to the next/previous tile, wrapping.
  selectNext() { this._step(1); }
  selectPrev() { this._step(-1); }
  _step(delta) {
    const n = this.tiles.length;
    if (!n) return;
    if (this.selected < 0) {
      this.select(delta > 0 ? 0 : n - 1);
      return;
    }
    this.select((this.selected + delta + n) % n);
  }

  toggleMaximizeSelected() {
    const t = this.tiles[this.selected];
    if (t) this.toggleMaximize(t);
  }

  // Zoom the selected tile about its center (factor > 1 zooms in), clamped
  // like _onWheel. Pinning the center reduces the wheel's pan solve to a
  // rescale of the pan.
  zoomSelected(factor) {
    const t = this.tiles[this.selected];
    if (!t) return;
    const z = clamp(t.zoom * factor, 1, ZOOM_MAX);
    if (z === t.zoom) return;
    t.panX *= z / t.zoom;
    t.panY *= z / t.zoom;
    t.zoom = z;
    this._clampPan(t);
    this._applyTransform(t);
    this._notifyView();
  }

  resetZoomSelected() {
    const t = this.tiles[this.selected];
    if (!t || (t.zoom === 1 && t.panX === 0 && t.panY === 0)) return;
    t.zoom = 1;
    t.panX = 0;
    t.panY = 0;
    this._clampPan(t);
    this._applyTransform(t);
    this._notifyView();
  }

  setCrossVisible(visible) {
    this.container.classList.toggle("show-cross", visible);
  }

  setName(index, name) {
    const t = this.tiles[index];
    if (!t) return;
    t.cam.name = name;
    t.nameEl.textContent = name;
  }

  // ------------------------------------------------ inline name editing

  setConnected(connected) {
    this._connected = connected;
    // After a drop the recording flag is stale until the next state message.
    if (!connected) this._recordingKnown = false;
    this._refreshRenameLock();
  }

  setRecording(recording) {
    this._recording = recording;
    this._recordingKnown = true;
    this._refreshRenameLock();
  }

  _refreshRenameLock() {
    this._renameLocked =
      !this._connected || this._recording || !this._recordingKnown;
    this.container.classList.toggle("can-rename", !this._renameLocked);
    if (this._renameLocked) this._cancelNameEdit(); // abort an open editor
  }

  // Edit a tile's name in place. The committed name goes through onRename,
  // which relabels the tile via setName on success; otherwise it reverts.
  _startNameEdit(tile) {
    if (this._renameLocked || this._nameEdit) return;

    const title = tile.el.querySelector(".tile-title");
    const input = el("input", "tile-name-edit");
    input.type = "text";
    input.value = tile.cam.name;
    input.spellcheck = false;
    input.maxLength = 64;

    let done = false;
    const finish = async (commit) => {
      if (done) return; // guard against blur firing during teardown
      done = true;
      input.removeEventListener("keydown", onKey);
      input.removeEventListener("blur", onBlur);
      if (commit) {
        input.disabled = true;
        await this.onRename?.(tile.index, input.value);
      }
      input.remove();
      title.classList.remove("editing");
      this._nameEdit = null;
    };
    const onKey = (e) => {
      e.stopPropagation();
      if (e.key === "Enter") {
        e.preventDefault();
        finish(true);
      } else if (e.key === "Escape") {
        e.preventDefault();
        finish(false);
      }
    };
    const onBlur = () => finish(true);

    input.addEventListener("keydown", onKey);
    input.addEventListener("blur", onBlur);
    // Keep clicks inside the field from selecting the tile or starting a drag.
    input.addEventListener("pointerdown", (e) => e.stopPropagation());
    input.addEventListener("click", (e) => e.stopPropagation());

    this._nameEdit = { tile, finish };
    title.classList.add("editing");
    tile.nameEl.insertAdjacentElement("afterend", input);
    input.focus();
    input.select();
  }

  _cancelNameEdit() {
    this._nameEdit?.finish(false);
  }

  // op: {rotateDelta?, flipH?, flipV?, reset?}; scope: "all" | "selected".
  // `reset` goes back to the saved config's. Refused during a take, as the server
  // would: the screen must not show what the videos do not have.
  applyView(op, scope) {
    if (this._recording) {
      this.notify?.("warning", VIEW_LOCKED);
      return;
    }
    const targets =
      scope === "all"
        ? this.tiles
        : this.selected >= 0
          ? [this.tiles[this.selected]]
          : [];
    for (const t of targets) {
      const v = displayTransform(op.reset ? t.cam.saved_transform : t.cam.transform);
      v.rotation_deg = norm360(v.rotation_deg + (op.rotateDelta || 0));
      if (op.flipH) v.scale_x = -v.scale_x;
      if (op.flipV) v.scale_y = -v.scale_y;
      this._showTransform(t, v);
      this._pushTransform(t);
    }
  }

  // Send a tile's transform to the server, which bakes it into recordings and
  // tells every browser. One request at a time, the newest edit last; a refused
  // one goes back to the server's.
  async _pushTransform(t) {
    t.pushAgain = true;
    if (t.pushing) return;
    t.pushing = true;
    while (t.pushAgain) {
      t.pushAgain = false;
      const r = await request("PUT", `/api/cameras/${t.index}/transform`, t.cam.transform, {
        action: "Rotating or flipping",
        notify: this.notify,
      });
      if (!r) break;
      if (r.transform) t.serverTransform = r.transform;
    }
    t.pushAgain = false;
    t.pushing = false;
    this._showTransform(t, t.serverTransform);
  }

  // The server's transform of a camera, changed here or in another browser.
  applyTransform(index, transform) {
    const t = this.tiles[index];
    if (!t) return;
    t.serverTransform = transform;
    if (!t.pushing) this._showTransform(t, transform);
  }

  // The /api/system camera list again, after a reconnect or a save.
  applySystem(cameras) {
    for (const c of cameras) {
      const t = this.tiles[c.index];
      if (!t) continue;
      t.cam.saved_transform = c.saved_transform;
      this.applyTransform(c.index, c.transform);
    }
  }

  _showTransform(t, transform) {
    t.cam.transform = transform;
    this._applyTransform(t);
    this._layoutCanvas(t);
    // It changes which sensor region a zoomed tile shows: re-request its crop.
    this._notifyView();
    this.onTransform?.();
  }

  // The cameras whose rotation or flips the config on disk does not have.
  unsavedTransforms() {
    return this.tiles
      .filter((t) => !sameTransform(t.cam.transform, t.cam.saved_transform))
      .map((t) => t.cam.name);
  }

  handleFrame(frame) {
    const t = this.tiles[frame.cameraIndex];
    if (!t) return;
    t.fpsEl.textContent = `${frame.fps.toFixed(2)} fps`;
    this._setDropped(t, frame.dropped);
    t.el.classList.toggle("rec", frame.recording);
    const blob = new Blob([frame.jpeg], { type: "image/jpeg" });
    const meta = {
      sensorW: frame.sensorW,
      sensorH: frame.sensorH,
      cropX: frame.cropX,
      cropY: frame.cropY,
      cropW: frame.cropW,
      cropH: frame.cropH,
    };
    if (t.busy) {
      // keep only the latest pending frame + its geometry
      t.pendingBlob = blob;
      t.pendingMeta = meta;
    } else {
      this._draw(t, blob, meta);
    }
  }

  updateStats(index, { fps, dropped, missed, stalled, writerFailed }) {
    const t = this.tiles[index];
    if (!t) return;
    if (typeof fps === "number") t.fpsEl.textContent = `${fps.toFixed(2)} fps`;
    if (typeof missed === "number") t.missed = missed;
    if (typeof dropped === "number") this._setDropped(t, dropped);
    if (stalled !== undefined) {
      t.el.classList.toggle("stalled", stalled);
      t.stallEl.classList.toggle("hidden", !stalled);
    }
    if (writerFailed !== undefined) {
      t.nameEl.classList.toggle("failed", writerFailed);
      t.nameEl.title = writerFailed
        ? `serial ${t.cam.serial} — writer failed`
        : `serial ${t.cam.serial}`;
      if (t.failEl) t.failEl.classList.toggle("hidden", !writerFailed);
    }
  }

  _setDropped(t, dropped) {
    t.droppedEl.textContent = lossText(dropped, t.missed);
  }

  async _draw(t, blob, meta) {
    t.busy = true;
    try {
      const bmp = await createImageBitmap(blob);
      if (meta && meta.sensorW && meta.sensorH) {
        t.sensorW = meta.sensorW;
        t.sensorH = meta.sensorH;
        t.cropX = meta.cropX;
        t.cropY = meta.cropY;
        t.cropW = meta.cropW;
        t.cropH = meta.cropH;
      }
      if (bmp.width !== t.natW || bmp.height !== t.natH) {
        t.natW = bmp.width;
        t.natH = bmp.height;
        t.canvas.width = bmp.width;
        t.canvas.height = bmp.height;
      }
      // The crop rect (hence placement) can change while the decoded size stays
      // the same — e.g. re-aiming a zoom — so re-layout on every frame.
      this._layoutCanvas(t);
      t.ctx.drawImage(bmp, 0, 0);
      bmp.close();
    } catch {
      // corrupt frame — skip
    }
    t.busy = false;
    if (t.pendingBlob) {
      const next = t.pendingBlob;
      const nextMeta = t.pendingMeta;
      t.pendingBlob = null;
      t.pendingMeta = null;
      this._draw(t, next, nextMeta);
    }
  }

  _applyTransform(t) {
    const { scale_x: sx, scale_y: sy, rotation_deg: deg } = displayTransform(t.cam.transform);
    // The canvas holds the crop. Offset it in pre-rotation sensor space
    // (innermost; CSS applies the rightmost function first) so the rotate/flip
    // still pivots about the sensor center, then zoom and pan in screen space.
    const k = t.k || 0;
    const sw = t.sensorW || t.natW || 0;
    const sh = t.sensorH || t.natH || 0;
    const offX = (t.cropX + t.cropW / 2 - sw / 2) * k;
    const offY = (t.cropY + t.cropH / 2 - sh / 2) * k;
    t.canvas.style.transform =
      `translate(${t.panX}px, ${t.panY}px) scale(${t.zoom}) ` +
      `scale(${sx}, ${sy}) rotate(${deg}deg) translate(${offX}px, ${offY}px)`;
  }

  // Fit the full sensor frame into the tile to get the sensor->screen scale k,
  // then size the canvas to the crop at that k.
  _layoutCanvas(t) {
    const sw = t.sensorW || t.natW;
    const sh = t.sensorH || t.natH;
    if (!sw || !sh) return;
    const bw = t.body.clientWidth;
    const bh = t.body.clientHeight;
    if (!bw || !bh) return;
    const eff = displayTransform(t.cam.transform);
    const theta = (eff.rotation_deg * Math.PI) / 180;
    const effW = sw * Math.abs(eff.scale_x);
    const effH = sh * Math.abs(eff.scale_y);
    const c = Math.abs(Math.cos(theta));
    const s = Math.abs(Math.sin(theta));
    const boundW = effW * c + effH * s;
    const boundH = effW * s + effH * c;
    const k = Math.min(bw / boundW, bh / boundH);
    t.k = k;
    const cw = t.cropW || sw;
    const ch = t.cropH || sh;
    t.canvas.style.width = `${cw * k}px`;
    t.canvas.style.height = `${ch * k}px`;
    // The pan is clamped against the fitted full frame.
    t.fitW = boundW * k;
    t.fitH = boundH * k;
    this._applyTransform(t);
    this._clampPan(t);
  }

  // Keep the (possibly zoomed) canvas covering its tile: pan is limited to the
  // overflow on each axis, so it snaps back to centered at the tight fit.
  _clampPan(t) {
    const maxX = Math.max(0, (t.zoom * t.fitW - t.body.clientWidth) / 2);
    const maxY = Math.max(0, (t.zoom * t.fitH - t.body.clientHeight) / 2);
    t.panX = clamp(t.panX, -maxX, maxX);
    t.panY = clamp(t.panY, -maxY, maxY);
  }

  // Scroll to zoom about the cursor, which stays fixed; 1 is the tight fit.
  _onWheel(e, t) {
    e.preventDefault();
    const rect = t.body.getBoundingClientRect();
    const cx = e.clientX - (rect.left + rect.width / 2);
    const cy = e.clientY - (rect.top + rect.height / 2);
    const z0 = t.zoom;
    const z1 = clamp(
      z0 * (e.deltaY < 0 ? ZOOM_STEP : 1 / ZOOM_STEP),
      1,
      ZOOM_MAX
    );
    if (z1 === z0) return;
    // The pan that pins the cursor; in screen space, so rotation doesn't matter.
    t.panX = cx - (z1 / z0) * (cx - t.panX);
    t.panY = cy - (z1 / z0) * (cy - t.panY);
    t.zoom = z1;
    this._clampPan(t);
    this._applyTransform(t);
    this._notifyView();
  }

  _notifyView() {
    this.onViewChange?.();
  }

  // Per-camera request for the server: want=false behind another tile's
  // maximized window; a zoomed tile asks for a crop of its visible region at
  // the tile's resolution; otherwise the whole frame at tile size × dpr × zoom.
  pausedViewSpec() {
    return Object.fromEntries(this.tiles.map((t) => [t.index, { want: false }]));
  }

  getViewSpec() {
    const anyMax = this.tiles.some((t) => t.maximized);
    const dpr = window.devicePixelRatio || 1;
    const spec = {};
    for (const t of this.tiles) {
      if (anyMax && !t.maximized) {
        spec[t.index] = { want: false };
        continue;
      }
      const longEdge = Math.max(t.body.clientWidth, t.body.clientHeight);
      const crop = t.zoom > 1 ? this._visibleSensorRect(t) : null;
      const entry = { want: true, full: t.maximized || t.zoom > 1 };
      if (crop) {
        entry.crop = crop;
        entry.need = Math.max(1, Math.ceil(longEdge * dpr));
      } else {
        entry.need = Math.max(1, Math.ceil(longEdge * dpr * t.zoom));
      }
      spec[t.index] = entry;
    }
    return spec;
  }

  // The sensor rectangle visible in a tile (the inverse display transform of
  // its four corners), or null when unknown or ~the whole sensor.
  _visibleSensorRect(t) {
    const k = t.k;
    const sw = t.sensorW || t.natW;
    const sh = t.sensorH || t.natH;
    if (!k || !sw || !sh) return null;
    const bw = t.body.clientWidth;
    const bh = t.body.clientHeight;
    const { scale_x: sx, scale_y: sy, rotation_deg: deg } = displayTransform(t.cam.transform);
    const rad = -(deg * Math.PI) / 180; // inverse
    const cos = Math.cos(rad);
    const sin = Math.sin(rad);
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const [px, py] of [
      [-bw / 2, -bh / 2],
      [bw / 2, -bh / 2],
      [-bw / 2, bh / 2],
      [bw / 2, bh / 2],
    ]) {
      // Undo pan/zoom (screen space), then flip (S^-1), then rotate (R^-1).
      const dx = (px - t.panX) / t.zoom / sx;
      const dy = (py - t.panY) / t.zoom / sy;
      const lx = dx * cos - dy * sin;
      const ly = dx * sin + dy * cos;
      const i = lx / k + sw / 2;
      const j = ly / k + sh / 2;
      minX = Math.min(minX, i);
      maxX = Math.max(maxX, i);
      minY = Math.min(minY, j);
      maxY = Math.max(maxY, j);
    }
    // A small margin so small re-aims stay inside the already-sent crop.
    const mx = (maxX - minX) * 0.15;
    const my = (maxY - minY) * 0.15;
    const x = Math.max(0, Math.floor(minX - mx));
    const y = Math.max(0, Math.floor(minY - my));
    const w = Math.min(sw, Math.ceil(maxX + mx)) - x;
    const h = Math.min(sh, Math.ceil(maxY + my)) - y;
    if (w <= 0 || h <= 0) return null;
    if (x <= 0 && y <= 0 && w >= sw && h >= sh) return null; // ~whole frame
    return { x, y, w, h };
  }

  _applyTileBox(t) {
    const w = this.container.clientWidth;
    const h = this.container.clientHeight;
    const l = t.cam.layout;
    t.el.style.left = hasPos(l) ? `${Math.round(l.window_x * w)}px` : "0px";
    t.el.style.top = hasPos(l) ? `${Math.round(l.window_y * h)}px` : "0px";
    t.el.style.width = hasSize(l)
      ? `${Math.round(l.window_width * w)}px`
      : `${Math.round(w / 3)}px`;
    t.el.style.height = hasSize(l)
      ? `${Math.round(l.window_height * h)}px`
      : `${Math.round(h / 3)}px`;
    this._layoutCanvas(t);
  }

  _layoutAll() {
    if (!this.autoTile) {
      for (const t of this.tiles) this._applyTileBox(t);
    } else {
      for (const t of this.tiles) this._layoutCanvas(t);
    }
  }

  // -------------------------------------------------- window interactions

  _raise(tile) {
    tile.el.style.zIndex = String(++this._z);
  }

  // Toggle a tile between its normal geometry and filling the whole grid. Only
  // one tile is maximized at a time; cam.layout keeps the normal box so a save
  // (or restore) reflects the real geometry, not the maximized override.
  toggleMaximize(tile) {
    const next = !tile.maximized;
    if (next) {
      for (const t of this.tiles) {
        if (t !== tile && t.maximized) this._setMaximized(t, false);
      }
    }
    this._setMaximized(tile, next);
    this._raise(tile);
    this._layoutCanvas(tile);
    this._notifyView();
  }

  _setMaximized(tile, on) {
    tile.maximized = on;
    tile.el.classList.toggle("maximized", on);
    tile.maxBtn.title = on ? "Restore" : "Maximize";
  }

  // The first move/resize converts the CSS-grid auto layout into explicit
  // per-tile fractions so windows can be placed freely; a no-op once done.
  _ensureMaterialized() {
    if (!this.autoTile) return;
    const cr = this.container.getBoundingClientRect();
    for (const t of this.tiles) {
      const r = t.el.getBoundingClientRect();
      t.cam.layout = {
        window_x: (r.left - cr.left) / cr.width,
        window_y: (r.top - cr.top) / cr.height,
        window_width: r.width / cr.width,
        window_height: r.height / cr.height,
      };
    }
    this.autoTile = false;
    this.container.classList.remove("auto-tile");
    this._layoutAll();
  }

  // Drag the title bar to move the window, kept fully inside the grid.
  _onMoveStart(e, tile) {
    this._drag(e, tile, (s, dx, dy) => ({
      window_x: clamp(s.lx + dx, 0, 1 - s.lw),
      window_y: clamp(s.ly + dy, 0, 1 - s.lh),
      window_width: s.lw,
      window_height: s.lh,
    }));
  }

  // Drag an edge/corner handle to resize; `dir` combines n/s/e/w.
  _onResizeStart(e, tile, dir) {
    const MIN = 0.05;
    const started = this._drag(e, tile, (s, dx, dy) => {
      let { lx, ly, lw, lh } = s;
      if (dir.includes("e")) lw = clamp(s.lw + dx, MIN, 1 - s.lx);
      if (dir.includes("s")) lh = clamp(s.lh + dy, MIN, 1 - s.ly);
      if (dir.includes("w")) {
        lx = clamp(s.lx + dx, 0, s.lx + s.lw - MIN);
        lw = s.lx + s.lw - lx;
      }
      if (dir.includes("n")) {
        ly = clamp(s.ly + dy, 0, s.ly + s.lh - MIN);
        lh = s.ly + s.lh - ly;
      }
      return { window_x: lx, window_y: ly, window_width: lw, window_height: lh };
    });
    if (started) e.stopPropagation(); // a handle drag must not also move or select the tile
  }

  // The pointer loop for move/resize. `layoutAt(start, dx, dy)` maps the
  // pointer's travel (in grid fractions) from the start layout to the tile's
  // new one. A travel under DRAG_THRESHOLD is a click; a real drag swallows its
  // trailing click so it doesn't also select the tile. Returns whether a drag
  // started (not on a maximized tile or another button).
  _drag(e, tile, layoutAt) {
    if (e.button !== 0 || tile.maximized) return false;
    this._ensureMaterialized();
    this._raise(tile);
    const cr = this.container.getBoundingClientRect();
    const l = tile.cam.layout;
    const start = {
      lx: hasPos(l) ? l.window_x : 0,
      ly: hasPos(l) ? l.window_y : 0,
      lw: hasSize(l) ? l.window_width : 1 / 3,
      lh: hasSize(l) ? l.window_height : 1 / 3,
    };
    const { clientX: x0, clientY: y0, pointerId } = e;
    // Capture only past the drag threshold: capturing on pointerdown retargets
    // the click and dblclick to the tile, swallowing the rename and maximize
    // double-clicks.
    let moved = false;
    const onMove = (ev) => {
      if (!moved) {
        if (Math.hypot(ev.clientX - x0, ev.clientY - y0) < DRAG_THRESHOLD) return;
        moved = true;
        tile.el.setPointerCapture(pointerId);
      }
      tile.cam.layout = layoutAt(start, (ev.clientX - x0) / cr.width, (ev.clientY - y0) / cr.height);
      this._applyTileBox(tile);
    };
    const up = () => {
      tile.el.removeEventListener("pointermove", onMove);
      tile.el.removeEventListener("pointerup", up);
      tile.el.removeEventListener("pointercancel", up);
      if (moved) {
        tile.el.releasePointerCapture?.(pointerId);
        tile.suppressClick = true;
      }
    };
    tile.el.addEventListener("pointermove", onMove);
    tile.el.addEventListener("pointerup", up);
    tile.el.addEventListener("pointercancel", up);
    return true;
  }

  // ------------------------------------------------ display-param capture

  // Per-camera display state for saving: the transform and the layout fractions.
  getDisplayParams() {
    return this.tiles.map((t) => {
      const l = t.cam.layout;
      return {
        serial: t.cam.serial,
        name: t.cam.name,
        ...displayTransform(t.cam.transform),
        window_x: l.window_x,
        window_y: l.window_y,
        window_width: l.window_width,
        window_height: l.window_height,
        // ROI centering, kept current on the shared cam object by the Camera tab.
        center_x: !!t.cam.center_x,
        center_y: !!t.cam.center_y,
      };
    });
  }
}
