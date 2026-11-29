"use strict";
/*
 * Outils d'affichage communs aux vues image : plein écran, histogramme,
 * aide à la mise au point. Tout se calcule dans le navigateur sur l'image
 * AFFICHÉE (JPEG de preview ou de stack, déjà étiré) : rien côté Pi, rien
 * dans les fichiers enregistrés — comme les pages Multicam.
 *
 *   attachViewer(wrapId, imgId, { hist, focus, fullscreen, dblclick, status })
 *   status : id de la ligne d'état du mode, affichée en bas de l'image à côté
 *   de l'histogramme (plein écran compris)
 *
 * Le cadre (wrapId) reçoit une barre d'outils en surimpression ; l'image
 * (imgId) peut être un flux MJPEG, un JPEG rafraîchi ou absente (pas de src).
 */

const _css = (name) => getComputedStyle(document.body).getPropertyValue(name).trim();
const _night = () => document.body.classList.contains("night");
const _store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} },
};

// Rectangle (en px écran, relatif au cadre) où l'image est réellement
// dessinée : l'élément <img> peut être plus grand que l'image (object-fit:
// contain, bandes noires).
function imageBox(img, wrap) {
  const r = img.getBoundingClientRect(), w = wrap.getBoundingClientRect();
  const nw = img.naturalWidth, nh = img.naturalHeight;
  if (!nw || !nh || !r.width || !r.height) return null;
  const k = Math.min(r.width / nw, r.height / nh);
  const dw = nw * k, dh = nh * k;
  return { x: r.left - w.left + (r.width - dw) / 2, y: r.top - w.top + (r.height - dh) / 2, w: dw, h: dh, k, nw, nh };
}

// Image prête à être lue (chargée, non cassée, avec une source)
const imgReady = (img) => img && img.getAttribute("src") && img.complete !== false && img.naturalWidth > 0;
// Image suivante en cours de chargement (src remplacé, pas encore arrivée) :
// on garde l'histogramme précédent au lieu de l'effacer — sinon il clignote
// à chaque image quand le chargement dure (JPEG JSK de plusieurs Mo en Wi-Fi).
const imgLoading = (img) => img && img.getAttribute("src") && !imgReady(img);

// ── Histogramme ─────────────────────────────────────────────────────────
// R, V, B (+ luminance) de l'image affichée, en échelle logarithmique — le
// fond noir du ciel écraserait tout en linéaire. Courbes lissées, fondu
// additif des trois couches (le blanc apparaît où elles se superposent),
// part des pixels bouchés au noir et écrêtés au blanc. En mode nuit : une
// seule courbe de luminance dans la teinte rouge.
const _off = document.createElement("canvas");
const _offCtx = _off.getContext("2d", { willReadFrequently: true });

function computeHistogram(img) {
  const k = Math.min(1, 320 / Math.max(img.naturalWidth, img.naturalHeight));
  const w = Math.max(1, Math.round(img.naturalWidth * k)), h = Math.max(1, Math.round(img.naturalHeight * k));
  if (_off.width !== w || _off.height !== h) { _off.width = w; _off.height = h; }
  _offCtx.drawImage(img, 0, 0, w, h);
  const d = _offCtx.getImageData(0, 0, w, h).data;
  const r = new Uint32Array(256), g = new Uint32Array(256), b = new Uint32Array(256), l = new Uint32Array(256);
  let lo = 0, hi = 0, sum = 0;
  for (let i = 0; i < d.length; i += 4) {
    const R = d[i], G = d[i + 1], B = d[i + 2];
    r[R]++; g[G]++; b[B]++;
    const Y = (R * 77 + G * 150 + B * 29) >> 8;
    l[Y]++; sum += Y;
    if (R <= 1 && G <= 1 && B <= 1) lo++;
    if (R >= 254 || G >= 254 || B >= 254) hi++;
  }
  const n = d.length / 4;
  let acc = 0, median = 0;
  for (let i = 0; i < 256; i++) { acc += l[i]; if (acc >= n / 2) { median = i; break; } }
  return { r, g, b, l, n, lowPct: (100 * lo) / n, highPct: (100 * hi) / n, mean: sum / n, median };
}

function _smoothLog(ch, lmax) {
  const out = new Float32Array(256);
  for (let i = 0; i < 256; i++) {
    const a = ch[Math.max(0, i - 1)], c = ch[Math.min(255, i + 1)];
    out[i] = Math.log1p((a + 2 * ch[i] + c) / 4) / lmax;
  }
  return out;
}

function drawHistogram(canvas, h) {
  const W = Math.max(1, Math.round(canvas.clientWidth * devicePixelRatio));
  const H = Math.max(1, Math.round(canvas.clientHeight * devicePixelRatio));
  if (canvas.width !== W || canvas.height !== H) { canvas.width = W; canvas.height = H; }
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, W, H);
  if (!h) return;
  const night = _night(), dpr = devicePixelRatio;
  const top = 4 * dpr, base = H - 2 * dpr, span = base - top;

  // repères aux quarts (ombres / tons moyens / hautes lumières)
  ctx.strokeStyle = night ? "rgba(255,60,60,0.12)" : "rgba(255,255,255,0.08)";
  ctx.lineWidth = dpr;
  for (const f of [0.25, 0.5, 0.75]) {
    const x = Math.round(f * W) + 0.5;
    ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, base); ctx.stroke();
  }

  let max = 1;
  for (const ch of night ? [h.l] : [h.r, h.g, h.b]) for (let i = 2; i < 254; i++) max = Math.max(max, ch[i]);
  const lmax = Math.log1p(max);
  const layers = night
    ? [[h.l, "#ff4040"]]
    : [[h.r, "#ff5a4e"], [h.g, "#4fd88a"], [h.b, "#4f9dff"]];

  const path = (vals) => {
    ctx.beginPath();
    ctx.moveTo(0, base);
    for (let i = 0; i < 256; i++) ctx.lineTo((i / 255) * W, base - Math.min(1, vals[i]) * span);
    ctx.lineTo(W, base);
    ctx.closePath();
  };
  ctx.globalCompositeOperation = night ? "source-over" : "lighter";
  for (const [ch, col] of layers) {
    const vals = _smoothLog(ch, lmax);
    const grad = ctx.createLinearGradient(0, top, 0, base);
    grad.addColorStop(0, col + "aa");
    grad.addColorStop(1, col + "10");
    path(vals);
    ctx.fillStyle = grad;
    ctx.fill();
    ctx.lineWidth = 1.2 * dpr;
    ctx.strokeStyle = col;
    ctx.globalAlpha = 0.9;
    ctx.stroke();
    ctx.globalAlpha = 1;
  }
  ctx.globalCompositeOperation = "source-over";
  if (!night) {   // luminance : fin trait clair par-dessus
    const vals = _smoothLog(h.l, lmax);
    ctx.beginPath();
    for (let i = 0; i < 256; i++) {
      const x = (i / 255) * W, y = base - Math.min(1, vals[i]) * span;
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    }
    ctx.strokeStyle = "rgba(255,255,255,0.55)";
    ctx.lineWidth = dpr;
    ctx.stroke();
  }
  // médiane
  const xm = Math.round((h.median / 255) * W) + 0.5;
  ctx.setLineDash([3 * dpr, 3 * dpr]);
  ctx.strokeStyle = night ? "rgba(255,80,80,0.6)" : "rgba(255,255,255,0.45)";
  ctx.beginPath(); ctx.moveTo(xm, top); ctx.lineTo(xm, base); ctx.stroke();
  ctx.setLineDash([]);
  // bords bouchés / écrêtés : barre pleine hauteur, intensité selon la part
  const edge = (pct, x) => {
    if (pct < 0.05) return;
    const a = Math.min(0.9, 0.25 + pct / 5);
    ctx.fillStyle = night ? `rgba(255,60,60,${a})` : `rgba(255,190,60,${a})`;
    ctx.fillRect(x, top, 3 * dpr, span);
  };
  edge(h.lowPct, 0);
  edge(h.highPct, W - 3 * dpr);
}

const fmtPct = (p) => (p > 0 && p < 0.1 ? "< 0,1" : p.toFixed(1).replace(".", ",")) + " %";

// Histogramme permanent dans un panneau (réglage d'étirement)
function attachHistogram(canvasId, imgId, metaId) {
  const canvas = document.getElementById(canvasId), img = document.getElementById(imgId);
  const meta = metaId && document.getElementById(metaId);
  const tick = () => {
    if (canvas.offsetParent !== null && !document.hidden && !imgLoading(img)) {
      const h = imgReady(img) ? computeHistogram(img) : null;
      drawHistogram(canvas, h);
      if (meta) meta.innerHTML = h ? histMeta(h) : "";
    }
    setTimeout(tick, 800);
  };
  tick();
}

function histMeta(h) {
  const warn = (p) => (p >= 1 ? ' class="warn"' : "");
  return `<span${warn(h.lowPct)}>noir ${fmtPct(h.lowPct)}</span>` +
    `<span>médiane ${h.median}</span>` +
    `<span${warn(h.highPct)}>écrêté ${fmtPct(h.highPct)}</span>`;
}

// ── Aide à la mise au point (portée de Multicam) ───────────────────────
// Score = énergie de gradient moyenne dans une zone carrée autour du point
// visé, en ne comptant que les pixels au-dessus d'un seuil de luminance :
// le bruit du fond de ciel est ignoré, seule la netteté de l'étoile (ou du
// sujet) ciblée compte. Pic mémorisé : on tourne la molette jusqu'à revenir
// au pic. Courbe des derniers scores en plus (sens de la mise au point).
const FOCUS_LUMA_THRESHOLD = 40;
const FOCUS_CROP_FRACTION = 0.12;
const FOCUS_HISTORY = 80;

function sharpnessScore(data, w, h) {
  let sum = 0, count = 0;
  const lum = (i) => 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
  for (let y = 0; y < h - 1; y++) {
    for (let x = 0; x < w - 1; x++) {
      const i = (y * w + x) * 4;
      const L = lum(i);
      if (L < FOCUS_LUMA_THRESHOLD) continue;
      const gx = L - lum(i + 4), gy = L - lum(i + w * 4);
      sum += gx * gx + gy * gy;
      count++;
    }
  }
  return count > 0 ? sum / count : 0;
}

// ── Montage sur un cadre d'image ───────────────────────────────────────
const _viewers = [];
// Icônes en SVG : les glyphes Unicode (⛶…) manquent dans les polices du Pi
const _svg = (d) => `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;
const ICONS = {
  hist: _svg('<path d="M3 20h18"/><path d="M4 20c2-1 3-9 5-9s3 6 5 6 3-11 6-13"/>'),
  focus: _svg('<circle cx="12" cy="12" r="7"/><circle cx="12" cy="12" r="1.5" fill="currentColor"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/>'),
  fs: _svg('<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/>'),
  fsExit: _svg('<path d="M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5"/>'),
};

function attachViewer(wrapId, imgId, opts = {}) {
  const o = { hist: true, focus: false, fullscreen: true, dblclick: true, ...opts };
  const wrap = document.getElementById(wrapId), img = document.getElementById(imgId);
  const key = "viewer:" + wrapId;
  wrap.classList.add("vw");
  const tools = document.createElement("div");
  tools.className = "vw-tools";
  tools.innerHTML =
    (o.hist ? `<button data-t="hist" title="Histogramme">${ICONS.hist}</button>` : "") +
    (o.focus ? `<button data-t="focus" title="Aide à la mise au point : toucher l'image pour viser une étoile">${ICONS.focus}</button>` : "") +
    (o.fullscreen ? `<button data-t="fs" title="Plein écran (double-clic)">${ICONS.fs}</button>` : "");
  wrap.appendChild(tools);

  const v = { wrap, img, opts: o, hist: false, focus: false, timer: null, roi: { x: 0.5, y: 0.5 }, peak: 0, history: [] };
  _viewers.push(v);

  // Barre du bas : ligne d'état du mode et histogramme côte à côte
  const bottom = document.createElement("div");
  bottom.className = "vw-bottom";
  wrap.appendChild(bottom);
  if (o.status) {
    const st = document.getElementById(o.status);
    st.classList.add("vw-status");
    bottom.appendChild(st);
  }
  if (o.hist) {
    v.histBox = document.createElement("div");
    v.histBox.className = "vw-hist";
    v.histBox.hidden = true;
    v.histBox.innerHTML = `<canvas></canvas><div class="vw-meta"></div>`;
    bottom.appendChild(v.histBox);
  }
  if (o.focus) {
    v.reticle = document.createElement("canvas");
    v.reticle.className = "vw-reticle";
    v.reticle.hidden = true;
    v.focusBox = document.createElement("div");
    v.focusBox.className = "vw-focus";
    v.focusBox.hidden = true;
    v.focusBox.innerHTML = `
      <canvas class="vw-zoom" width="160" height="160"></canvas>
      <div class="vw-fread">
        <div class="vw-frow"><b class="vw-score">—</b><span class="vw-peak">pic —</span></div>
        <div class="vw-bar"><i></i></div>
        <canvas class="vw-spark"></canvas>
        <div class="vw-frow"><span class="vw-hint">Toucher l'image : viser une étoile</span><button class="vw-reset">Reset pic</button></div>
      </div>`;
    wrap.appendChild(v.reticle);
    wrap.appendChild(v.focusBox);
    v.focusBox.querySelector(".vw-reset").addEventListener("click", (e) => { e.stopPropagation(); v.peak = 0; v.history = []; });
    wrap.addEventListener("click", (e) => {
      if (!v.focus || e.target.closest(".vw-tools, .vw-focus, .vw-hist")) return;
      const box = imageBox(img, wrap);
      if (!box) return;
      const wr = wrap.getBoundingClientRect();
      const x = (e.clientX - wr.left - box.x) / box.w, y = (e.clientY - wr.top - box.y) / box.h;
      if (x < 0 || x > 1 || y < 0 || y > 1) return;
      v.roi = { x, y }; v.peak = 0; v.history = [];
    });
  }

  tools.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    e.stopPropagation();
    if (b.dataset.t === "fs") toggleFullscreen(v);
    else setTool(v, b.dataset.t, !v[b.dataset.t]);
  });
  if (o.fullscreen && o.dblclick) wrap.addEventListener("dblclick", (e) => {
    if (!e.target.closest(".vw-tools, .vw-focus, .vw-hist")) toggleFullscreen(v);
  });

  if (o.hist && _store.get(key + ":hist") === "1") setTool(v, "hist", true);
  return v;
}

function setTool(v, tool, on) {
  v[tool] = on;
  v.wrap.querySelector(`.vw-tools [data-t="${tool}"]`).classList.toggle("on", on);
  if (tool === "hist") { v.histBox.hidden = !on; _store.set("viewer:" + v.wrap.id + ":hist", on ? "1" : "0"); }
  if (tool === "focus") { v.focusBox.hidden = !on; v.reticle.hidden = !on; v.wrap.classList.toggle("vw-aim", on); v.peak = 0; v.history = []; }
  if ((v.hist || v.focus) && !v.timer) _tick(v);
}

function _tick(v) {
  v.timer = null;
  if (!v.hist && !v.focus) return;
  const visible = v.wrap.offsetParent !== null || document.fullscreenElement === v.wrap;
  if (visible && !document.hidden) {
    try {
      if (v.hist) _updateHist(v);
      if (v.focus) _updateFocus(v);
    } catch (e) { /* image en cours de remplacement : on réessaie au tour suivant */ }
  }
  v.timer = setTimeout(() => _tick(v), v.focus ? 150 : 700);
  if (v.hist && v.focus) v.histEvery = ((v.histEvery || 0) + 1) % 5;   // histo ~1/700 ms même en mode focus
}

function _updateHist(v) {
  if (v.focus && v.histEvery) return;
  if (imgLoading(v.img)) return;
  const canvas = v.histBox.querySelector("canvas"), meta = v.histBox.querySelector(".vw-meta");
  const h = imgReady(v.img) ? computeHistogram(v.img) : null;
  drawHistogram(canvas, h);
  meta.innerHTML = h ? histMeta(h) : "pas d'image";
}

function _updateFocus(v) {
  const img = v.img, box = imageBox(img, v.wrap);
  const rc = v.reticle;
  const W = v.wrap.clientWidth, H = v.wrap.clientHeight;
  if (rc.width !== W || rc.height !== H) { rc.width = W; rc.height = H; }
  const rctx = rc.getContext("2d");
  rctx.clearRect(0, 0, W, H);
  if (!imgReady(img) || !box) return;
  const size = Math.max(8, Math.round(Math.min(box.nw, box.nh) * FOCUS_CROP_FRACTION));
  const sx = Math.max(0, Math.min(box.nw - size, Math.round(v.roi.x * box.nw - size / 2)));
  const sy = Math.max(0, Math.min(box.nh - size, Math.round(v.roi.y * box.nh - size / 2)));
  if (_off.width !== size || _off.height !== size) { _off.width = size; _off.height = size; }
  _offCtx.drawImage(img, sx, sy, size, size, 0, 0, size, size);
  const score = sharpnessScore(_offCtx.getImageData(0, 0, size, size).data, size, size);
  v.peak = Math.max(v.peak, score);
  v.history.push(score);
  if (v.history.length > FOCUS_HISTORY) v.history.shift();

  const accent = _css("--accent") || "#9cf";
  const atPeak = v.peak > 0 && score >= v.peak * 0.98;
  const hot = _night() ? accent : atPeak ? "#ffb300" : "#4caf50";

  // réticule : carré aux coins marqués autour de la zone analysée
  const x = box.x + sx * box.k, y = box.y + sy * box.k, s = size * box.k, c = Math.max(6, s * 0.22);
  rctx.strokeStyle = _night() ? accent : "rgba(255,179,0,0.95)";
  rctx.lineWidth = 2;
  rctx.beginPath();
  for (const [px, py, dx, dy] of [[x, y, 1, 1], [x + s, y, -1, 1], [x, y + s, 1, -1], [x + s, y + s, -1, -1]]) {
    rctx.moveTo(px + dx * c, py); rctx.lineTo(px, py); rctx.lineTo(px, py + dy * c);
  }
  rctx.stroke();

  const zc = v.focusBox.querySelector(".vw-zoom"), zctx = zc.getContext("2d");
  zctx.imageSmoothingEnabled = false;
  zctx.drawImage(_off, 0, 0, size, size, 0, 0, zc.width, zc.height);
  v.focusBox.querySelector(".vw-score").textContent = score.toFixed(1);
  v.focusBox.querySelector(".vw-peak").textContent = "pic " + v.peak.toFixed(1);
  const bar = v.focusBox.querySelector(".vw-bar i");
  bar.style.width = (v.peak > 0 ? Math.min(100, (score / v.peak) * 100) : 0) + "%";
  bar.style.background = hot;

  // courbe des derniers scores (normalisée au pic)
  const sp = v.focusBox.querySelector(".vw-spark");
  const SW = Math.max(1, Math.round(sp.clientWidth * devicePixelRatio)), SH = Math.max(1, Math.round(sp.clientHeight * devicePixelRatio));
  if (sp.width !== SW || sp.height !== SH) { sp.width = SW; sp.height = SH; }
  const sctx = sp.getContext("2d");
  sctx.clearRect(0, 0, SW, SH);
  if (v.peak > 0 && v.history.length > 1) {
    sctx.beginPath();
    v.history.forEach((val, i) => {
      const px = (i / (FOCUS_HISTORY - 1)) * SW, py = SH - 1 - (val / v.peak) * (SH - 3);
      i ? sctx.lineTo(px, py) : sctx.moveTo(px, py);
    });
    sctx.strokeStyle = accent;
    sctx.lineWidth = 1.5 * devicePixelRatio;
    sctx.stroke();
  }
}

// ── Plein écran ─────────────────────────────────────────────────────────
// API Fullscreen quand elle existe ; sinon (iPhone) un cadre fixe qui
// recouvre la page. Écran du Pi : toujours le cadre fixe (la fenêtre occupe
// déjà l'écran, et l'API ferait afficher un message par Chromium).
const _fsApi = !["127.0.0.1", "localhost", "::1"].includes(location.hostname);
function toggleFullscreen(v) {
  const wrap = v.wrap;
  if (document.fullscreenElement === wrap) { document.exitFullscreen(); return; }
  if (wrap.classList.contains("vw-fs")) { wrap.classList.remove("vw-fs"); _fsChanged(); return; }
  if (_fsApi && wrap.requestFullscreen) wrap.requestFullscreen().catch(() => { wrap.classList.add("vw-fs"); _fsChanged(); });
  else { wrap.classList.add("vw-fs"); _fsChanged(); }
}
function _fsChanged() {
  for (const v of _viewers) {
    const on = document.fullscreenElement === v.wrap || v.wrap.classList.contains("vw-fs");
    const b = v.wrap.querySelector('.vw-tools [data-t="fs"]');
    if (b) { b.classList.toggle("on", on); b.innerHTML = on ? ICONS.fsExit : ICONS.fs; b.title = on ? "Quitter le plein écran" : "Plein écran (double-clic)"; }
  }
}
document.addEventListener("fullscreenchange", _fsChanged);
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  document.querySelectorAll(".vw-fs").forEach((w) => w.classList.remove("vw-fs"));
  _fsChanged();
});
// Changer d'onglet quitte le plein écran simulé (le vrai est quitté par l'onglet lui-même)
function exitFullscreenAll() {
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  document.querySelectorAll(".vw-fs").forEach((w) => w.classList.remove("vw-fs"));
  _fsChanged();
}

// ── Curseurs à la molette ───────────────────────────────────────────────
// Un cran = un pas du curseur, Maj = 10 pas. « change » (envoi au Pi) part
// une fois la molette arrêtée, comme au relâchement de la souris. Si le
// panneau est en train de défiler, on continue à défiler : un curseur qui
// passe sous la souris ne doit pas changer tout seul.
const WHEEL_SCROLL_HOLD_MS = 500, WHEEL_COMMIT_MS = 250, WHEEL_NOTCH_PX = 40;
let _wheelScrollAt = -1e9, _wheelEl = null, _wheelAcc = 0, _wheelTimer = null;
function _wheelCommit() {
  clearTimeout(_wheelTimer);
  const el = _wheelEl;
  _wheelEl = null; _wheelAcc = 0;
  if (el && el.dataset.wheeled) { delete el.dataset.wheeled; el.dispatchEvent(new Event("change", { bubbles: true })); }
}
document.addEventListener("wheel", (e) => {
  const el = e.target instanceof Element ? e.target.closest("input[type=range]") : null;
  const now = performance.now();
  if (!el || el.disabled || e.ctrlKey || (el !== _wheelEl && now - _wheelScrollAt < WHEEL_SCROLL_HOLD_MS)) {
    _wheelScrollAt = now;
    return;
  }
  e.preventDefault();
  if (el !== _wheelEl) { _wheelCommit(); _wheelEl = el; }
  const d = e.deltaY || e.deltaX;              // Maj + molette : Chromium passe en horizontal
  if (Math.sign(d) !== Math.sign(_wheelAcc)) _wheelAcc = 0;
  _wheelAcc += e.deltaMode ? d * WHEEL_NOTCH_PX : d;   // pavé tactile : petits pas cumulés
  if (Math.abs(_wheelAcc) >= WHEEL_NOTCH_PX) {
    const before = el.value, n = e.shiftKey ? 10 : 1;
    if (el.wheelStep) el.wheelStep(_wheelAcc < 0 ? n : -n);   // pas propre au curseur
    else if (_wheelAcc < 0) el.stepUp(n); else el.stepDown(n);   // molette vers le haut = plus
    _wheelAcc = 0;
    if (el.value !== before) { el.dataset.wheeled = "1"; el.dispatchEvent(new Event("input", { bubbles: true })); }
  }
  clearTimeout(_wheelTimer);
  _wheelTimer = setTimeout(_wheelCommit, WHEEL_COMMIT_MS);
}, { passive: false });
