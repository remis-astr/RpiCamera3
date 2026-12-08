"use strict";

const $ = (id) => document.getElementById(id);
const api = (path, opts) => fetch(path, opts).then((r) => r.json());

// ── Navigation par onglets ──────────────────────────────────────────────
function showView(view) {
  exitFullscreenAll();
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
  $("view-" + view).classList.add("active");
  if (view === "gallery") loadGallery();
  setTimeout(camPanelsRefresh, 0);   // gain/pose à jour en arrivant sur un mode
  if (view === "galaxy") galaxySync();
  if (view === "collim") collimRefresh(true);
  if (view === "polar") polarOpen();
  if (view === "network") networkRefresh(true);
  if (view === "remote") remoteRefresh();
  // L'aperçu MJPEG ne tourne que sur l'onglet Capture (le mode distant
  // surtout doit le couper : le Pi n'encode plus de JPEG pour l'écran)
  if (view === "capture") { if (!$("preview").getAttribute("src")) $("preview").src = "/preview.mjpeg?t=" + Date.now(); }
  else if (view === "remote") $("preview").removeAttribute("src");
}

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    showView(tab.dataset.view);
    tab.classList.add("active");   // après showView, qui retire l'état actif
  });
});

// ── Heure : sur le terrain (point d'accès, pas d'Internet) le Pi n'a pas de
// NTP ; la page lui passe l'heure du navigateur (réglée seulement si l'écart
// dépasse 5 s — route /system/time, comme les pages Multicam).
fetch("/system/time", { method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ epoch_ms: Date.now() }) }).catch(() => {});

// ── Mode nuit ───────────────────────────────────────────────────────────
$("night-toggle").addEventListener("click", () => {
  document.body.classList.toggle("night");
  localStorage.setItem("night", document.body.classList.contains("night") ? "1" : "0");
});
if (localStorage.getItem("night") === "1") document.body.classList.add("night");

// ── Santé ───────────────────────────────────────────────────────────────
async function refreshHealth() {
  try {
    const d = await api("/api/health");
    $("ui-name").textContent = d.ui_name;
    $("status").textContent = d.ok
      ? `Capteur ${d.sensor} / ${d.raw_mode} / rôle ${d.role}`
      : `Caméra indisponible: ${d.camera_error}`;
  } catch (e) { /* serveur occupé */ }
}
refreshHealth();
setInterval(refreshHealth, 5000);

// ── Contrôles caméra (gain / exposition) au dixième ─────────────────────
function throttledPost(path, bodyFn) {
  let pending = null;
  return (value) => {
    if (pending) clearTimeout(pending);
    pending = setTimeout(() => api(path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(bodyFn(value)),
    }), 80);
  };
}
const sendGain = throttledPost("/api/control/gain", (v) => ({ gain: Math.round(v * 10) / 10 }));
const sendExp = throttledPost("/api/control/exposure", (v) => ({ exposure_us: Math.round(v * 1000) }));

// Curseur de gain en échelle log (0-1000) : le gain effectif va de ×1 à
// ~×374 avec le HCG, une échelle linéaire écraserait tout le bas.
let gainMax = 64, gainThr = null;
const gainFromPos = (p) => Math.round(Math.pow(gainMax, p / 1000) * 10) / 10;
const posFromGain = (g) => Math.round(1000 * Math.log(Math.max(1, g)) / Math.log(gainMax));
function showGain(g) {
  $("gain-value").textContent = Number(g).toFixed(1);
  $("gain-hcg").hidden = !(gainThr && g >= gainThr);
}
$("gain-slider").addEventListener("input", (e) => {
  const v = gainFromPos(parseFloat(e.target.value)); showGain(v); sendGain(v);
});
// Molette : le curseur est logarithmique, un pas y vaut moins de 0,1 à bas gain
$("gain-slider").wheelStep = (n) => {
  const el = $("gain-slider"), g = gainFromPos(parseFloat(el.value));
  const pos = Math.round(posFromGain(Math.max(1, Math.round(g * 10 + n) / 10)));
  el.value = pos !== parseFloat(el.value) ? pos : parseFloat(el.value) + Math.sign(n);
};
$("exp-slider").addEventListener("input", (e) => {
  const v = parseFloat(e.target.value); $("exp-value").textContent = v; sendExp(v);
});

// ── Gain et pose depuis les modes (Lucky, Live, JSK, Galaxy) ─────────────
// Même caméra que l'onglet Capture (mêmes routes) : un panneau par mode,
// curseurs logarithmiques (pose de 0,1 ms à 60 s, gain ×1 → max HCG) et
// champs numériques pour une valeur exacte. Resynchronisé sur la caméra
// toutes les 2 s tant que l'onglet est affiché, sauf pendant un réglage.
const EXP_MIN_MS = 0.1, EXP_MAX_MS = 60000;
const expFromPos = (p) => EXP_MIN_MS * Math.pow(EXP_MAX_MS / EXP_MIN_MS, p / 1000);
const posFromExp = (ms) => Math.round(1000 * Math.log(Math.min(EXP_MAX_MS, Math.max(EXP_MIN_MS, ms)) / EXP_MIN_MS)
                                      / Math.log(EXP_MAX_MS / EXP_MIN_MS));
const fmtMs = (ms) => ms >= 100 ? String(Math.round(ms)) : ms >= 10 ? ms.toFixed(1) : ms.toFixed(2);
const camPanels = [];
function camPanel(prefix, view) {
  const box = $(prefix + "-cam"), id = (k) => `${prefix}-cam-${k}`;
  box.innerHTML = `
    <div class="wb-row"><span>Gain</span>
      <input type="range" id="${id("g")}" min="0" max="1000" step="1" value="0">
      <input type="number" id="${id("gv")}" min="1" step="0.1" value="1.0" inputmode="decimal"></div>
    <div class="wb-row"><span>Pose</span>
      <input type="range" id="${id("e")}" min="0" max="1000" step="1" value="500">
      <input type="number" id="${id("ev")}" min="0.01" max="120000" step="0.1" value="100" inputmode="decimal"></div>
    <p class="pa-note" id="${id("n")}">Pose en ms · même caméra que Capture</p>`;
  let until = 0;                                   // pas de resynchro pendant un réglage
  const touch = () => { until = Date.now() + 2500; };
  const note = (g, ms) => {
    $(id("n")).textContent = `Pose ${fmtMs(ms)} ms (${(1000 / Math.max(ms, 0.01)).toFixed(ms < 1000 ? 0 : 2)} i/s max)`
      + (gainThr && g >= gainThr ? " · HCG" : "");
  };
  const setGain = (g, send) => {
    g = Math.min(gainMax, Math.max(1, Math.round(g * 10) / 10));
    $(id("g")).value = posFromGain(g);
    if (document.activeElement !== $(id("gv")) || !send) $(id("gv")).value = g.toFixed(1);
    if (send) { touch(); sendGain(g); }
    note(g, parseFloat($(id("ev")).value) || 0);
  };
  const setExp = (ms, send) => {
    ms = Math.min(120000, Math.max(0.01, Math.round(ms * 100) / 100));
    $(id("e")).value = posFromExp(ms);
    if (document.activeElement !== $(id("ev")) || !send) $(id("ev")).value = fmtMs(ms);
    if (send) { touch(); sendExp(ms); }
    note(parseFloat($(id("gv")).value) || 1, ms);
  };
  $(id("g")).addEventListener("input", (e) => setGain(gainFromPos(parseFloat(e.target.value)), true));
  $(id("e")).addEventListener("input", (e) => setExp(Math.round(expFromPos(parseFloat(e.target.value)) * 100) / 100, true));
  $(id("gv")).addEventListener("change", (e) => { setGain(parseFloat(e.target.value) || 1, true); e.target.value = (Math.min(gainMax, Math.max(1, Math.round((parseFloat(e.target.value) || 1) * 10) / 10))).toFixed(1); });
  $(id("ev")).addEventListener("change", (e) => { const ms = parseFloat(e.target.value); if (ms > 0) { setExp(ms, true); e.target.value = fmtMs(Math.min(120000, Math.max(0.01, ms))); } });
  ["gv", "ev"].forEach((k) => $(id(k)).addEventListener("input", touch));
  const panel = {
    view,
    sync(s) {
      if (Date.now() < until) return;
      $(id("gv")).max = gainMax;
      setGain(s.gain, false); setExp(s.exposure_ms, false);
    },
  };
  camPanels.push(panel);
  return panel;
}
async function camPanelsRefresh() {
  const shown = camPanels.filter((p) => $("view-" + p.view).classList.contains("active"));
  if (!shown.length) return;
  try {
    const s = await api("/api/control/status");
    if (s && s.gain != null) {
      gainMax = s.gain_max || gainMax; gainThr = s.hcg_threshold;
      shown.forEach((p) => p.sync(s));
    }
  } catch (e) {}
}
setInterval(camPanelsRefresh, 2000);

// ── Ciel : plate solving (Capture, JSK), tracé sur l'image ───────────────
// Une seule résolution, partagée par Capture et JSK (même caméra fixe). Le
// serveur renvoie le tracé à l'heure actuelle en coordonnées 0-1 de
// l'image ; il est dessiné en SVG par-dessus l'aperçu ou l'image JSK (le flux
// n'est pas touché), rafraîchi toutes les 20 s (rotation du ciel).
const skyStore = { get: (k, d) => { try { return localStorage.getItem(k) ?? d; } catch (e) { return d; } },
                   set: (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} } };
let skyData = null;
const hms = (deg) => { const h = ((deg % 360) + 360) % 360 / 15; const m = (h % 1) * 60;
  return `${Math.floor(h)}h${String(Math.floor(m)).padStart(2, "0")}m${String(Math.round((m % 1) * 60)).padStart(2, "0")}s`; };
const dms = (deg) => { const a = Math.abs(deg), m = (a % 1) * 60;
  return `${deg < 0 ? "−" : "+"}${Math.floor(a)}°${String(Math.floor(m)).padStart(2, "0")}′`; };
function skyText(r) {
  if (!r || !r.solved) return r && r.message ? r.message : "";
  return `AD ${hms(r.ra)} · Déc ${dms(r.dec)} · champ ${Math.round(r.fov_deg)}° · ${Math.round(r.scale_arcsec)}″/px · `
    + `${r.matches} étoiles (${r.frames} image${r.frames > 1 ? "s" : ""}, ${r.solve_s} s)`
    + (r.stale ? " — ⚠ autre mode capteur : tracé masqué, résoudre à nouveau" : "");
}
const skyLayers = [];
// Un calque SVG sur une image ; prefix : ids des contrôles (« sky » Capture, « jsk-sky » JSK)
function skyLayer(wrapId, imgId, prefix) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.classList.add("sky-svg");
  $(wrapId).appendChild(svg);
  const show = $(prefix + "-show"), wide = $(prefix + "-wide");
  show.checked = skyStore.get("sky:show:" + prefix, "1") === "1";
  wide.checked = skyStore.get("sky:wide", "1") === "1";
  const layer = {
    prefix,
    draw() {
      const box = imageBox($(imgId), $(wrapId));
      const on = show.checked && skyData && skyData.lines && box;
      svg.style.display = on ? "" : "none";
      if (!on) return;
      Object.assign(svg.style, { left: box.x + "px", top: box.y + "px", width: box.w + "px", height: box.h + "px" });
      svg.setAttribute("viewBox", `0 0 ${box.w} ${box.h}`);
      const X = (v) => (v * box.w).toFixed(1), Y = (v) => (v * box.h).toFixed(1);
      const esc = (t) => String(t).replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
      const parts = skyData.lines.map((seg) => `<polyline points="${seg.map(([x, y]) => X(x) + "," + Y(y)).join(" ")}"/>`);
      for (const [x, y, t] of skyData.names) parts.push(`<text class="cn" x="${X(x)}" y="${Y(y)}" text-anchor="middle">${esc(t)}</text>`);
      for (const [cls, list, r] of [["st", skyData.stars, 2.5], ["ob", skyData.objects, 5]])
        for (const [x, y, t] of list) parts.push(`<circle class="${cls}" cx="${X(x)}" cy="${Y(y)}" r="${r}"/>`
          + `<text class="${cls}" x="${(x * box.w + r + 3).toFixed(1)}" y="${(y * box.h - r - 2).toFixed(1)}">${esc(t)}</text>`);
      svg.innerHTML = parts.join("");
    },
  };
  show.addEventListener("change", () => { skyStore.set("sky:show:" + prefix, show.checked ? "1" : "0"); layer.draw(); });
  wide.addEventListener("change", () => { skyStore.set("sky:wide", wide.checked ? "1" : "0");
    skyLayers.forEach((l) => { $(l.prefix + "-wide").checked = wide.checked; }); });
  $(prefix + "-forget").addEventListener("click", async () => {
    await api("/api/sky", { method: "DELETE" }); skyData = null; skyShowResult(""); skyDrawAll();
  });
  new ResizeObserver(() => layer.draw()).observe($(wrapId));
  $(imgId).addEventListener("load", () => layer.draw());
  skyLayers.push(layer);
  return layer;
}
function skyDrawAll() { skyLayers.forEach((l) => l.draw()); }
function skyShowResult(text) {
  skyLayers.forEach((l) => { $(l.prefix + "-res").textContent = text; $(l.prefix + "-forget").hidden = !skyData; });
}
async function skyRefresh() {
  try {
    const r = await api("/api/sky/overlay");
    skyData = r.solved ? r : null;
    if (r.solved) skyShowResult(skyText(r)); else skyLayers.forEach((l) => { $(l.prefix + "-forget").hidden = true; });
    skyDrawAll();
  } catch (e) {}
}
// Résoudre : Capture pose de nouvelles images RAW ; JSK résout son empilement affiché
async function skySolve(prefix, path) {
  const btn = $(prefix + "-solve");
  btn.disabled = true;
  $(prefix + "-res").textContent = path.includes("jsk") ? "Résolution de l'empilement…" : "Pose et résolution…";
  try {
    const r = await api(path, { method: "POST", headers: { "Content-Type": "application/json" },
                                body: JSON.stringify({ wide: $(prefix + "-wide").checked }) });
    if (r.solved) { await skyRefresh(); $(prefix + "-res").textContent = skyText(r); }
    else $(prefix + "-res").textContent = r.error ? "⚠ " + r.error : "✗ " + r.message;
  } catch (e) { $(prefix + "-res").textContent = "⚠ " + e; }
  btn.disabled = false;
}
$("jsk-sky-mp4").checked = skyStore.get("sky:jsk-mp4", "1") === "1";
$("jsk-sky-mp4").addEventListener("change", (e) => skyStore.set("sky:jsk-mp4", e.target.checked ? "1" : "0"));
skyLayer("preview-wrap", "preview", "sky");
skyLayer("jsk-wrap", "jsk-image", "jsk-sky");
$("sky-solve").addEventListener("click", () => skySolve("sky", "/api/sky/solve"));
$("jsk-sky-solve").addEventListener("click", () => skySolve("jsk-sky", "/api/jsk/solve"));
setInterval(() => {
  if ($("view-capture").classList.contains("active") || $("view-jsk").classList.contains("active")) skyRefresh();
}, 20000);
skyRefresh(); setTimeout(skyDrawAll, 2000);

// ── Balance des blancs (gains ISP rouge/bleu, au centième) ─────────────
// Curseur pour le gros réglage, champ numérique pour le fin (flèches ou
// saisie, pas de 0,01) : les deux restent synchronisés.
const wbClamp = (v) => Math.min(8, Math.max(0.1, Math.round(v * 100) / 100));
const sendWB = throttledPost("/api/control/wb", () => ({
  red: wbClamp(parseFloat($("wb-r-v").value) || 1),
  blue: wbClamp(parseFloat($("wb-b-v").value) || 1),
}));
[["wb-r", "wb-r-v"], ["wb-b", "wb-b-v"]].forEach(([s, v]) => {
  $(s).addEventListener("input", (e) => { $(v).value = wbClamp(parseFloat(e.target.value)).toFixed(2); sendWB(); });
  $(v).addEventListener("input", (e) => {
    const x = parseFloat(e.target.value);
    if (!Number.isFinite(x) || x < 0.1 || x > 8) return;   // saisie en cours ou hors plage
    $(s).value = wbClamp(x); sendWB();
  });
  $(v).addEventListener("change", (e) => {                 // validation : borne et arrondit
    const x = wbClamp(parseFloat(e.target.value) || 1);
    e.target.value = x.toFixed(2); $(s).value = x; sendWB();
  });
});

// ── Réglages ISP (flux main : aperçu, PNG, MP4, AllSky ; pas le RAW) ────
const ISP_DEFAULTS = { contrast: 1, sharpness: 1, saturation: 1, brightness: 0, noise_reduction: 1 };
const ispEls = () => document.querySelectorAll("[data-isp]");
const ispVal = (el) => (el.tagName === "SELECT" ? parseInt(el.value) : Math.round(parseFloat(el.value) * 100) / 100);
function showIsp(isp) {
  if (!isp) return;
  ispEls().forEach((el) => {
    const v = isp[el.dataset.isp];
    if (v == null) return;
    if (el.tagName === "INPUT" && v > parseFloat(el.max)) el.max = v;   // valeur hors de la plage du curseur
    el.value = v;
    const out = $(el.id + "-v");
    if (out) out.textContent = Number(v).toFixed(el.dataset.isp === "brightness" ? 2 : 1);
  });
}
const sendIsp = throttledPost("/api/control/isp", () =>
  Object.fromEntries([...ispEls()].map((el) => [el.dataset.isp, ispVal(el)])));
ispEls().forEach((el) => el.addEventListener(el.tagName === "SELECT" ? "change" : "input", () => {
  const out = $(el.id + "-v");
  if (out) out.textContent = Number(el.value).toFixed(el.dataset.isp === "brightness" ? 2 : 1);
  sendIsp();
}));
$("isp-reset").addEventListener("click", () => { showIsp(ISP_DEFAULTS); sendIsp(); });

// ── Mode capteur et fenêtre crop ────────────────────────────────────────
// Les modes crop du capteur ont une fenêtre déplaçable sur toute la
// matrice (décalage depuis le centre, en px natifs). Sur l'aperçu, un
// rectangle tracé devient la fenêtre libre du capteur (mode roi, driver
// récent) ou à défaut le plus petit crop qui le contient, centré dessus ;
// en crop, un simple clic recentre la fenêtre sur ce point.
let camSt = null;
const modeInfo = (name) => camSt && camSt.raw_modes_info.find((m) => m.name === name);
const fpsText = (f) => (f ? ` · ≤ ${f >= 100 ? Math.round(f) : f.toFixed(1)} i/s` : "");
// Taille de fenêtre libre alignée comme le fera le driver, et sa cadence estimée
function roiPreview(w, h) {
  const [mw, mh] = camSt.roi_min, [sw, sh] = camSt.roi_step, [fw, fh] = camSt.sensor_size;
  const al = (v, lo, st, hi) => Math.min(lo + Math.round((Math.max(lo, Math.min(hi, v)) - lo) / st) * st, hi - (hi - lo) % st);
  const rw = al(w, mw, sw, fw), rh = al(h, mh, sh, fh);
  const t = camSt.crop_timing;
  let fps = null;
  if (t) {
    const hmax = camSt.crop_fast ? Math.max(t.hmax_floor, Math.ceil(t.hmax * rw / t.full_width)) : t.hmax;
    fps = t.clock_hz / (hmax * (rh + t.vblank_lines));
  }
  return { w: rw, h: rh, fps };
}
function modeLabel(m) {
  if (m.roi) return `Zone libre ${m.width}×${m.height}`;
  if (m.sensor_crop) return `Crop ${m.width}×${m.height}`;
  return m.binned ? `Plein champ, binning 2×2 (${m.width}×${m.height})` : `Plein champ natif (${m.width}×${m.height})`;
}
function showCamStatus(s) {
  if (!s || s.error) { $("cam-mode-info").textContent = s && s.error ? "⚠ " + s.error : ""; return; }
  camSt = s;
  const sel = $("cam-mode");
  const labels = s.raw_modes_info.map(modeLabel);
  if ([...sel.options].map((o) => o.text).join() !== labels.join()) {
    sel.innerHTML = "";
    s.raw_modes_info.forEach((m, i) => sel.add(new Option(labels[i], m.name)));
  }
  sel.value = s.raw_mode;
  const m = modeInfo(s.raw_mode);
  $("crop-center").disabled = !m.sensor_crop;
  const [ox, oy] = s.crop_offset;
  const sgn = (v) => (v > 0 ? "+" : "") + v;
  $("cam-mode-info").textContent = (m.sensor_crop ? `Fenêtre décalée de X ${sgn(ox)} / Y ${sgn(oy)} px depuis le centre` : "")
    + fpsText(m.fps_max);
  $("crop-fast-wrap").hidden = !s.roi_available;
  $("hdr-wrap").hidden = !s.hdr_available;
  $("hdr").checked = s.hdr;
  $("hdr").disabled = !!m.sensor_crop;
  // en ClearHDR, pas de crop : les modes crop/zone sont grisés dans le menu
  for (const o of $("cam-mode").options) o.disabled = s.hdr && !!(modeInfo(o.value) || {}).sensor_crop;
  $("crop-tools").hidden = !s.crop_movable || s.hdr;
  $("crop-fast").checked = s.crop_fast;
  if (s.orientation != null) $("cam-orient").value = String(s.orientation);
  showIsp(s.isp);
  for (const [id, k] of [["wb-r", "wb_red"], ["wb-b", "wb_blue"]]) {
    $(id).value = s[k];
    if (document.activeElement !== $(id + "-v")) $(id + "-v").value = Number(s[k]).toFixed(2);
  }
  gainMax = s.gain_max || 64; gainThr = s.hcg_threshold;
  $("gain-slider").value = posFromGain(s.gain); showGain(s.gain);
  $("gain-zone").hidden = !gainThr;
  if (gainThr) {
    $("gain-zone").style.setProperty("--hcg-pos", posFromGain(gainThr) / 10 + "%");
    $("gain-zone-hcg").textContent = `HCG ≥ ×${gainThr}`;
  }
  $("as-maxgain").max = Math.floor(gainMax);
  $("exp-slider").value = s.exposure_ms; $("exp-value").textContent = Math.round(s.exposure_ms);
}
async function camPost(path, body) {
  $("cam-mode-info").textContent = "Relance du flux caméra…";
  const r = await api("/api/control/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  showCamStatus(r);
  $("preview").src = "/preview.mjpeg?t=" + Date.now();   // nouvelle taille d'image
  return r;
}
api("/api/control/status").then(showCamStatus).catch(() => {});
$("cam-mode").addEventListener("change", () => camPost("mode", { name: $("cam-mode").value }));
$("crop-center").addEventListener("click", () => camPost("crop", { x: 0, y: 0 }));
$("cam-orient").addEventListener("change", (e) => camPost("orientation", { orientation: parseInt(e.target.value) }));
$("crop-fast").addEventListener("change", (e) => camPost("crop_fast", { enabled: e.target.checked }));
$("hdr").addEventListener("change", (e) => {
  $("cam-mode-info").textContent = "Réouverture de la caméra…";
  camPost("hdr", { enabled: e.target.checked });
});

let cropDrawing = false, cropStart = null;
$("crop-draw").addEventListener("click", () => {
  cropDrawing = !cropDrawing;
  $("crop-draw").classList.toggle("on", cropDrawing);
  $("preview-wrap").classList.toggle("crop-drawing", cropDrawing);
});
(() => {
  const wrap = $("preview-wrap"), img = $("preview");
  const rect = document.createElement("div");
  rect.id = "crop-rect";
  wrap.appendChild(rect);
  const local = (e) => { const w = wrap.getBoundingClientRect(); return { x: e.clientX - w.left, y: e.clientY - w.top }; };
  wrap.addEventListener("pointerdown", (e) => {
    if (!cropDrawing || !camSt) return;
    e.preventDefault();
    wrap.setPointerCapture(e.pointerId);
    cropStart = local(e);
  });
  wrap.addEventListener("pointermove", (e) => {
    if (!cropStart) return;
    const p = local(e);
    Object.assign(rect.style, { display: "block",
      left: Math.min(p.x, cropStart.x) + "px", top: Math.min(p.y, cropStart.y) + "px",
      width: Math.abs(p.x - cropStart.x) + "px", height: Math.abs(p.y - cropStart.y) + "px" });
    const box = imageBox(img, wrap);
    if (camSt.roi_available && box) {
      const cur = modeInfo(camSt.raw_mode);
      const k = (cur.sensor_crop ? 1 : camSt.sensor_size[0] / box.nw) / box.k;
      const r = roiPreview(Math.abs(p.x - cropStart.x) * k, Math.abs(p.y - cropStart.y) * k);
      $("cam-mode-info").textContent = `Zone ${r.w}×${r.h}` + fpsText(r.fps);
    }
  });
  wrap.addEventListener("pointerup", (e) => {
    if (!cropStart) return;
    const a = cropStart, b = local(e);
    cropStart = null;
    rect.style.display = "none";
    const box = imageBox(img, wrap);
    if (!box) return;
    // écran → pixels de l'image affichée → pixels natifs depuis le centre
    const cur = modeInfo(camSt.raw_mode);
    const [sw, sh] = camSt.sensor_size;
    const scale = cur.sensor_crop ? 1 : sw / box.nw;
    const toImg = (p) => ({ x: (p.x - box.x) / box.k, y: (p.y - box.y) / box.k });
    const ia = toImg(a), ib = toImg(b);
    const cx = (ia.x + ib.x) / 2, cy = (ia.y + ib.y) / 2;
    const [ox, oy] = camSt.crop_offset;
    const off = cur.sensor_crop
      ? { x: Math.round(ox + cx - box.nw / 2), y: Math.round(oy + cy - box.nh / 2) }
      : { x: Math.round(cx * scale - sw / 2), y: Math.round(cy * scale - sh / 2) };
    const rw = Math.abs(ib.x - ia.x) * scale, rh = Math.abs(ib.y - ia.y) * scale;
    let target;
    if (Math.abs(b.x - a.x) < 8 && Math.abs(b.y - a.y) < 8) {
      // simple clic : recentre le crop courant (sans effet en plein champ)
      if (!cur.sensor_crop) { $("cam-mode-info").textContent = "Tracer un rectangle pour choisir la zone"; return; }
      target = cur;
    } else if (camSt.roi_available) {
      // fenêtre libre : exactement la zone tracée (alignée par le driver)
      $("cam-mode-info").textContent = "Réouverture de la caméra…";
      camPost("roi", { x: off.x, y: off.y, width: Math.round(rw), height: Math.round(rh) });
      return;
    } else {
      target = camSt.raw_modes_info.filter((m) => m.sensor_crop && !m.roi && m.width >= rw && m.height >= rh)
        .sort((m, n) => m.width * m.height - n.width * n.height)[0];
      if (!target) { $("cam-mode-info").textContent = "Zone plus grande que le plus grand crop : restez en plein champ"; return; }
    }
    camPost("crop", { x: off.x, y: off.y, mode: target.name });
  });
})();

// ── Capture photo ───────────────────────────────────────────────────────
document.querySelectorAll("[data-capture]").forEach((b) => {
  b.addEventListener("click", async () => {
    b.disabled = true;
    try {
      const r = await fetch("/api/capture/" + b.dataset.capture);
      $("rec-status").textContent = r.ok ? "Photo enregistrée" : "⚠ " + ((await r.json().catch(() => ({}))).error || `erreur ${r.status}`);
    }
    finally { b.disabled = false; }
  });
});

// ── Enregistrement (vidéo / timelapse / allsky / stop) ──────────────────
document.querySelectorAll("[data-rec]").forEach((b) => {
  b.addEventListener("click", () => startRecording(b.dataset.rec));
});
async function startRecording(kind) {
  const duration = parseFloat($("rec-duration").value) || 30;
  let res;
  if (kind === "stop") res = await api("/api/record/stop", { method: "POST" });
  else {
    let path, body;
    if (kind === "video-ser") { path = "/api/record/video"; body = { format: "ser", duration_s: duration, bits: parseInt($("ser-bits").value) || 0 }; }
    else if (kind === "video-mp4") { path = "/api/record/video"; body = { format: "mp4", duration_s: duration, video_width: parseInt($("mp4-width").value) || 0, timestamp: $("mp4-stamp").checked }; }
    else if (kind === "timelapse") {
      path = "/api/record/timelapse";
      body = { interval_s: parseFloat($("tl-interval").value) || 30, max_frames: Math.max(0, parseInt($("tl-max").value) || 0),
               duration_s: (parseFloat($("tl-duration").value) || 0) * 60,
               save_jpeg: $("tl-jpeg").checked, save_fits: $("tl-fits").checked };
      if (!body.save_jpeg && !body.save_fits) { $("rec-status").textContent = "⚠ Cocher JPEG et/ou FITS"; return; }
    }
    else if (kind === "allsky") { path = "/api/record/allsky"; body = allskyParams(parseFloat($("as-interval").value) || 30); }
    res = await api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }
  $("rec-status").textContent = res.error ? "⚠ " + res.error : res.ser ? serText(res.ser) : JSON.stringify(res);
}
function serText(v) {
  const st = { recording: "● SER", flushing: "⏳ SER, écriture du tampon", done: "SER terminé", error: "⚠ SER" }[v.state] || v.state;
  let t = `${st} : ${v.captured} images (${v.width}×${v.height}, ${v.bits} bits)`;
  if (v.fps) t += ` · ${v.fps} i/s`;
  t += v.dropped ? ` · ⚠ ${v.dropped} perdues` : " · 0 perdue";
  if (v.state === "recording" || v.state === "flushing") t += ` · tampon ${v.buffer_used}/${v.buffer_frames}`;
  else t += ` · ${v.size_mb} Mo${v.write_mbps ? `, ${v.write_mbps} Mo/s` : ""}`;
  if (v.stop_reason && v.state !== "recording") t += ` (${v.stop_reason})`;
  if (v.error) t += ` — ${v.error}`;
  return t + ` → ${v.filename}`;
}
async function refreshSerEstimate() {
  try {
    const e = await api(`/api/record/ser/estimate?bits=${parseInt($("ser-bits").value) || 0}`);
    $("ser-estimate").textContent = `SER ${e.width}×${e.height} ${e.bits} bits · ≤ ${e.fps} i/s, ${e.in_mbps} Mo/s · tampon RAM ${e.buffer_frames} images` +
      (e.buffer_s != null ? ` (${e.buffer_s} s)` : "");
  } catch (err) {}
}
$("ser-bits").addEventListener("change", refreshSerEstimate);
function allskyParams(interval) {
  const num = (id) => parseFloat($(id).value) || 0;
  return {
    interval_s: interval, duration_s: num("as-duration") * 60,
    gain_mode: $("as-gain-mode").value, mean_target: num("as-target") / 100,
    mean_threshold: num("as-thr") / 100, max_gain: num("as-maxgain") || 64,
    exposure_ms: num("as-expo"), stack_count: Math.max(1, Math.round(num("as-stack"))),
    stretch: $("as-stretch").checked, save_fits: $("as-fits").checked,
    video: $("as-video").checked, video_fps: Math.round(num("as-fps")) || 25,
    cleanup_jpegs: $("as-cleanup").checked, timestamp: $("as-stamp").checked,
    constellations: $("as-sky").checked,
  };
}
async function refreshRecStatus() {
  try {
    const s = await api("/api/record/status");
    if (s.kind === "ser" && s.ser) { $("rec-status").textContent = serText(s.ser); return; }
    if (s.active || (s.kind === "allsky" && s.video)) {
      let t = (s.active ? "● enreg. " : "terminé : ") + `${s.frames || 0} vues`;
      if (s.kind === "allsky") {
        t += ` · gain ${s.gain}` + (s.mean != null ? ` · luminosité ${Math.round(s.mean * 100)} % (cible ${Math.round(s.target * 100)} %)` : "");
        const k = s.sky;
        if (k) t += k.calibrated ? ` · ✦ ciel résolu (${k.fov_deg}°, ${k.stars} étoiles)`
                                 : k.busy ? " · ✦ résolution du ciel…" : k.tries ? ` · ✦ ciel non résolu (${k.tries} essai(s))` : "";
        const v = s.video;
        if (v) t += v.running ? " · 🎞 assemblage de la vidéo…" : v.ok ? ` · 🎞 vidéo ${v.frames} vues, ${v.seconds} s` + (v.sky ? ` (${v.sky})` : "") : ` · ⚠ vidéo : ${v.error}`;
      } else if (s.gain) t += ` gain ${s.gain}`;
      if (s.session_id) t += ` [${s.session_id}]`;
      $("rec-status").textContent = t;
    }
  } catch (e) {}
}
// Vidéo d'une séquence AllSky passée (autre cadence, ou séquence sans vidéo)
async function loadAllskySessions() {
  try {
    const d = await api("/api/gallery/sessions/allsky");
    $("as-session").innerHTML = d.sessions.length
      ? d.sessions.map((x) => `<option value="${x.session_id}">${x.session_id} — ${x.frames} vues</option>`).join("")
      : '<option value="">aucune séquence</option>';
  } catch (e) {}
}
$("as-opts").addEventListener("toggle", () => { if ($("as-opts").open) loadAllskySessions(); });
$("as-assemble").addEventListener("click", async () => {
  const sid = $("as-session").value;
  if (!sid) return;
  $("rec-status").textContent = `🎞 assemblage de ${sid}…`;
  const r = await api("/api/record/allsky/video", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sid, video_fps: Math.round(parseFloat($("as-fps").value)) || 25,
                           cleanup_jpegs: $("as-cleanup").checked, constellations: $("as-sky").checked }) });
  $("rec-status").textContent = r.error ? "⚠ " + r.error : `🎞 vidéo ${r.frames} vues (${r.seconds} s)` + (r.sky ? ` — ${r.sky}` : "") + ` → ${r.path}`;
  loadAllskySessions();
});
setInterval(refreshRecStatus, 2000);
refreshSerEstimate(); setInterval(refreshSerEstimate, 5000);

// ── Galerie ─────────────────────────────────────────────────────────────
$("gallery-cat").addEventListener("change", () => { galleryPoses = null; loadGallery(); });
// Poses brutes : une carte par séquence ; « Voir » ouvre ses poses
let galleryPoses = null;   // rel de la séquence ouverte, ou null
async function loadGallery() {
  const cat = $("gallery-cat").value;
  if (cat === "poses") return loadPoseSessions();
  try {
    const [d, disk] = await Promise.all([api("/api/gallery/list/" + cat), api("/api/gallery/disk")]);
    $("disk-usage").textContent = `${disk.free_gb} Go libres / ${disk.total_gb} Go (${disk.used_pct}%)`;
    const grid = $("gallery-grid");
    grid.innerHTML = "";
    if (!d.items.length) { grid.innerHTML = "<p style='color:var(--dim)'>Aucun fichier</p>"; return; }
    for (const it of d.items) {
      const fileUrl = "/api/gallery/file?rel=" + encodeURIComponent(it.rel);
      const thumb = (it.type === "png" || it.type === "jpg" || it.type === "jpeg")
        ? `<img src="${fileUrl}" loading="lazy">` : `<div class="meta" style="aspect-ratio:4/3;display:flex;align-items:center;justify-content:center">${it.type.toUpperCase()}</div>`;
      const el = document.createElement("div");
      el.className = "gitem";
      el.innerHTML = `${thumb}<div class="meta"><a href="${fileUrl}" download="${it.name}">${it.name}</a><br>${it.size_mb} Mo` +
        `<button class="gdel" title="Supprimer ce fichier">Supprimer</button></div>`;
      el.querySelector(".gdel").addEventListener("click", (e) => galleryDelete(e.currentTarget, it, el));
      grid.appendChild(el);
    }
  } catch (e) { $("gallery-grid").innerHTML = "<p style='color:var(--dim)'>Galerie indisponible</p>"; }
}

function showDisk(disk) { $("disk-usage").textContent = `${disk.free_gb} Go libres / ${disk.total_gb} Go (${disk.used_pct}%)`; }
async function loadPoseSessions() {
  const grid = $("gallery-grid");
  try {
    api("/api/gallery/disk").then(showDisk).catch(() => {});
    if (galleryPoses) return loadPoseFiles(galleryPoses);
    const d = await api("/api/gallery/poses");
    grid.innerHTML = "";
    if (!d.sessions.length) { grid.innerHTML = "<p style='color:var(--dim)'>Aucune séquence (case « Enregistrer les poses brutes » de Live Stack ou Galaxy)</p>"; return; }
    for (const ss of d.sessions) {
      const el = document.createElement("div");
      el.className = "gitem gseq";
      const zip = "/api/gallery/poses/zip?rel=" + encodeURIComponent(ss.rel);
      el.innerHTML = `<div class="gseq-head">📁 ${ss.name}</div><div class="meta">${ss.frames} poses · ${ss.size_mb} Mo` +
        (ss.recording ? " · <b>enregistrement en cours</b>" : "") +
        `<button class="gdel gopen">Voir les poses</button>` +
        `<a class="gdel" href="${zip}" download="${ss.name}.zip">Télécharger (.zip)</a>` +
        (ss.recording ? "" : `<button class="gdel gkill" title="Supprimer toute la séquence">Supprimer la séquence</button>`) + `</div>`;
      el.querySelector(".gopen").addEventListener("click", () => { galleryPoses = ss.rel; loadPoseFiles(ss.rel); });
      el.querySelector(".gkill")?.addEventListener("click", (e) =>
        galleryDelete(e.currentTarget, ss, el, "/api/gallery/poses?rel=", "Supprimer la séquence"));
      grid.appendChild(el);
    }
  } catch (e) { grid.innerHTML = "<p style='color:var(--dim)'>Galerie indisponible</p>"; }
}
async function loadPoseFiles(rel) {
  const grid = $("gallery-grid");
  const d = await api("/api/gallery/poses/files?rel=" + encodeURIComponent(rel));
  grid.innerHTML = "";
  const back = document.createElement("div");
  back.className = "gseq-back";
  back.innerHTML = `<button class="btn">← Séquences</button> <span>${rel.split("/").pop()} — ${(d.items || []).length} poses</span>`;
  back.querySelector("button").addEventListener("click", () => { galleryPoses = null; loadPoseSessions(); });
  grid.appendChild(back);
  if (d.error) { galleryPoses = null; return loadPoseSessions(); }
  for (const it of d.items) {
    const fileUrl = "/api/gallery/file?rel=" + encodeURIComponent(it.rel);
    const el = document.createElement("div");
    el.className = "gitem";
    el.innerHTML = `<div class="meta" style="aspect-ratio:4/3;display:flex;align-items:center;justify-content:center">FITS</div>` +
      `<div class="meta"><a href="${fileUrl}" download="${it.name}">${it.name}</a><br>${it.size_mb} Mo` +
      `<button class="gdel" title="Supprimer cette pose">Supprimer</button></div>`;
    el.querySelector(".gdel").addEventListener("click", (e) => galleryDelete(e.currentTarget, it, el));
    grid.appendChild(el);
  }
}

// Suppression en deux appuis (pas de boîte de dialogue, kiosk tactile) :
// le premier arme le bouton 3 s, le second supprime.
async function galleryDelete(btn, it, el, url = "/api/gallery/file?rel=", label = "Supprimer") {
  if (!btn.classList.contains("armed")) {
    btn.classList.add("armed"); btn.textContent = "Confirmer ?";
    setTimeout(() => { btn.classList.remove("armed"); btn.textContent = label; }, 3000);
    return;
  }
  btn.disabled = true;
  const r = await fetch(url + encodeURIComponent(it.rel), { method: "DELETE" });
  if (r.ok) {
    el.remove();
    api("/api/gallery/disk").then((d) => { $("disk-usage").textContent = `${d.free_gb} Go libres / ${d.total_gb} Go (${d.used_pct}%)`; }).catch(() => {});
  } else {
    btn.disabled = false; btn.classList.remove("armed");
    btn.textContent = "⚠ " + ((await r.json().catch(() => ({}))).error || `erreur ${r.status}`);
  }
}

// ── Explorateur de fichiers (commun aux modes) ─────────────────────────
// pickFile({title, exts, dirs}) → Promise<{ref, name, dir, count} | null>
// exts : extensions acceptées ; dirs : on peut aussi choisir un dossier
// (dossier de poses FITS/DNG du Live Stack). Le dernier emplacement est
// mémorisé par type de fichier.
const Picker = { resolve: null, opts: null, root: "storage", path: "" };
function pickFile(opts) {
  Picker.opts = opts;
  const key = "picker:" + opts.exts.join(",");
  let last = null;
  try { last = JSON.parse(localStorage.getItem(key) || "null"); } catch (e) {}
  Picker.root = (last && last.root) || "storage";
  Picker.path = (last && last.path) || "";
  $("picker-title").textContent = opts.title;
  $("picker-dir").hidden = !opts.dirs;
  $("picker-pc-dir").hidden = !opts.dirs;
  $("picker-pc-in").accept = opts.exts.join(",");
  $("picker").hidden = false;
  pickerRoots().then(() => pickerLoad(Picker.root, Picker.path));
  return new Promise((res) => { Picker.resolve = res; });
}
function pickerDone(value) {
  $("picker").hidden = true;
  if (value) {
    try { localStorage.setItem("picker:" + Picker.opts.exts.join(","),
      JSON.stringify({ root: Picker.root, path: Picker.path })); } catch (e) {}
  }
  const r = Picker.resolve; Picker.resolve = null;
  if (r) r(value);
}
async function pickerRoots() {
  const d = await api("/api/files/roots");
  $("picker-root").innerHTML = d.roots.map((r) => `<option value="${r.id}">${r.label}</option>`).join("");
  if (!d.roots.some((r) => r.id === Picker.root)) Picker.root = "storage";
  $("picker-root").value = Picker.root;
}
async function pickerLoad(root, path) {
  const exts = Picker.opts.exts.join(",");
  let d = await api(`/api/files/list?root=${encodeURIComponent(root)}&path=${encodeURIComponent(path)}&exts=${encodeURIComponent(exts)}`);
  if (d.error && path) {   // dossier mémorisé disparu : retour à la racine
    path = "";
    d = await api(`/api/files/list?root=${encodeURIComponent(root)}&path=&exts=${encodeURIComponent(exts)}`);
  }
  if (d.error) { $("picker-list").innerHTML = `<p class="pa-note">⚠ ${d.error}</p>`; return; }
  Picker.root = root; Picker.path = d.path; Picker.here = d;
  $("picker-root").value = root;
  $("picker-path").textContent = "/" + d.path;
  $("picker-up").disabled = d.parent === null;
  const fmt = (t) => new Date(t * 1000).toLocaleString("fr-FR", { dateStyle: "short", timeStyle: "short" });
  const rows = d.dirs.map((x) => `<div class="pk-item" data-dir="${encodeURIComponent(x.path)}">📁 <span class="pk-name">${x.name}</span>` +
      (x.count ? `<span class="pk-meta">${x.count} fichier(s)</span>` : "") + `</div>`)
    .concat(d.files.map((f) => `<div class="pk-item" data-ref="${encodeURIComponent(f.ref)}" data-name="${encodeURIComponent(f.name)}">📄 <span class="pk-name">${f.name}</span><span class="pk-meta">${f.size_mb} Mo · ${fmt(f.mtime)}</span></div>`));
  $("picker-list").innerHTML = rows.join("") || `<p class="pa-note">Aucun fichier ${Picker.opts.exts.join(" / ")} ici</p>`;
  $("picker-info").textContent = d.count ? `${d.count} fichier(s) ${Picker.opts.exts.join(" / ")}` : "";
  $("picker-dir").disabled = !d.count;
  $("picker-dir").textContent = d.count ? `Choisir ce dossier (${d.count} poses)` : "Choisir ce dossier";
}
$("picker-list").addEventListener("click", (e) => {
  const it = e.target.closest(".pk-item");
  if (!it) return;
  if (it.dataset.dir !== undefined) pickerLoad(Picker.root, decodeURIComponent(it.dataset.dir));
  else pickerDone({ ref: decodeURIComponent(it.dataset.ref), name: decodeURIComponent(it.dataset.name), dir: false });
});
$("picker-root").addEventListener("change", () => pickerLoad($("picker-root").value, ""));
$("picker-up").addEventListener("click", () => { if (Picker.here && Picker.here.parent !== null) pickerLoad(Picker.root, Picker.here.parent); });
$("picker-close").addEventListener("click", () => { if (!pcUploading) pickerDone(null); });
$("picker").addEventListener("click", (e) => { if (e.target.id === "picker" && !pcUploading) pickerDone(null); });
$("picker-dir").addEventListener("click", () => {
  const d = Picker.here;
  pickerDone({ ref: d.ref, name: (d.path.split("/").pop() || d.label) + "/", dir: true, count: d.count });
});
// « Ce PC » : le Pi ne voit pas le disque de l'ordinateur du navigateur ;
// les fichiers choisis y sont envoyés (stockage/imports/<dossier>/), un par
// requête, puis choisis comme s'ils venaient du Pi. Un fichier déjà importé
// (même nom, même taille) n'est pas renvoyé.
let pcUploading = false;
function pcSend(file, dir, onProgress) {
  return new Promise((res) => {
    const x = new XMLHttpRequest();
    x.open("POST", `/api/files/upload?name=${encodeURIComponent(file.name)}&dir=${encodeURIComponent(dir)}`);
    x.upload.onprogress = (e) => onProgress(e.loaded);
    x.onload = () => { try { res(JSON.parse(x.responseText)); } catch (e) { res({ error: "réponse invalide" }); } };
    x.onerror = () => res({ error: "connexion perdue" });
    x.send(file);
  });
}
async function pcImport(fileList, asDir) {
  const exts = Picker.opts.exts;
  // Dossier : ses fichiers directs seulement (pas ceux des sous-dossiers)
  const files = [...fileList].filter((f) => exts.includes(f.name.slice(f.name.lastIndexOf(".")).toLowerCase()) &&
                                            (!asDir || f.webkitRelativePath.split("/").length === 2))
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
  if (!files.length) { $("picker-info").textContent = `⚠ aucun fichier ${exts.join(" / ")} choisi`; return; }
  // Sous-dossier d'imports/ : nom du dossier, sinon du (premier) fichier. Jamais
  // imports/ lui-même : une pose seule y rejouerait toutes les autres.
  const dir = asDir ? (files[0].webkitRelativePath.split("/")[0] || "dossier")
    : files[0].name.replace(/\.[^.]+$/, "");
  const total = files.reduce((n, f) => n + f.size, 0);
  let done = 0, ref = null;
  pcUploading = true;
  ["picker-pc", "picker-pc-dir"].forEach((id) => { $(id).disabled = true; });
  try {
    for (const [i, f] of files.entries()) {
      const r = await pcSend(f, dir, (n) => {
        $("picker-info").textContent = `Envoi vers le Pi : fichier ${i + 1}/${files.length} — ` +
          `${Math.round((done + n) / 1e6)} / ${Math.round(total / 1e6)} Mo (${Math.round((done + n) / total * 100)} %)`;
      });
      if (r.error) { $("picker-info").textContent = `⚠ ${f.name} : ${r.error}`; return; }
      done += f.size; ref = r.ref;
    }
  } finally {
    pcUploading = false;
    ["picker-pc", "picker-pc-dir"].forEach((id) => { $(id).disabled = false; });
  }
  if (files.length === 1 && !asDir) pickerDone({ ref, name: files[0].name, dir: false });
  else pickerDone({ ref: ref.slice(0, ref.lastIndexOf("/")), name: dir + "/", dir: true, count: files.length });
}
$("picker-pc").addEventListener("click", () => $("picker-pc-in").click());
$("picker-pc-dir").addEventListener("click", () => $("picker-pc-dir-in").click());
["picker-pc-in", "picker-pc-dir-in"].forEach((id) => $(id).addEventListener("change", (e) => {
  const fl = e.target.files; pcImport(fl, id === "picker-pc-dir-in").then(() => { e.target.value = ""; });
}));
window.addEventListener("beforeunload", (e) => { if (pcUploading) e.preventDefault(); });

// Bouton « Parcourir » d'un mode : mémorise le choix dans `state.ref`
function wireBrowse(prefix, opts) {
  const state = { ref: null, name: null };
  $(prefix + "-browse").addEventListener("click", async () => {
    const r = await pickFile(opts);
    if (!r) return;
    state.ref = r.ref; state.name = r.name;
    const el = $(prefix + "-picked");
    el.textContent = r.dir ? `${r.name} (${r.count} poses)` : r.name;
    el.classList.add("set"); el.title = r.ref;
  });
  return state;
}

// ── Étirement d'affichage (Lucky, Live) ─────────────────────────────────
// Panneau construit ici (mêmes curseurs dans chaque mode, réglages propres à
// chaque mode côté serveur). Libellés en direct, envoi au relâchement,
// ré-affichage immédiat côté serveur, même une fois l'empilement arrêté.
// L'histogramme est celui de l'image affichée (calculé par la page).
const ST_FIELDS = [   // id, clé serveur, libellé, min, max, pas, décimales, méthode
  ["black", "black_pct", "Point noir", 0, 20, 0.1, 1, "~auto", " %"],
  ["white", "white_pct", "Point blanc", 90, 100, 0.05, 2, "~auto", " %"],
  ["target", "auto_target", "Fond de ciel visé", 0.05, 0.35, 0.01, 2, "auto"],
  ["gamma", "gamma", "Gamma", 0.05, 3, 0.01, 2, "gamma"],
  ["asinh", "asinh_factor", "Force asinh", 1, 200, 1, 0, "asinh"],
  ["D", "ghs_D", "Force D", 0, 10, 0.05, 2, "ghs"],
  ["b", "ghs_b", "Intensité locale b", -5, 20, 0.01, 2, "ghs"],
  ["SP", "ghs_SP", "Point de symétrie SP", 0, 1, 0.005, 3, "ghs"],
  ["LP", "ghs_LP", "Protection ombres LP", 0, 1, 0.005, 3, "ghs"],
  ["HP", "ghs_HP", "Protection hautes lumières HP", 0, 1, 0.005, 3, "ghs"],
];
// withAuto : méthode « Auto » (arcsinh à couleurs préservées, ciel profond)
// proposée seulement là où elle a été demandée (Live Stack, Galaxy).
function stretchPanel(prefix, mode, imgId, { withAuto = false } = {}) {
  const box = $(prefix + "-stretch"), id = (k) => `${prefix}-st-${k}`;
  box.innerHTML = `<legend>${box.dataset.legend}</legend>
    <canvas class="st-hist" id="${id("hist")}"></canvas>
    <div class="st-meta" id="${id("meta")}"></div>
    <select id="${id("method")}">
      ${withAuto ? '<option value="auto">Auto (couleurs préservées)</option>' : ""}<option value="gamma">Percentile + gamma</option><option value="asinh">Asinh</option><option value="ghs">GHS</option>
    </select>` + ST_FIELDS.filter((f) => withAuto || f[7] !== "auto").map(([k, , label, mn, mx, step, , m, unit]) =>
      `<div${m ? ` data-for="${m}"` : ""}><label>${label} <span id="${id(k)}-v"></span>${unit || ""}</label>
       <input type="range" id="${id(k)}" min="${mn}" max="${mx}" step="${step}"></div>`).join("");
  // data-for="m" : visible pour la méthode m ; "~m" : masqué pour m
  const visible = () => box.querySelectorAll("[data-for]").forEach((d) => {
    const f = d.dataset.for, m = $(id("method")).value;
    d.hidden = f.startsWith("~") ? m === f.slice(1) : m !== f;
  });
  const show = (p) => {
    if (!p) return;
    $(id("method")).value = p.method;
    for (const [k, key, , , , , dec] of ST_FIELDS) {
      if (!$(id(k)) || p[key] === undefined) continue;
      $(id(k)).value = p[key];
      $(id(k) + "-v").textContent = Number(p[key]).toFixed(dec);
    }
    visible();
  };
  const post = async (body) => {
    const r = await api(`/api/${mode}/stretch`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    if (r.detail) { $(prefix + "-status").textContent = "⚠ réglage refusé"; return; }
    show(r.stretch);
    $(imgId).src = `/api/${mode}/stack.jpg?t=${Date.now()}`;
  };
  for (const [k, key, , , , , dec] of ST_FIELDS) {
    const el = $(id(k));
    if (!el) continue;
    el.addEventListener("input", () => $(id(k) + "-v").textContent = Number(el.value).toFixed(dec));
    el.addEventListener("change", () => post({ [key]: parseFloat(el.value) }));
  }
  $(id("method")).addEventListener("change", () => { visible(); post({ method: $(id("method")).value }); });
  visible();
  attachHistogram(id("hist"), imgId, id("meta"));
  let synced = false;
  return { sync(p) { if (!synced && p) { show(p); synced = true; } } };
}

// ── Lucky Stack (mode de traitement, fonctionnel) ───────────────────────
$("lk-buffer").addEventListener("input", (e) => $("lk-buf-v").textContent = e.target.value);
$("lk-keep").addEventListener("input", (e) => $("lk-keep-v").textContent = e.target.value);
$("lk-sr").addEventListener("input", (e) => $("lk-sr-v").textContent = e.target.value);
$("lk-ps").addEventListener("input", (e) => $("lk-ps-v").textContent = e.target.value);
// Élite : N meilleures de la session. Cumul : lots de N images dont on garde
// K %, ajoutés les uns aux autres jusqu'à Stop.
const lkCumul = () => $("lk-method").value === "cumul";
function lkMethodVis() {
  $("lk-keep-box").hidden = !lkCumul();
  $("lk-buf-t").textContent = lkCumul() ? "Lot : images par lot" : "Pool : N meilleures images";
}
$("lk-method").addEventListener("change", lkMethodVis);
lkMethodVis();
// Taille du pool/lot : appliquée tout de suite, live en cours compris
["lk-buffer", "lk-keep"].forEach((id) => $(id).addEventListener("change", () =>
  api("/api/lucky/pool", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ buffer_size: parseInt($("lk-buffer").value),
                           keep_percent: parseFloat($("lk-keep").value) }) })));

// Alignement coupé : ses réglages ne servent plus
const alignVis = (sel, off, ids) => { const f = () => ids.forEach((i) => { $(i).disabled = $(sel).value === off; });
  $(sel).addEventListener("change", f); f(); };
alignVis("lk-align", "off", ["lk-ps", "lk-sr", "lk-target"]);
// Cible (recentrage) : gardée par le navigateur, appliquée aussi en live
try { const t = localStorage.getItem("lucky.target"); if (["auto", "disc", "surface"].includes(t)) $("lk-target").value = t; } catch (e) {}
$("lk-target").addEventListener("change", () => {
  try { localStorage.setItem("lucky.target", $("lk-target").value); } catch (e) {}
  api("/api/lucky/target", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target: $("lk-target").value }) });
});
alignVis("ls-align", "none", ["ls-stars", "ls-sigma"]);
alignVis("gx-align", "none", ["gx-stars", "gx-sigma"]);
function luckyParams() {
  return { align: $("lk-align").value === "on", target: $("lk-target").value,
           buffer_size: parseInt($("lk-buffer").value), search_radius: parseInt($("lk-sr").value),
           patch_size: parseInt($("lk-ps").value),
           cumulative: lkCumul(), keep_percent: parseFloat($("lk-keep").value) };
}
async function luckyPost(path, body) {
  const r = await api("/api/lucky/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
  });
  $("lk-status").textContent = r.error ? "⚠ " + r.error : JSON.stringify(r);
  return r;
}
$("lk-live").addEventListener("click", () =>
  luckyPost("live", { ...luckyParams(), restack_interval_s: 5, record_ser: $("lk-recser").checked,
                     track: $("lk-track").checked }));
// Suivi de la planète par la fenêtre capteur : gardé par le navigateur,
// appliqué aussi pendant le live
try { $("lk-track").checked = localStorage.getItem("lucky.track") === "1"; } catch (e) {}
$("lk-track").addEventListener("change", () => {
  try { localStorage.setItem("lucky.track", $("lk-track").checked ? "1" : "0"); } catch (e) {}
  api("/api/lucky/track", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled: $("lk-track").checked }) });
});
$("lk-stop").addEventListener("click", () => luckyPost("stop"));
$("lk-save-png").addEventListener("click", () => luckyPost("save", { formats: ["png"] }));
$("lk-save-fits").addEventListener("click", () => luckyPost("save", { formats: ["fits"] }));
// Un SER contient toujours les vraies valeurs à la profondeur de son
// en-tête (ceux de Rpicamera3 compris) : bl_scale = 1.
const lkPick = wireBrowse("lk", { title: "Vidéo SER à rejouer (Lucky Stack)", exts: [".ser"] });
$("lk-replay").addEventListener("click", () => {
  if (!lkPick.ref) { $("lk-status").textContent = "Choisir un fichier SER (Parcourir…)"; return; }
  luckyPost("replay", { rel: lkPick.ref, bl_scale: 1.0, ...luckyParams() });
});

// Ondelettes : envoi au relâchement, ré-affichage immédiat côté serveur
const LK_WAV = ["lk-w1", "lk-w2", "lk-w3", "lk-w4", "lk-wd"];
LK_WAV.forEach((id) => {
  $(id).addEventListener("input", () => $(id + "-v").textContent = Number($(id).value).toFixed(1));
  $(id).addEventListener("change", async () => {
    const r = await api("/api/lucky/wavelets", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ amounts: LK_WAV.slice(0, 4).map((k) => parseFloat($(k).value)),
                             denoise: parseFloat($("lk-wd").value) }),
    });
    if (r.error || r.detail) $("lk-status").textContent = "⚠ " + (r.error || "réglage refusé");
    else $("lucky-stack").src = "/api/lucky/stack.jpg?t=" + Date.now();
  });
});

const lkStretch = stretchPanel("lk", "lucky", "lucky-stack");
camPanel("lk", "lucky"); camPanel("ls", "live"); camPanel("jsk", "jsk"); camPanel("gx", "galaxy"); camPanel("cl", "collim");

// Saturation / CLAHE : envoi au relâchement, ré-affichage immédiat
const LK_COLOR = { "lk-sat": ["saturation", 2], "lk-cl": ["clahe_clip", 1], "lk-ct": ["clahe_tiles", 0] };
let lkColorSynced = false;
// Balance des blancs : l'auto change les gains à chaque stack → affichés en
// continu (sauf le curseur en cours de manipulation)
function lkWBShow(c) {
  if (!c) return;
  $("lk-wb-auto").checked = c.wb_auto;
  for (const [id, k] of [["lk-wbr", "wb_r"], ["lk-wbb", "wb_b"]]) {
    if (document.activeElement === $(id)) continue;
    $(id).value = c[k]; $(id + "-v").textContent = Number(c[k]).toFixed(2);
  }
}
async function lkWB(body) {
  const r = await api("/api/lucky/wb", { method: "POST", headers: { "Content-Type": "application/json" },
                                         body: JSON.stringify(body) });
  if (r.error || r.detail) { $("lk-status").textContent = "⚠ " + (r.error || "réglage refusé"); return; }
  lkWBShow(r);
  $("lucky-stack").src = "/api/lucky/stack.jpg?t=" + Date.now();
}
$("lk-wb-auto").addEventListener("change", () => lkWB({ auto: $("lk-wb-auto").checked }));
$("lk-wb-once").addEventListener("click", () => lkWB({ once: true }));
[["lk-wbr", "r"], ["lk-wbb", "b"]].forEach(([id, k]) => {
  $(id).addEventListener("input", () => $(id + "-v").textContent = Number($(id).value).toFixed(2));
  $(id).addEventListener("change", () => lkWB({ [k]: parseFloat($(id).value) }));
});
function lkColorShow(c) {
  for (const [id, [k, dec]] of Object.entries(LK_COLOR)) {
    if (c[k] === undefined) continue;
    $(id).value = c[k]; $(id + "-v").textContent = Number(c[k]).toFixed(dec);
  }
}
for (const [id, [k, dec]] of Object.entries(LK_COLOR)) {
  $(id).addEventListener("input", () => $(id + "-v").textContent = Number($(id).value).toFixed(dec));
  $(id).addEventListener("change", async () => {
    const r = await api("/api/lucky/color", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ [k]: parseFloat($(id).value) }),
    });
    if (r.error || r.detail) $("lk-status").textContent = "⚠ " + (r.error || "réglage refusé");
    else $("lucky-stack").src = "/api/lucky/stack.jpg?t=" + Date.now();
  });
}

async function luckyRefresh() {
  if (!$("view-lucky").classList.contains("active")) return;
  try {
    const s = await api("/api/lucky/status");
    lkStretch.sync(s.stretch);
    if (!lkColorSynced && s.color) { lkColorShow(s.color); lkColorSynced = true; }
    lkWBShow(s.color);
    const p = s.progress || {};
    let txt = `${s.mode || "arrêté"} — ${p.ingested || 0}` + (p.total ? "/" + p.total : "") + ` frames, ${p.stacks || 0} stacks`;
    const pc = s.pool_cfg;
    if (pc) {
      txt += pc.method === "cumul" ? ` · cumul ${pc.batches} lots, ${pc.cum_frames} images empilées (${pc.capacity}/lot de ${pc.batch_size})`
                                   : ` · pool ${s.pool}/${pc.capacity}`;
      if (pc.memory_capped) txt += ` ⚠ limité à ${pc.capacity} (mémoire)`;
    }
    if (s.last) txt += ` · dernier: ${s.last.n_frames}f ${s.last.n_aps}AP q=${s.last.mean_quality} ${s.last.elapsed_ms}ms` +
      (s.last.recenter ? ` · recentrage ${s.last.recenter}` : "");
    const tk = s.track;
    if (s.mode === "live" && tk && tk.enabled)
      txt += ` · suivi : ${tk.state}, ${tk.moves} déplacement(s), écart ${tk.error[0]}/${tk.error[1]} px, fenêtre ${tk.offset[0]}/${tk.offset[1]}`;
    $("lk-status").textContent = txt;
    if (p.stacks > 0) $("lucky-stack").src = "/api/lucky/stack.jpg?t=" + Date.now();
  } catch (e) {}
}
setInterval(luckyRefresh, 2000);

// ── Live Stack (mode de traitement, fonctionnel) ────────────────────────
$("ls-stars").addEventListener("input", (e) => $("ls-stars-v").textContent = e.target.value);
$("ls-sigma").addEventListener("input", (e) => $("ls-sigma-v").textContent = Number(e.target.value).toFixed(1));
$("ls-kappa").addEventListener("input", (e) => $("ls-kappa-v").textContent = Number(e.target.value).toFixed(1));
// Kappa : seulement pour les méthodes à rejet
const lsKappaVis = () => { const on = $("ls-stack").value !== "mean"; $("ls-kappa").hidden = $("ls-kappa-l").hidden = !on; };
$("ls-stack").addEventListener("change", lsKappaVis);
lsKappaVis();
function liveParams() {
  return {
    engine: $("ls-engine").value,
    alignment_mode: $("ls-align").value,
    stacking_method: $("ls-stack").value,
    min_stars: parseInt($("ls-stars").value),
    star_sigma: parseFloat($("ls-sigma").value),
    stacking_kappa: parseFloat($("ls-kappa").value),
  };
}
async function livePost(path, body) {
  const r = await api("/api/live/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
  });
  $("ls-status").textContent = r.error ? "⚠ " + r.error : JSON.stringify(r);
  return r;
}
// Poses brutes (Live Stack, Galaxy) : case propre à chaque mode, nom d'objet
// commun, pré-rempli par le dernier objet choisi dans le catalogue GoTo
function rawPoses(px, mode) {
  const chk = $(px + "-raw"), obj = $(px + "-obj");
  chk.checked = localStorage.getItem(mode + ".saveRaw") === "1";
  obj.value = localStorage.getItem("raw.object") ?? localStorage.getItem("goto.object") ?? "";
  const vis = () => { obj.hidden = !chk.checked; };
  chk.addEventListener("change", () => { localStorage.setItem(mode + ".saveRaw", chk.checked ? "1" : "0"); vis(); });
  obj.addEventListener("input", () => {
    localStorage.setItem("raw.object", obj.value.trim());
    document.querySelectorAll(".raw-obj").forEach((o) => { if (o !== obj) o.value = obj.value; });
  });
  document.addEventListener("goto-object", (e) => { obj.value = e.detail; localStorage.setItem("raw.object", e.detail); });
  vis();
  return () => ({ save_raw: chk.checked, object_name: chk.checked ? obj.value.trim() : "" });
}
// Statut des poses brutes : « 12 poses brutes → poses/M31_… »
const rawText = (raw) => !raw ? "" : ` · ${raw.saved} poses brutes → ${raw.dir}` + (raw.error ? ` ⚠ ${raw.error}` : "");
const lsRaw = rawPoses("ls", "live");
$("ls-live").addEventListener("click", () => livePost("live", { ...liveParams(), ...lsRaw() }));
$("ls-stop").addEventListener("click", () => livePost("stop"));
$("ls-save-png").addEventListener("click", () => livePost("save", { formats: ["png"] }));
$("ls-save-fits").addEventListener("click", () => livePost("save", { formats: ["fits"] }));
const lsPick = wireBrowse("ls", { title: "Vidéo SER ou dossier de poses FITS/DNG (Live Stack)",
                                  exts: [".ser", ".fits", ".fit", ".dng"], dirs: true });
$("ls-replay").addEventListener("click", () => {
  if (!lsPick.ref) { $("ls-status").textContent = "Choisir une vidéo SER ou un dossier de poses (Parcourir…)"; return; }
  livePost("replay", { rel: lsPick.ref, bl_scale: 1.0, ...liveParams() });
});
const lsStretch = stretchPanel("ls", "live", "livestk-stack", { withAuto: true });

// Couleur du stack (gradient, fond neutre, balance, vert) — Live Stack et
// Galaxy : panneau construit dans <fieldset id="{px}-color">, envoi immédiat
// à /api/{mode}/color, puis onChange() (ré-affichage). Gains auto mesurés à
// chaque aperçu → affichés en continu (sauf le curseur manipulé).
function colorPanel(px, mode, onChange) {
  const fs = $(px + "-color"), q = (n) => $(`${px}-c-${n}`);
  fs.innerHTML = `<legend>${fs.dataset.legend}</legend>
    <label><input type="checkbox" id="${px}-c-grad"> Retrait du gradient <span class="pa-note">(ciel seulement)</span></label>
    <label id="${px}-c-gdeg-l">Degré du modèle de fond
      <select id="${px}-c-gdeg">
        <option value="1">1 — plan (gradient simple)</option>
        <option value="2" selected>2 — courbe (recommandé)</option>
        <option value="3">3 — plus souple (risque sur nébuleuses étendues)</option>
      </select></label>
    <label><input type="checkbox" id="${px}-c-neutral" checked> Fond de ciel neutre</label>
    <label><input type="checkbox" id="${px}-c-wbauto" checked> Balance des blancs auto <span class="pa-note">(étoiles + objet)</span></label>
    <label>Gain rouge <span id="${px}-c-wbr-v">1.00</span></label>
    <input type="range" id="${px}-c-wbr" min="0.25" max="4" step="0.01" value="1">
    <label>Gain bleu <span id="${px}-c-wbb-v">1.00</span></label>
    <input type="range" id="${px}-c-wbb" min="0.25" max="4" step="0.01" value="1">
    <label><input type="checkbox" id="${px}-c-scnr" checked> Retrait du vert (SCNR) <span class="pa-note">(atténue aussi l'OIII vert-bleu)</span></label>
    <label title="Nettoie le grain du fond de ciel (ondelettes, esprit VeraLux Silentium) et s'arrête sur le signal : l'objet n'est pas lissé. 100 % = seuil à 3 σ du bruit de chaque échelle">Débruitage du fond <span id="${px}-c-dn-v">0</span> % <span class="pa-note">(0 = coupé, 60 conseillé)</span></label>
    <input type="range" id="${px}-c-dn" min="0" max="100" step="5" value="0">
    <label title="Renforce les détails fins et moyens là où le signal domine le bruit, étoiles protégées (esprit VeraLux Revela). 100 % = texture × 2,5, structure × 2">Finesse des détails <span id="${px}-c-dt-v">0</span> % <span class="pa-note">(0 = coupé, 50 conseillé)</span></label>
    <input type="range" id="${px}-c-dt" min="0" max="100" step="5" value="0">
    <div class="pa-note" id="${px}-c-info"></div>`;
  const checks = [["grad", "gradient"], ["neutral", "neutral_bg"], ["wbauto", "wb_auto"], ["scnr", "scnr"]];
  const gains = [["wbr", "wb_r"], ["wbb", "wb_b"]];
  const pcts = [["dn", "denoise"], ["dt", "detail"]];   // 0–100 % ↔ 0–1
  function show(c) {
    if (!c) return;
    for (const [n, k] of checks) if (document.activeElement !== q(n)) q(n).checked = c[k];
    if (document.activeElement !== q("gdeg")) q("gdeg").value = String(c.gradient_degree);
    q("gdeg-l").hidden = !c.gradient;
    for (const [n, k] of gains) {
      if (document.activeElement === q(n)) continue;
      q(n).value = c[k]; $(`${px}-c-${n}-v`).textContent = Number(c[k]).toFixed(2);
    }
    for (const [n, k] of pcts) {
      if (document.activeElement === q(n) || c[k] === undefined) continue;
      q(n).value = Math.round(c[k] * 100); $(`${px}-c-${n}-v`).textContent = Math.round(c[k] * 100);
    }
    const i = c.info || {}, g = i.gradient;
    q("info").textContent =
      (g ? (g.ignored ? "Gradient : trop peu de fond pour l'ajuster · "
                      : `Gradient : ${g.amplitude_pct.join(" / ")} % du fond (R/V/B), ${g.kept}/${g.blocks} blocs de fond · `) : "") +
      (c.wb_auto && i.wb_measured === false ? "Balance auto : pas assez d'étoiles, gains conservés" : "");
  }
  async function post(body) {
    const r = await api(`/api/${mode}/color`, { method: "POST", headers: { "Content-Type": "application/json" },
                                                body: JSON.stringify(body) });
    if (r.error || r.detail) { q("info").textContent = "⚠ " + (r.error || "réglage refusé"); return; }
    show(r.color);
    onChange();
  }
  for (const [n, k] of checks) q(n).addEventListener("change", () => post({ [k]: q(n).checked }));
  q("gdeg").addEventListener("change", () => post({ gradient_degree: parseInt(q("gdeg").value) }));
  for (const [n, k] of gains) {
    q(n).addEventListener("input", () => $(`${px}-c-${n}-v`).textContent = Number(q(n).value).toFixed(2));
    q(n).addEventListener("change", () => post({ [k]: parseFloat(q(n).value) }));   // → balance manuelle
  }
  for (const [n, k] of pcts) {
    q(n).addEventListener("input", () => $(`${px}-c-${n}-v`).textContent = q(n).value);
    q(n).addEventListener("change", () => post({ [k]: parseInt(q(n).value) / 100 }));
  }
  return { sync: show };
}
const lsColor = colorPanel("ls", "live", () => $("livestk-stack").src = "/api/live/stack.jpg?t=" + Date.now());

async function liveRefresh() {
  if (!$("view-live").classList.contains("active")) return;
  try {
    const s = await api("/api/live/status");
    lsStretch.sync(s.stretch);
    lsColor.sync(s.color);
    const p = s.progress || {};
    const rep = s.report;
    $("ls-status").textContent = `${s.mode || "arrêté"} — ${p.seen || 0}` +
      (p.total ? "/" + p.total : "") + ` vues, ${p.stacked || 0} empilées, ${p.rejected || 0} rejetées` +
      (p.unreadable ? ` · ⚠ ${p.unreadable} poses illisibles sautées (fichier abîmé ou support défaillant)` : "") +
      (s.engine === "multicam" && rep ? ` · ${rep.stars ?? "?"} étoiles, HFR ${rep.hfr != null ? rep.hfr.toFixed(1) : "?"} px, ${rep.hotPixels ?? 0} pixels chauds` : "") +
      rawText(s.raw);
    if (p.stacked > 0) $("livestk-stack").src = "/api/live/stack.jpg?t=" + Date.now();
  } catch (e) {}
}
setInterval(liveRefresh, 2000);

// ── JSK Live (mode de traitement, fonctionnel) ──────────────────────────
[["jsk-sc","jsk-sc-v"],["jsk-ds","jsk-ds-v"],["jsk-bg","jsk-bg-v"]].forEach(([s,v]) =>
  $(s).addEventListener("input", (e) => $(v).textContent = e.target.value));
// Poids par niveau HDR (JSK, Galaxy) : niveau i = écrêtage à i diaphragmes
// sous la saturation, soit les (bits − i) bits de poids faible (0 = image
// entière, hautes lumières ; derniers = ombres très remontées).
function hdrWeightRows(box, weights, n, bits, onChange) {
  box.innerHTML = "";
  if (n < 2) return;
  for (let i = 0; i < n; i++) {
    const row = document.createElement("label");
    row.className = "jsk-w";
    row.title = i === 0 ? `Image entière (${bits} bits)`
      : `Écrêtée à ${i} diaphragme${i > 1 ? "s" : ""} sous la saturation : les ${bits - i} bits de poids faible`;
    row.innerHTML = `<span>${bits - i} bits</span>` +
      `<input type="range" min="0" max="100" step="5" value="${weights[i]}"><span>${weights[i]}</span>`;
    const r = row.querySelector("input");
    r.addEventListener("input", () => { weights[i] = parseInt(r.value); row.lastChild.textContent = r.value; });
    r.addEventListener("change", onChange);
    box.appendChild(row);
  }
}
const camBits = () => (!camSt ? 12 : camSt.hdr ? 16 : ((modeInfo(camSt.raw_mode) || {}).bits || 12));
const jskWeights = [100, 100, 100, 100, 100, 100, 100, 100];
let jskState = null;   // dernier statut JSK (mode, profondeur de la source)
function jskBits() {   // profondeur réelle : SER en rendu, sinon mode caméra
  if (jskState && jskState.mode === "replay" && jskState.params) return jskState.params.src_bits;
  return camBits();
}
let jskShownBits = null;
function jskShowWeights() {
  const bits = jskBits(), n = parseInt($("jsk-lv").value);
  jskShownBits = bits;
  $("jsk-lv-v").textContent = n === 1 ? "1 (linéaire)" : n;
  hdrWeightRows($("jsk-weights"), jskWeights, n, bits, () => jskPost("config", jskParams()));
}
function jskShowAccum() {
  const a = parseInt($("jsk-ea").value);
  $("jsk-win").hidden = $("jsk-acc").value !== "window";
  $("jsk-ema").hidden = !$("jsk-ema-on").checked;
  $("jsk-ea-v").textContent = a;
  $("jsk-ea-n").textContent = `(≈ ${Math.max(1, Math.round(200 / a - 1))} images)`;
  $("jsk-ds-wrap").hidden = $("jsk-dn").value !== "2";
}
$("jsk-lv").addEventListener("input", jskShowWeights);
["jsk-acc", "jsk-ea", "jsk-dn", "jsk-ema-on"].forEach((id) => $(id).addEventListener("input", jskShowAccum));
jskShowWeights(); jskShowAccum();
const JSK_COLOR = ["jsk-r", "jsk-g", "jsk-b", "jsk-ct"];
// Gains R/V/B au centième : curseur + champ numérique synchronisés (comme la
// balance des blancs de Capture) ; le contraste reste au dixième.
const jskGainClamp = (v) => Math.min(2, Math.max(0.5, Math.round(v * 100) / 100));
$("jsk-ct").addEventListener("input", (e) => $("jsk-ct-v").textContent = Number(e.target.value).toFixed(1));
["jsk-r", "jsk-g", "jsk-b"].forEach((s) => {
  const v = s + "-v";
  $(s).addEventListener("input", (e) => { $(v).value = jskGainClamp(parseFloat(e.target.value)).toFixed(2); });
  $(v).addEventListener("input", (e) => {
    const x = parseFloat(e.target.value);
    if (Number.isFinite(x) && x >= 0.5 && x <= 2) $(s).value = jskGainClamp(x);   // sinon saisie en cours
  });
  $(v).addEventListener("change", (e) => {                 // flèches ou validation : borne, arrondit, envoie
    const x = jskGainClamp(parseFloat(e.target.value) || 1);
    e.target.value = x.toFixed(2); $(s).value = x;
    jskPost("config", jskParams());
  });
});
function jskParams() {
  return {
    accum_mode: $("jsk-acc").value,
    stack_count: parseInt($("jsk-sc").value),
    ema_enabled: $("jsk-ema-on").checked,
    ema_alpha: parseInt($("jsk-ea").value) / 100,
    hdr_levels: parseInt($("jsk-lv").value),
    hdr_weights: jskWeights.slice(0, parseInt($("jsk-lv").value)),
    bg_offset: parseInt($("jsk-bg").value) * 16,   // ADU 12 bits → échelle 16 bits
    denoise_type: parseInt($("jsk-dn").value),
    denoise_strength: parseInt($("jsk-ds").value),
    color_enabled: $("jsk-col").checked,
    r_gain: jskGainClamp(parseFloat($("jsk-r-v").value) || 1),
    g_gain: jskGainClamp(parseFloat($("jsk-g-v").value) || 1),
    b_gain: jskGainClamp(parseFloat($("jsk-b-v").value) || 1),
    contrast: parseFloat($("jsk-ct").value),
    timestamp: $("jsk-stamp").checked,
    sky_mp4: $("jsk-sky-mp4").checked,
  };
}
async function jskPost(path, body) {
  const r = await api("/api/jsk/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
  });
  $("jsk-status").textContent = r.error ? "⚠ " + r.error : JSON.stringify(r);
  return r;
}
// Aperçu = traitement en direct sans MP4 ; « Enregistrer » démarre le live
// en enregistrant, ou, si l'aperçu tourne déjà, bascule l'enregistrement
// sans l'interrompre.
$("jsk-preview").addEventListener("click", () => jskPost("live", { ...jskParams(), record: false }));
$("jsk-live").addEventListener("click", () => {
  if (jskState && jskState.mode === "live") jskPost("record", { on: !jskState.recording });
  else jskPost("live", { ...jskParams(), record: true });
});
$("jsk-save-png").addEventListener("click", () => jskPost("save", { formats: ["png"] }));
$("jsk-save-fits").addEventListener("click", () => jskPost("save", { formats: ["fits"] }));
$("jsk-stop").addEventListener("click", () => jskPost("stop"));
// Réglages à chaud pendant le live (sans redémarrer)
["jsk-acc","jsk-ema-on","jsk-ea","jsk-lv","jsk-bg","jsk-dn","jsk-sc","jsk-ds","jsk-col","jsk-stamp","jsk-sky-mp4", ...JSK_COLOR].forEach((id) =>
  $(id).addEventListener("change", () => jskPost("config", jskParams())));
// Rendu : vidéo SER, ou série de poses FITS/DNG (dossier, ou une pose : toute sa série)
const jskPick = wireBrowse("jsk", { title: "Vidéo SER ou série de poses FITS/DNG à rendre (JSK)",
                                    exts: [".ser", ".fits", ".fit", ".dng"], dirs: true });
$("jsk-replay").addEventListener("click", () => {
  if (!jskPick.ref) { $("jsk-status").textContent = "Choisir un SER ou une série de poses (Parcourir…)"; return; }
  jskPost("replay", { rel: jskPick.ref, ...jskParams() });
});
async function jskRefresh() {
  if (!$("view-jsk").classList.contains("active")) return;
  try {
    const s = await api("/api/jsk/status");
    jskState = s;
    const p = s.progress || {};
    const what = !s.mode ? "arrêté" : s.mode === "replay" ? "⏺ rendu" : s.recording ? "⏺ live, enregistrement" : "▶ aperçu (sans enregistrement)";
    $("jsk-status").textContent = `${what} — ${p.frames || 0}` +
      (p.total ? "/" + p.total : "") + ` frames` + (p.written ? `, ${p.written} écrites` : "") + (p.unreadable ? `, ${p.unreadable} illisibles sautées` : "") + (p.dropped ? ` (${p.dropped} sautées : encodeur occupé)` : "") +
      (p.ms != null ? ` · ${p.ms} ms/image` : "") +
      (s.recording || s.mode === "replay" ? ({ on: " · ✦ ciel dans le MP4", unsolved: " · ⚠ ciel non résolu : pas de constellations (✦ Résoudre)",
        size: " · ⚠ ciel résolu dans un autre mode capteur : pas de constellations" }[s.sky_mp4] || "") : "") +
      (s.out ? ` → ${s.out}` : "");
    $("jsk-live").textContent = s.mode === "live" && s.recording ? "⏸ Arrêter l'enregistrement" : "⏺ Enregistrer";
    if (jskBits() !== jskShownBits) jskShowWeights();   // 12 / 16 bits (ClearHDR, SER)
    // Image suivante seulement quand la précédente est arrivée : sur un Wi-Fi
    // lent (2,4 GHz), une image pleine résolution (plusieurs Mo) met plus que
    // l'intervalle à venir, et la remplacer en cours l'annulerait — plus rien
    // ne s'afficherait. Garde-fou de 30 s si un chargement se perd.
    if (p.frames > 0 && (!jskImgSince || Date.now() - jskImgSince > 30000)) {
      jskImgSince = Date.now();
      $("jsk-image").src = "/api/jsk/image.jpg?t=" + jskImgSince;
    }
  } catch (e) {}
}
let jskImgSince = 0;   // début du chargement en cours de l'image JSK (0 = aucun)
for (const ev of ["load", "error"]) $("jsk-image").addEventListener(ev, () => { jskImgSince = 0; });
setInterval(jskRefresh, 1500);

// ── Galaxy (filtre de structure, fonctionnel) ──────────────────────────
// Curseurs : le libellé suit en direct, l'envoi se fait au relâchement
// (un passage de filtre coûte ~1 s en 1080p, inutile de les empiler).
const GX_SLIDERS = ["gx-enh", "gx-usm", "gx-sr", "gx-sk", "gx-smin", "gx-smax", "gx-ns"];
const gxFmt = (id, v) => (["gx-enh", "gx-usm"].includes(id) ? Number(v).toFixed(1)
  : id === "gx-sr" ? Number(v).toFixed(2) : String(Math.round(v)));
function gxSetSlider(id, v) { $(id).value = v; $(id + "-v").textContent = gxFmt(id, v); }
async function galaxyPost(path, body) {
  const r = await api("/api/galaxy/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
  });
  if (r.error) $("gx-status").textContent = "⚠ " + r.error;
  return r;
}
function gxShowParams(p) {
  if (!p) return;
  const map = { "gx-enh": "enhancement", "gx-usm": "usm_strength", "gx-sr": "star_reduction",
    "gx-sk": "star_kernel", "gx-smin": "sigma_min", "gx-smax": "sigma_max", "gx-ns": "n_scales" };
  for (const [id, k] of Object.entries(map)) if (p[k] !== undefined) gxSetSlider(id, p[k]);
}
GX_SLIDERS.forEach((id) => {
  const el = $(id);
  el.addEventListener("input", () => $(id + "-v").textContent = gxFmt(id, el.value));
  el.addEventListener("change", () => galaxyPost("config", { [el.dataset.key]: parseFloat(el.value) }));
});
$("gx-preset").addEventListener("change", async () => {
  const r = await galaxyPost("preset", { preset: parseInt($("gx-preset").value) });
  gxShowParams(r.params);
});
// Fusion HDR par image avant l'empilement propre à Galaxy (comme Rpicamera2)
const gxWeights = [100, 100, 100, 100, 100, 100, 100, 100];
const gxSendFusion = () => galaxyPost("config", { fusion_levels: parseInt($("gx-lv").value),
  fusion_weights: gxWeights.slice(0, parseInt($("gx-lv").value)) });
function gxShowFusion() {
  const n = parseInt($("gx-lv").value);
  $("gx-lv-v").textContent = n === 1 ? "1 (coupée)" : n;
  hdrWeightRows($("gx-weights"), gxWeights, n, camBits(), gxSendFusion);
}
$("gx-lv").addEventListener("input", gxShowFusion);
$("gx-lv").addEventListener("change", gxSendFusion);
gxShowFusion();
$("gx-stars").addEventListener("input", (e) => $("gx-stars-v").textContent = e.target.value);
$("gx-sigma").addEventListener("input", (e) => $("gx-sigma-v").textContent = Number(e.target.value).toFixed(1));
$("gx-kappa").addEventListener("input", (e) => $("gx-kappa-v").textContent = Number(e.target.value).toFixed(1));
const gxKappaVis = () => { const on = $("gx-stack").value !== "mean"; $("gx-kappa").hidden = $("gx-kappa-l").hidden = !on; };
$("gx-stack").addEventListener("change", gxKappaVis); gxKappaVis();
// Empilement caméra propre à Galaxy. Erreur gardée à l'écran : le
// rafraîchissement du statut (1 s) l'effacerait aussitôt.
let gxStartError = "";
function gxStackParams() {
  localStorage.setItem("galaxy.engine", $("gx-engine").value);
  return { engine: $("gx-engine").value, alignment_mode: $("gx-align").value, stacking_method: $("gx-stack").value,
           stacking_kappa: parseFloat($("gx-kappa").value),
           min_stars: parseInt($("gx-stars").value), star_sigma: parseFloat($("gx-sigma").value) };
}
async function gxStartStack(path, extra) {
  const r = await galaxyPost(path, { ...gxStackParams(), ...extra });
  gxStartError = r.error || (r.detail ? "réglage refusé" : "");
  if (!gxStartError) { $("gx-image").removeAttribute("src"); gxLastPasses = -1; }
}
const gxRaw = rawPoses("gx", "galaxy");
$("gx-start").addEventListener("click", () => gxStartStack("camera/start", gxRaw()));
// Rejeu : dossier de poses DNG/FITS (ou une pose : tout son dossier) ou SER
const gxrPick = wireBrowse("gxr", { title: "Vidéo SER ou dossier de poses FITS/DNG (Galaxy)",
                                    exts: [".ser", ".fits", ".fit", ".dng"], dirs: true });
$("gx-replay").addEventListener("click", () => {
  if (!gxrPick.ref) { gxStartError = "choisir une vidéo SER ou un dossier de poses (Parcourir…)"; return; }
  gxStartStack("replay", { rel: gxrPick.ref, bl_scale: 1.0 });
});
$("gx-stop").addEventListener("click", () => { gxStartError = ""; galaxyPost("camera/stop"); });
$("gx-engine").value = localStorage.getItem("galaxy.engine") || "multicam";
const gxStretch = stretchPanel("gx", "galaxy", "gx-image", { withAuto: true });
const gxColor = colorPanel("gx", "galaxy", () => {});   // le filtre repasse : l'image suit via passes
const gxPick = wireBrowse("gx", { title: "Image à filtrer (Galaxy)", exts: [".png", ".jpg", ".jpeg", ".tif", ".tiff", ".fits", ".fit"] });
$("gx-load").addEventListener("click", () => {
  if (!gxPick.ref) { $("gx-status").textContent = "Choisir une image (Parcourir…)"; return; }
  galaxyPost("source/file", { rel: gxPick.ref });
});
["png", "fits"].forEach((fmt) => $("gx-save-" + fmt).addEventListener("click", async () => {
  const r = await galaxyPost("save", { formats: [fmt] });
  if (r.saved) $("gx-status").textContent = "Sauvé : " + r.saved[fmt];
}));
// Comparaison avant/après : maintenir le bouton affiche l'image non filtrée
let gxBefore = false;
const gxShow = () => { $("gx-image").src = `/api/galaxy/image.jpg?before=${gxBefore ? 1 : 0}&t=${Date.now()}`; };
["pointerdown"].forEach((ev) => $("gx-before").addEventListener(ev, () => { gxBefore = true; gxShow(); }));
["pointerup", "pointerleave", "pointercancel"].forEach((ev) =>
  $("gx-before").addEventListener(ev, () => { if (gxBefore) { gxBefore = false; gxShow(); } }));

// Aligne les curseurs sur l'état serveur (preset/params) à l'ouverture
async function galaxySync() {
  try {
    const s = await api("/api/galaxy/status");
    $("gx-preset").value = String(s.preset);
    gxShowParams(s.params);
    $("gx-lv").value = s.fusion_levels;
    (s.fusion_weights || []).forEach((w, i) => { gxWeights[i] = w; });
    gxShowFusion();
  } catch (e) {}
}
let gxLastPasses = -1;
async function galaxyRefresh() {
  if (!$("view-galaxy").classList.contains("active")) return;
  try {
    const s = await api("/api/galaxy/status");
    let txt = s.source ? `${s.source === "replay" ? "Rejeu " : ""}${s.source_name}` : "aucune source";
    if (s.size) txt += ` ${s.size[0]}×${s.size[1]}`;
    gxStretch.sync(s.stretch);
    gxColor.sync(s.color);
    const run = s.stack.mode, p = s.stack.progress;
    $("gx-start").disabled = $("gx-replay").disabled = !!run;
    $("gx-stop").disabled = !run;
    if (s.source === "camera" || s.source === "replay") {
      const on = run === "live" || run === "replay";
      txt += ` · ${on ? (run === "replay" ? "rejeu en cours" : "empilement en cours") : run ? "arrêt en cours" : "arrêté"}` +
             ` — ${p.seen}${p.total ? "/" + p.total : ""} vues, ${p.stacked} empilées, ${p.rejected} rejetées` +
             (p.unreadable ? ` · ⚠ ${p.unreadable} poses illisibles sautées` : "") + rawText(s.stack.raw);
      const rep = s.stack.report;
      if (s.stack.engine === "multicam" && rep)
        txt += ` · ${rep.stars ?? "?"} étoiles, HFR ${rep.hfr != null ? rep.hfr.toFixed(1) : "?"} px, ${rep.hotPixels ?? 0} pixels chauds`;
      if (p.rejected >= 5 && p.stacked <= 1)
        txt += " ⚠ images rejetées : alignement impossible (trop peu d'étoiles ?). Allonger la pose, baisser les étoiles min ou le seuil, puis redémarrer";
    }
    if (gxStartError) txt += " · ⚠ " + gxStartError;
    txt += s.busy || s.pending ? " · traitement…" : (s.passes ? ` · filtré en ${s.elapsed_ms} ms` : "");
    if (s.error) txt += " · ⚠ " + s.error;
    $("gx-status").textContent = txt;
    if (s.passes !== gxLastPasses && !gxBefore) { gxLastPasses = s.passes; if (s.passes > 0) gxShow(); }
  } catch (e) {}
}
setInterval(galaxyRefresh, 1000);

// ── Collimation (fonctionnelle) ────────────────────────────────────────
// Les cercles arrivent en coordonnées de l'image analysée ; l'overlay SVG a
// le même viewBox et le même cadrage "contain" que l'image → superposition
// exacte quelle que soit la taille d'écran.
const CL_COLORS = { focuser: "rgb(0,255,0)", secondary: "rgb(0,255,255)", primary: "rgb(255,255,0)", camera: "rgb(255,80,80)" };
const SVGNS = "http://www.w3.org/2000/svg";
let clState = null;
let clBuilt = false;

async function collimPost(path, body) {
  const r = await api("/api/collim/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
  });
  if (r.error) $("cl-status").textContent = "⚠ " + r.error;
  return r;
}
function clCircleCfg(name, cfg) { return collimPost("config", { circles: { [name]: cfg } }); }

// Lignes de réglage par cercle (construites une fois depuis l'état serveur)
function buildCollimRows(s) {
  const box = $("cl-circles");
  box.innerHTML = "";
  $("cl-msel").innerHTML = "";
  for (const name of s.order) {
    const c = s.circles[name];
    const row = document.createElement("div");
    row.className = "cl-row";
    row.innerHTML = `
      <div class="cl-head">
        <input type="checkbox" data-en="${name}">
        <span class="sw" style="background:${CL_COLORS[name]}"></span>
        <span class="nm">${c.label}</span>
        <span class="ecc" id="cl-ecc-${name}"></span>
        <button data-lock="${name}" title="Verrouiller la position">Fixer</button>
      </div>
      <div class="cl-rng">
        <span id="cl-rv-${name}"></span>
        <input type="range" min="1" max="49" step="1" data-min="${name}">
        <input type="range" min="2" max="50" step="1" data-max="${name}">
      </div>`;
    box.appendChild(row);
    const o = document.createElement("option");
    o.value = name; o.textContent = c.label;
    $("cl-msel").appendChild(o);
  }
  box.querySelectorAll("[data-en]").forEach((el) => el.addEventListener("change", () =>
    clCircleCfg(el.dataset.en, { enabled: el.checked })));
  box.querySelectorAll("[data-lock]").forEach((el) => el.addEventListener("click", () =>
    collimPost("lock", { name: el.dataset.lock, locked: !el.classList.contains("on") })));
  const rangeLabel = (name) => {
    const mn = box.querySelector(`[data-min="${name}"]`).value, mx = box.querySelector(`[data-max="${name}"]`).value;
    $("cl-rv-" + name).textContent = `${mn}–${mx}%`;
  };
  box.querySelectorAll("[data-min],[data-max]").forEach((el) => {
    const name = el.dataset.min || el.dataset.max;
    el.addEventListener("input", () => rangeLabel(name));
    el.addEventListener("change", () => clCircleCfg(name, {
      min_pct: parseInt(box.querySelector(`[data-min="${name}"]`).value),
      max_pct: parseInt(box.querySelector(`[data-max="${name}"]`).value),
    }));
  });
  for (const name of s.order) {
    box.querySelector(`[data-min="${name}"]`).value = s.circles[name].min_pct;
    box.querySelector(`[data-max="${name}"]`).value = s.circles[name].max_pct;
    rangeLabel(name);
  }
  $("cl-sens").value = s.sensitivity; $("cl-sens-v").textContent = s.sensitivity;
  $("cl-int").value = s.detect_interval; $("cl-int-v").textContent = s.detect_interval;
  clBuilt = true;
}

function drawCollimOverlay(s) {
  const svg = $("cl-overlay");
  svg.innerHTML = "";
  if (!s.size) return;
  const [w, h] = s.size;
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  const sw = Math.max(2, Math.round(Math.min(w, h) / 300));
  const add = (tag, attrs) => {
    const el = document.createElementNS(SVGNS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
    svg.appendChild(el); return el;
  };
  const foc = s.circles.focuser.circle;
  for (const name of s.order) {
    const c = s.circles[name];
    if (!c.circle) continue;
    const [cx, cy, r] = c.circle;
    const col = CL_COLORS[name];
    add("circle", { cx, cy, r, fill: "none", stroke: col, "stroke-width": sw,
      "stroke-dasharray": c.locked ? `${sw * 4} ${sw * 3}` : "none" });
    add("circle", { cx, cy, r: sw * 2, fill: col });
    if (foc && name !== "focuser") add("line", { x1: foc[0], y1: foc[1], x2: cx, y2: cy, stroke: col, "stroke-width": sw });
  }
  if (foc) {   // réticule au centre du porte-oculaire
    const L = foc[2] * 0.15;
    add("line", { x1: foc[0] - L, y1: foc[1], x2: foc[0] + L, y2: foc[1], stroke: "#fff", "stroke-width": sw / 2, opacity: 0.6 });
    add("line", { x1: foc[0], y1: foc[1] - L, x2: foc[0], y2: foc[1] + L, stroke: "#fff", "stroke-width": sw / 2, opacity: 0.6 });
  }
}

async function collimRefresh(force) {
  if (!$("view-collim").classList.contains("active")) return;
  try {
    const s = await api("/api/collim/status");
    clState = s;
    if (!clBuilt || force) buildCollimRows(s);
    const box = $("cl-circles");
    for (const name of s.order) {
      const c = s.circles[name];
      box.querySelector(`[data-en="${name}"]`).checked = c.enabled;
      box.querySelector(`[data-lock="${name}"]`).classList.toggle("on", c.locked);
      $("cl-ecc-" + name).textContent = c.circle ? (c.ecc_px != null ? `${c.ecc_px}px` : "✓") : (c.enabled ? "…" : "");
    }
    $("cl-score").textContent = s.score == null ? "—" : s.score;
    $("cl-status").textContent = s.active
      ? `${s.source === "live" ? "● " : ""}${s.source_name} · ${s.frames} images · détection ${s.detect_ms} ms`
      : "arrêté";
    drawCollimOverlay(s);
  } catch (e) {}
}
setInterval(collimRefresh, 500);

$("cl-live").addEventListener("click", async () => {
  await collimPost("live");
  $("cl-image").src = "/preview.mjpeg";
  collimRefresh();
});
$("cl-stop").addEventListener("click", () => collimPost("stop"));
const clPick = wireBrowse("cl", { title: "Photo à analyser (Collimation)", exts: [".png", ".jpg", ".jpeg"] });
$("cl-load").addEventListener("click", async () => {
  if (!clPick.ref) { $("cl-status").textContent = "Choisir une photo (Parcourir…)"; return; }
  const r = await collimPost("file", { rel: clPick.ref });
  if (!r.error) $("cl-image").src = "/api/collim/source.jpg?t=" + Date.now();
});
[["cl-sens", "sensitivity"], ["cl-int", "detect_interval"]].forEach(([id, key]) => {
  $(id).addEventListener("input", () => $(id + "-v").textContent = $(id).value);
  $(id).addEventListener("change", () => collimPost("config", { [key]: parseInt($(id).value) }));
});

// Placement manuel : toucher l'image place le centre du cercle choisi,
// le curseur règle son rayon (en % de min(l,h), comme les plages).
$("cl-manual").addEventListener("change", () => $("cl-overlay").classList.toggle("manual", $("cl-manual").checked));
$("cl-msel").addEventListener("change", () => {
  const c = clState && clState.circles[$("cl-msel").value];
  if (c && c.circle && clState.size) {
    const pct = (c.circle[2] / Math.min(...clState.size)) * 100;
    $("cl-mr").value = pct.toFixed(1); $("cl-mr-v").textContent = pct.toFixed(1);
  }
});
function clPlace(cx, cy) {
  if (!clState || !clState.size) return;
  const r = (parseFloat($("cl-mr").value) / 100) * Math.min(...clState.size);
  collimPost("place", { name: $("cl-msel").value, cx, cy, r }).then(() => collimRefresh());
}
$("cl-overlay").addEventListener("pointerdown", (e) => {
  if (!$("cl-manual").checked || !clState || !clState.size) return;
  const svg = $("cl-overlay");
  const pt = svg.createSVGPoint(); pt.x = e.clientX; pt.y = e.clientY;
  const p = pt.matrixTransform(svg.getScreenCTM().inverse());
  clPlace(p.x, p.y);
});
$("cl-mr").addEventListener("input", () => $("cl-mr-v").textContent = $("cl-mr").value);
$("cl-mr").addEventListener("change", () => {
  const c = clState && clState.circles[$("cl-msel").value];
  if (c && c.circle) clPlace(c.circle[0], c.circle[1]);
});


// ── Mise en station (table équatoriale) ────────────────────────────────
let paState = null;
let paImgTimer = null;
// idle : état au démarrage du serveur, avant tout cycle → étape Réglages
const paPhase = (p) => (p === "verify" ? "capturing" : p.startsWith("live") ? "live" : p === "idle" ? "setup" : p);   // adjust : tel quel
const paCls = (am) => (Math.abs(am) < 5 ? "pa-ok" : Math.abs(am) < 15 ? "pa-warn" : "pa-bad");
const paFmt = (am) => {
  const a = Math.abs(am), sg = am >= 0 ? "+" : "−";
  return a < 1 ? `${sg}${Math.round(a * 60)}"` : a < 60 ? `${sg}${a.toFixed(1)}'` : `${sg}${(a / 60).toFixed(2)}°`;
};
async function polarPost(path, body) {
  const r = await api("/api/polar/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
  });
  if (r.error) $("pa-status").textContent = "⚠ " + r.error;
  else if (r.detail) $("pa-status").textContent = "⚠ valeur refusée";
  return r;
}
async function polarOpen() {
  // L'heure du navigateur (téléphone) sert de référence : le calcul dépend
  // du temps sidéral et le Pi n'a pas forcément de NTP sur le terrain.
  await polarPost("clock", { utc_ms: Date.now() });
  const s = await api("/api/polar/status");
  paFillSettings(s.settings);
  polarRender(s);
}
function paFillSettings(st) {
  $("pa-lat").value = st.lat; $("pa-lon").value = st.lon; $("pa-source").value = st.source;
  const pre = st.source === "camera" ? "camera" : "minicam";
  $("pa-focal").value = st[pre + "_focal_mm"]; $("pa-pixel").value = st[pre + "_pixel_um"];
  $("pa-stars").value = st[pre + "_max_stars"];
  document.querySelectorAll("#pa-n .btn").forEach((b) => b.classList.toggle("on", +b.dataset.n === st.n_captures));
  $("pa-n-note").textContent = st.n_captures === 3 ? "Mode rapide — solution exacte 3 points"
    : `Mode précision — ajustement moindres carrés sur ${st.n_captures} poses`;
  const mount = st.support === "mount";
  $("pa-support").value = st.support || "table";
  $("pa-mount-opts").hidden = !mount;
  $("pa-travel").value = st.mount_travel_deg; $("pa-dir").value = st.mount_dir; $("pa-auto").checked = !!st.mount_auto;
  const step = ((mount ? st.mount_travel_deg : 14) / Math.max(1, st.n_captures - 1)).toFixed(1);
  $("pa-instr").innerHTML = (mount ? [
    "Pointez une étoile brillante près du méridien et de l'équateur céleste, contrepoids en bas.",
    "Bloquez l'axe de déclinaison : seul l'axe AD tourne pendant le cycle.",
    st.mount_auto ? `Commencer : le M8S tourne l'axe AD de ${step}° ${st.mount_dir === "e" ? "vers l'Est" : "vers l'Ouest"} entre les poses (STOP dans Guidage, ou Annuler).`
      : `Commencer, puis tournez l'axe AD d'environ ${step}° entre les poses (raquette de la vue Guidage).`,
  ] : [
    "Pointez une étoile brillante près du méridien et de l'équateur céleste.",
    "Bloquez le tube : il ne doit plus bouger pendant tout le cycle.",
    "Ramenez la table en début de course, puis Commencer.",
  ]).map((t) => `<li>${t}</li>`).join("");
}
function paSettingsBody() {
  const pre = $("pa-source").value === "camera" ? "camera" : "minicam";
  return { lat: parseFloat($("pa-lat").value), lon: parseFloat($("pa-lon").value), source: $("pa-source").value,
    [pre + "_focal_mm"]: parseFloat($("pa-focal").value), [pre + "_pixel_um"]: parseFloat($("pa-pixel").value),
    [pre + "_max_stars"]: parseInt($("pa-stars").value) };
}
["pa-lat", "pa-lon", "pa-focal", "pa-pixel", "pa-stars"].forEach((id) =>
  $(id).addEventListener("change", async () => { const r = await polarPost("settings", paSettingsBody()); if (r.settings) paFillSettings(r.settings); }));
$("pa-support").addEventListener("change", async () => {
  const r = await polarPost("settings", { support: $("pa-support").value }); if (r.settings) paFillSettings(r.settings);
});
$("pa-travel").addEventListener("change", async () => {
  const r = await polarPost("settings", { mount_travel_deg: parseFloat($("pa-travel").value) }); if (r.settings) paFillSettings(r.settings);
});
$("pa-dir").addEventListener("change", async () => {
  const r = await polarPost("settings", { mount_dir: $("pa-dir").value }); if (r.settings) paFillSettings(r.settings);
});
$("pa-auto").addEventListener("change", async () => {
  const r = await polarPost("settings", { mount_auto: $("pa-auto").checked }); if (r.settings) paFillSettings(r.settings);
});
$("pa-resume").addEventListener("click", () => polarPost("auto").then(polarRefresh));
$("pa-source").addEventListener("change", async () => {
  const r = await polarPost("settings", { source: $("pa-source").value });
  if (r.settings) paFillSettings(r.settings);
  paSourceImage(true);
});
document.querySelectorAll("#pa-n .btn").forEach((b) => b.addEventListener("click", async () => {
  const r = await polarPost("settings", { n_captures: +b.dataset.n }); if (r.settings) paFillSettings(r.settings);
}));
$("pa-start").addEventListener("click", () => polarPost("start").then(polarRefresh));
$("pa-capture").addEventListener("click", () => polarPost("capture").then(polarRefresh));
$("pa-cancel").addEventListener("click", () => polarPost("cancel").then(polarRefresh));
$("pa-again").addEventListener("click", () => polarPost("start").then(polarRefresh));
$("pa-verify").addEventListener("click", () => polarPost("verify").then(polarRefresh));
$("pa-l-verify").addEventListener("click", () => polarPost("verify").then(polarRefresh));
$("pa-setup").addEventListener("click", () => polarPost("phase", { phase: "setup" }).then(polarRefresh));
$("pa-live").addEventListener("click", () => polarPost("phase", { phase: "live" }).then(polarRefresh));
$("pa-adjust").addEventListener("click", () => polarPost("phase", { phase: "adjust" }).then(polarRefresh));
$("pa-a-back").addEventListener("click", () => polarPost("phase", { phase: "result" }).then(polarRefresh));
$("pa-a-verify").addEventListener("click", () => polarPost("verify").then(polarRefresh));
$("pa-goto").addEventListener("click", () => polarPost("goto").then(polarRefresh));
$("pa-l-back").addEventListener("click", () => polarPost("phase", { phase: "result" }).then(polarRefresh));

// Image de la source de résolution (pendant réglages et poses)
$("pa-image").addEventListener("error", () => {
  if (paImgAdjust) return;   // pas encore d'image annotée (204) : on garde la précédente
  $("pa-image").style.visibility = "hidden";
  $("pa-status").textContent = $("pa-source").value === "camera"
    ? "Pas d'image de la caméra principale" : "MiniCam injoignable (vérifier minicam.address)";
});
$("pa-image").addEventListener("load", () => {
  $("pa-image").style.visibility = "";
  if ($("pa-status").textContent.includes("injoignable") || $("pa-status").textContent.startsWith("Pas d'image")) $("pa-status").textContent = "";
});
let paImgAdjust = false;
function paSourceImage(on, adjust = false) {
  const img = $("pa-image");
  if (paImgTimer) { clearInterval(paImgTimer); paImgTimer = null; }
  paImgAdjust = adjust;
  if (!on) { if (img.getAttribute("src")) img.removeAttribute("src"); return; }
  if (adjust) {   // image résolue + flèches, renouvelée à chaque résolution
    const tick = () => { img.src = "/api/polar/adjust.jpg?t=" + Date.now(); };
    tick(); paImgTimer = setInterval(tick, 1000); return;
  }
  if ($("pa-source").value === "camera") { img.src = "/preview.mjpeg"; return; }
  const tick = () => { img.src = "/api/minicam/finder_frame.jpg?t=" + Date.now(); };
  tick(); paImgTimer = setInterval(tick, 1000);
}

// Carte du pôle : N en haut, E à gauche (vue du ciel), échelle en minutes d'arc
function drawPolarChart(s) {
  const svg = $("pa-chart");
  const r = s.result;
  const full = r && r.total_error_arcmin > 45 ? 90 : 60;
  const sc = 90 / full, lat = (s.settings.lat * Math.PI) / 180;
  const pos = (res) => [-res.delta_az_arcmin * Math.cos(lat) * sc, -res.delta_alt_arcmin * sc];
  const el = [];
  for (const am of [5, 15, 30, 60, 90]) {
    if (am > full) break;
    el.push(`<circle r="${am * sc}" fill="none" stroke="#345" stroke-width="0.6"/>`,
      `<text x="${am * sc * 0.71 + 1}" y="${-am * sc * 0.71}" font-size="5" fill="#567">${am}'</text>`);
  }
  el.push(`<text x="0" y="-92" font-size="7" fill="#678" text-anchor="middle">N</text>`,
    `<text x="0" y="97" font-size="7" fill="#678" text-anchor="middle">S</text>`,
    `<text x="-95" y="2" font-size="7" fill="#678">E</text>`, `<text x="89" y="2" font-size="7" fill="#678">O</text>`);
  // Polaris tourne autour du pôle (angle horaire)
  const ha = (s.polaris.ha_deg * Math.PI) / 180, rho = s.polaris.rho_arcmin * sc;
  el.push(`<circle r="${rho}" fill="none" stroke="#a83" stroke-width="0.5" stroke-dasharray="2 2"/>`);
  if (rho < 95) el.push(`<circle cx="${rho * Math.sin(ha)}" cy="${-rho * Math.cos(ha)}" r="2.5" fill="#fd5"/>`,
    `<text x="${rho * Math.sin(ha) + 4}" y="${-rho * Math.cos(ha) + 2}" font-size="5" fill="#fd5">Polaris</text>`);
  el.push(`<path d="M-6 0H6M0-6V6" stroke="#cdf" stroke-width="1"/>`);   // pôle céleste
  for (const h of s.history || []) { const [x, y] = pos(h); el.push(`<circle cx="${x}" cy="${y}" r="2" fill="#566"/>`); }
  if (r) {
    const [x, y] = pos(r);
    const col = r.total_error_arcmin < 5 ? "#4c6" : r.total_error_arcmin < 15 ? "#e93" : "#e55";
    const cx = Math.max(-95, Math.min(95, x)), cy = Math.max(-95, Math.min(95, y));
    el.push(`<line x1="${cx}" y1="${cy}" x2="0" y2="0" stroke="${col}" stroke-width="0.8" stroke-dasharray="3 2"/>`,
      `<circle cx="${cx}" cy="${cy}" r="3.5" fill="${col}"/>`,
      `<text x="${cx + 5}" y="${cy - 4}" font-size="6" fill="${col}">axe table</text>`);
  }
  svg.innerHTML = el.join("");
}

function paGauge(id, am) {
  const f = Math.max(-1, Math.min(1, am / 20));   // ±20' pleine échelle
  $(id).style.left = `${50 + f * 50}%`;
}

function polarRender(s) {
  paState = s;
  const ph = paPhase(s.phase);
  document.querySelectorAll(".pa-panel").forEach((p) => p.classList.toggle("on", p.dataset.panel === ph));
  document.querySelectorAll("#pa-steps span").forEach((e) => e.classList.toggle("on", e.dataset.p === ph));
  const chart = ph === "result" || ph === "live";
  // display plutôt que l'attribut hidden, sans effet sur un <svg>
  $("pa-chart").style.display = chart ? "" : "none";
  $("pa-image").style.display = chart ? "none" : "";
  if (chart) { paSourceImage(false); drawPolarChart(s); }
  else if (ph === "adjust") { if (!paImgAdjust || !paImgTimer) paSourceImage(true, true); }
  else if (paImgAdjust || (!paImgTimer && !($("pa-image").getAttribute("src") || "").includes("mjpeg"))) paSourceImage(true);
  $("pa-clock").textContent = `Heure de calcul ${s.clock.utc.replace("T", " ").slice(0, 19)} UTC` +
    (Math.abs(s.clock.offset_s) > 2 ? ` (recalée de ${s.clock.offset_s} s sur ce navigateur)` : "");
  $("pa-optics").textContent = `${s.optics.scale_arcsec}"/px (pixel effectif ${s.optics.pixel_um} µm)`;

  if (ph === "capturing") {
    const verb = s.is_verify ? "Vérification" : "Pose";
    $("pa-cap-title").textContent = `${verb} ${Math.min(s.done + 1, s.n_captures)} / ${s.n_captures}`;
    $("pa-cap-bar").style.width = `${(100 * s.done) / s.n_captures}%`;
    const a = s.auto || {}, mount = s.support === "mount";
    $("pa-cap-instr").textContent = a.enabled
      ? (a.stage === "rotation" ? `Rotation de l'axe AD par le M8S : ${a.progress_deg.toFixed(1)}° / ${s.step_deg}°`
        : a.running ? "Pose et résolution…" : "Cycle automatique arrêté : Reprendre, ou Annuler.")
      : mount ? (s.done === 0 ? "Axe de déclinaison bloqué, capturez." : `Tournez l'axe AD d'environ ${s.step_deg}° (raquette de la vue Guidage) puis capturez.`)
      : s.done === 0 ? "Table en début de course, tube bloqué."
      : `Faites tourner la table d'environ ${s.step_deg}° puis capturez.`;
    $("pa-capture").hidden = !!a.enabled;
    $("pa-resume").hidden = !(a.enabled && !a.running && !s.solving);
    $("pa-cap-solve").textContent = s.solving ? "Résolution ASTAP en cours…"
      : s.error ? "⚠ " + s.error
      : s.last_solve && s.last_solve.success ? `Dernière résolution en ${s.last_solve.elapsed_s.toFixed(1)} s (champ ${s.last_solve.field_w_deg.toFixed(2)}°)` : "";
    $("pa-cap-list").innerHTML = s.captures.map((c, i) =>
      `<li>#${i + 1} RA ${c.ra.toFixed(3)}° Déc ${c.dec.toFixed(3)}°${c.imu ? " · IMU" : ""}</li>`).join("");
    $("pa-capture").disabled = s.solving;
  }
  if (ph === "result" && s.result) {
    const r = s.result;
    $("pa-total").textContent = `${r.total_error_arcmin.toFixed(1)}'`;
    $("pa-total").className = paCls(r.total_error_arcmin);
    $("pa-dalt").textContent = paFmt(r.delta_alt_arcmin); $("pa-dalt").className = paCls(r.delta_alt_arcmin);
    $("pa-daz").textContent = paFmt(r.delta_az_arcmin); $("pa-daz").className = paCls(r.delta_az_arcmin);
    $("pa-alt-hint").textContent = Math.abs(r.delta_alt_arcmin) < 1 ? "✓ OK" : r.alt_hint;
    $("pa-az-hint").textContent = Math.abs(r.delta_az_arcmin) < 1 ? "✓ OK" : r.az_hint;
    $("pa-res-note").textContent = `${r.n_captures} poses` + (r.residual_rms_arcsec != null ? ` · résidu ${r.residual_rms_arcsec.toFixed(0)}"` : "") +
      (r.outliers_indices && r.outliers_indices.length ? ` · poses douteuses : ${r.outliers_indices.map((i) => "#" + (i + 1)).join(", ")}` : "");
    $("pa-live").disabled = !s.imu.has_target;
    $("pa-live").title = s.imu.has_target ? "" : "Pas d'IMU MiniCam pendant les poses";
    // Efficacité des vis au dernier pointage du cycle (réglage sur l'image)
    const g = s.geometry, gt = s.goto || {};
    $("pa-goto").hidden = !gt.available;
    $("pa-goto").disabled = gt.state === "running";
    $("pa-goto").textContent = gt.state === "running" ? "GoTo Polaire en cours…" : "GoTo Polaire";
    $("pa-geo").textContent = (g ? (g.ok
        ? `Champ favorable au réglage sur l'image (vis de hauteur ${Math.round(g.alt * 100)} %, d'azimut ${Math.round(g.az * 100)} %).`
        : `⚠ Champ défavorable : ${g.alt < g.az ? "la vis de hauteur" : "la vis d'azimut"} n'y déplace presque pas les étoiles. ` +
          (gt.available ? "GoTo Polaire d'abord." : s.support === "mount" ? "Pointez vers la Polaire ou le méridien à mi-hauteur." : "Prochain cycle : visez le méridien ou la Polaire, loin de l'horizon Est/Ouest et du zénith."))
      : "") + (gt.state && gt.state !== "running" && gt.state !== "done" ? ` ⚠ GoTo ${gt.state}` : gt.state === "done" ? " GoTo Polaire terminé." : "");
  }
  if (ph === "adjust") {
    const a = s.adjust || {}, mount = s.support === "mount";
    $("pa-a-instr").textContent = a.blocked
      ? "⚠ " + a.error + ". " + ((s.goto || {}).available ? "Revenez au Résultat et faites GoTo Polaire."
        : mount ? "Pointez vers la Polaire ou le méridien à mi-hauteur, puis relancez." : "Refaites un cycle en visant le méridien ou la Polaire.")
      : !a.ref
      ? (a.error ? "⚠ " + a.error + " — nouvel essai…" : "Image de référence en cours : ne touchez pas encore aux vis.")
      : "Tournez les vis : les flèches et les valeurs se mettent à jour à chaque image résolue. Amenez l'étoile cerclée dans la cible.";
    if (a.ref) {
      $("pa-a-total").textContent = `${a.total_arcmin.toFixed(1)}'`; $("pa-a-total").className = paCls(a.total_arcmin);
      $("pa-a-alt").textContent = paFmt(a.delta_alt_arcmin); $("pa-a-alt").className = paCls(a.delta_alt_arcmin);
      $("pa-a-az").textContent = paFmt(a.delta_az_arcmin); $("pa-a-az").className = paCls(a.delta_az_arcmin);
      $("pa-a-alt-hint").textContent = Math.abs(a.delta_alt_arcmin) < 1 ? "✓ OK" : a.alt_hint;
      $("pa-a-az-hint").textContent = Math.abs(a.delta_az_arcmin) < 1 ? "✓ OK" : a.az_hint;
      paGauge("pa-ga-alt", a.delta_alt_arcmin); paGauge("pa-ga-az", a.delta_az_arcmin);
    }
    const geo = a.geometry && !a.geometry.ok ? " · ⚠ champ défavorable : valeurs peu fiables" : "";
    const trk = { stopped: " · suivi de la monture coupé (rétabli en sortant)", manual: " · ⚠ coupez le suivi de la monture", off: "" }[a.tracking] || "";
    $("pa-a-note").textContent = (a.ref ? `${a.solves} images résolues · ${a.cycle_s} s par image · tourné : hauteur ${a.turned_alt_arcmin}', azimut ${a.turned_az_arcmin}'` : "") +
      (a.ref && a.error ? ` · ⚠ ${a.error}` : "") + trk + geo + (mount ? "" : " · table à l'arrêt");
  }
  if (ph === "live") {
    $("pa-live-imu").textContent = s.imu.connected ? "IMU MiniCam connectée" : "⚠ IMU MiniCam non connectée";
    const l = s.live;
    for (const [k, id, hint] of [["delta_alt_arcmin", "alt", (v) => (v > 0 ? "↓ Baisser côté Nord" : "↑ Lever côté Nord")],
                                  ["delta_az_arcmin", "az", (v) => (v > 0 ? "← Vers l'Ouest" : "→ Vers l'Est")]]) {
      const v = l ? l[k] : null;
      $(`pa-l-${id}`).textContent = v == null ? "—" : paFmt(v);
      $(`pa-l-${id}`).className = v == null ? "" : paCls(v);
      $(`pa-l-${id}-hint`).textContent = v == null ? "" : Math.abs(v) < 1 ? "✓ OK — écart < 1'" : hint(v);
      if (v != null) paGauge(`pa-g-${id}`, v);
    }
  }
}
async function polarRefresh() {
  if (!$("view-polar").classList.contains("active")) { paSourceImage(false); return; }
  try { polarRender(await api("/api/polar/status")); } catch (e) {}
}
setInterval(polarRefresh, 700);

// ── Réseau : bascule Wi-Fi maison ↔ point d'accès terrain ──────────────
async function networkRefresh(fill) {
  if (!$("view-network").classList.contains("active")) return;
  try {
    const n = await api("/api/network");
    const lbl = { hotspot: "Point d'accès (mode distant)", client: "Wi-Fi maison (mode local)", off: "Wi-Fi inactif" }[n.mode];
    $("net-mode").textContent = lbl + (n.ssid ? ` — ${n.ssid}` : "") +
      (n.mode === "hotspot" && n.hotspot ? ` · ${n.hotspot.band_label}` : "");
    $("net-detail").textContent = `wlan0 ${n.wlan0_ip || "sans IP"} · eth0 ${n.eth0_ip || "débranché"}` +
      (n.mode === "hotspot" ? ` · ${n.clients.length} appareil(s) connecté(s)` : "");
    $("net-ap").textContent = n.hotspot
      ? `Réseau « ${n.hotspot.ssid} »` + (n.hotspot.psk ? `, mot de passe « ${n.hotspot.psk} »` : "") +
        `, adresse http://192.168.4.1:${location.port || 80}/`
      : "Profil absent : lancer rpicamera3-net-init (voir deploy/README.md)";
    // bande : celle du profil tant que l'utilisateur n'en a pas choisi une
    if (n.hotspot && !document.querySelector('input[name="net-band"]:checked'))
      document.querySelector(`input[name="net-band"][value="${n.hotspot.band}"]`).checked = true;
    const chosen = (document.querySelector('input[name="net-band"]:checked') || {}).value;
    $("net-hotspot").disabled = !n.hotspot || (n.mode === "hotspot" && chosen === n.hotspot.band);
    $("net-hotspot").textContent = n.mode === "hotspot" ? "Changer de bande" : "Activer le point d'accès";
    $("net-client").disabled = n.mode === "client" && !$("net-profile").value;
    if (fill) {
      const sel = $("net-profile"), cur = sel.value;
      sel.innerHTML = '<option value="">Le meilleur réseau visible</option>' +
        n.known.map((k) => `<option>${k}</option>`).join("");
      sel.value = cur;
    }
    const mc = n.multicam || {};
    $("net-mc").textContent = !mc.installed ? "Non installé (voir deploy/README.md)"
      : !mc.present ? "Clé Wi-Fi USB absente"
      : mc.active ? (mc.m8s ? "Actif — M8S connecté" : "Actif — M8S pas encore connecté") +
                    (mc.clients.length ? ` · ${mc.clients.length} appareil(s)` : "")
      : "Arrêté";
    $("net-mc-btn").textContent = mc.active ? "Arrêter MULTICAM" : "Activer MULTICAM";
    $("net-mc-btn").disabled = !mc.installed || (!mc.active && (!mc.present || n.mode === "hotspot"));
    $("net-mc-btn").dataset.on = mc.active ? "" : "1";
    const ls = n.last_switch;
    if (ls && ls.mode && !$("net-status").dataset.pending)
      $("net-status").textContent = `Dernière bascule (${ls.mode}) : ${ls.ok ? "réussie" : "échec — " + ls.detail} en ${ls.seconds} s`;
  } catch (e) { /* bascule en cours : la page peut perdre le serveur un instant */ }
}
async function networkSwitch(mode) {
  const body = { mode };
  if (mode === "client" && $("net-profile").value) body.profile = $("net-profile").value;
  if (mode === "hotspot") body.band = (document.querySelector('input[name="net-band"]:checked') || {}).value;
  if (mode === "hotspot" && !confirm("Activer le point d'accès ? Le Wi-Fi maison du Pi sera coupé (Ethernet et écran local restent actifs).")) return;
  const r = await api("/api/network/mode", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  $("net-status").textContent = r.error ? "⚠ " + r.error : r.hint;
  $("net-status").dataset.pending = r.error ? "" : "1";
  setTimeout(() => { delete $("net-status").dataset.pending; }, 15000);
}
$("net-hotspot").addEventListener("click", () => networkSwitch("hotspot"));
$("net-mc-btn").addEventListener("click", async () => {
  const on = !!$("net-mc-btn").dataset.on;
  $("net-mc-btn").disabled = true;
  const r = await api("/api/network/multicam", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ on }),
  });
  $("net-status").textContent = r.error ? "⚠ " + r.error : r.hint;
  networkRefresh(false);
});
$("net-client").addEventListener("click", () => networkSwitch("client"));
$("net-profile").addEventListener("change", () => networkRefresh(false));
document.querySelectorAll('input[name="net-band"]').forEach((r) => r.addEventListener("change", () => networkRefresh(false)));
setInterval(() => networkRefresh(false), 3000);

// ── MiniCam : finder inline + lien ──────────────────────────────────────
let minicamTimer = null;
async function initMiniCam() {
  try {
    const info = await api("/api/minicam/info");
    $("tab-minicam").hidden = !info.configured;
    if (!info.configured) { if (minicamTimer) { clearInterval(minicamTimer); minicamTimer = null; } return; }
    $("minicam-ui-link").href = info.ui_url || "#";
    if (!minicamTimer) {
      const f = $("minicam-finder");
      minicamTimer = setInterval(() => { f.src = "/api/minicam/finder_frame.jpg?t=" + Date.now(); }, 250);
      f.onerror = () => { $("minicam-status").textContent = "MiniCam injoignable"; };
      f.onload = () => { $("minicam-status").textContent = ""; };
    }
  } catch (e) {}
}
initMiniCam();
setInterval(initMiniCam, 10000);

// ── Outils d'affichage (viewer.js) : plein écran, histogramme, mise au point
attachViewer("preview-wrap", "preview", { focus: true });
attachViewer("lucky-wrap", "lucky-stack", { status: "lk-status" });
attachViewer("livestk-wrap", "livestk-stack", { status: "ls-status" });
attachViewer("jsk-wrap", "jsk-image", { focus: true, status: "jsk-status" });
attachViewer("gx-wrap", "gx-image", { status: "gx-status" });
attachViewer("cl-wrap", "cl-image", { dblclick: false });   // le placement manuel utilise les clics
attachViewer("pa-wrap", "pa-image", { hist: false });
attachViewer("minicam-finder-wrap", "minicam-finder", { focus: true });

// ── Mode distant (écran du Pi) ──────────────────────────────────────────
// Sur l'écran local, les pages Multicam n'ont pas d'intérêt (le Pi
// calculerait pour son propre navigateur) : le bouton « Navigateur » y
// devient « Mode distant » — interface au repos + adresses à ouvrir ailleurs.
const ON_PI = ["127.0.0.1", "localhost", "::1"].includes(location.hostname);
if (ON_PI) {
  const link = $("mc-link");
  // …/#remote : ouvre directement en mode distant
  if (location.hash === "#remote") setTimeout(() => link.click(), 0);
  link.textContent = "Mode distant";
  link.title = "Mettre l'écran local au repos et afficher les adresses où se connecter";
  link.addEventListener("click", (e) => {
    e.preventDefault();
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    showView("remote");
    link.classList.add("active");
  });
}
// ── Écran du Pi : couper/rallumer depuis un appareil distant ─────────────
// (lumière gênante pendant une prise de vue ; seule la sortie HDMI est
// coupée, captures et kiosk continuent). Absent sur l'écran du Pi lui-même :
// on ne pourrait plus le rallumer.
if (!ON_PI) {
  const btn = $("screen-toggle");
  const show = (r) => {
    if (!r || r.error) return;
    btn.hidden = false;
    btn.classList.toggle("off", !r.on);
    btn.title = r.on ? "Écran du Pi allumé : appuyer pour le couper (les captures continuent)"
                     : "Écran du Pi coupé : appuyer pour le rallumer";
    btn.dataset.on = r.on ? "1" : "";
  };
  api("/api/app/screen").then(show).catch(() => {});
  btn.addEventListener("click", async () => {
    try {
      show(await api("/api/app/screen", { method: "POST", headers: { "Content-Type": "application/json" },
                                          body: JSON.stringify({ on: !btn.dataset.on }) }));
    } catch (e) {}
  });
}
// ── Quitter (écran du Pi) ───────────────────────────────────────────────
if (ON_PI) {
  $("quit-open").hidden = false;
  $("quit-open").addEventListener("click", async () => {
    $("quit-msg").textContent = "";
    $("quit-all").disabled = false;
    $("quit-box").hidden = false;
    try {
      const r = await api("/api/app/busy");
      $("quit-all").disabled = !!r.busy;
      if (r.busy) $("quit-msg").textContent = `⚠ ${r.busy} en cours : l'arrêter avant de tout quitter.`;
    } catch (e) {}
  });
  $("quit-no").addEventListener("click", () => { $("quit-box").hidden = true; });
  const quit = async (scope) => {
    const r = await api("/api/app/quit", { method: "POST", headers: { "Content-Type": "application/json" },
                                           body: JSON.stringify({ scope }) });
    $("quit-msg").textContent = r.error ? "⚠ " + r.error : "Fermeture…";
  };
  $("quit-ui").addEventListener("click", () => quit("ui"));
  $("quit-all").addEventListener("click", () => quit("all"));
}
// ── Choix du mode de traitement (accès distant) ─────────────────────────
// Avant de commencer : calculs sur le Pi 5 (cette interface) ou dans le
// navigateur (pages Multicam, WebGPU). Choix mémorisable par appareil ;
// « ⇄ » (ici et dans les pages Multicam) ramène à ce choix (/?choose).
const PROC_KEY = "procMode";   // "pi" | "web:<page Multicam>"
const procSaved = () => { try { return localStorage.getItem(PROC_KEY); } catch (e) { return null; } };
function procRemember(v) {
  try { $("ch-remember").checked ? localStorage.setItem(PROC_KEY, v) : localStorage.removeItem(PROC_KEY); } catch (e) {}
}
if (!ON_PI) {
  const saved = procSaved();
  const force = new URLSearchParams(location.search).has("choose");
  if (!force && saved && saved.startsWith("web:")) location.replace("/mc/" + saved.slice(4));
  else if (force || saved !== "pi") $("chooser").hidden = false;
  $("ch-remember").checked = !!saved;
  $("ch-pi").addEventListener("click", () => {
    procRemember("pi");
    $("chooser").hidden = true;
    history.replaceState(null, "", "/");
  });
  document.querySelectorAll("[data-mc]").forEach((b) => b.addEventListener("click", () => {
    procRemember("web:" + b.dataset.mc);
    location.href = "/mc/" + b.dataset.mc;
  }));
  const link = $("mc-link");
  link.textContent = "⇄ Mode";
  link.title = "Changer de mode de traitement (Pi 5 ou navigateur)";
  link.addEventListener("click", (e) => { e.preventDefault(); $("chooser").hidden = false; });
  rc3GpuCheck().then((r) => {
    $("ch-gpu").textContent = r.gpu ? `⚡ GPU disponible : calcul WebGPU (${r.why})`
      : `🐢 Pas de WebGPU ici : calcul sur le processeur, plus lent — ${r.why}`;
    $("ch-gpu").classList.add(r.gpu ? "ok" : "cpu");
  });
}
$("rm-exit").addEventListener("click", () => {
  showView("capture");
  document.querySelector('.tab[data-view="capture"]').classList.add("active");
});
async function remoteRefresh() {
  if (!$("view-remote").classList.contains("active")) return;
  try {
    const r = await api("/api/network/remote");
    $("rm-list").innerHTML = "";
    const h = r.hotspot;   // point d'accès en premier : c'est lui qu'on rejoint sur le terrain
    if (h) $("rm-list").insertAdjacentHTML("beforeend", `<div class="rm-addr">${h.qr}<div><label>Point d'accès du Pi (scanner pour rejoindre)</label>` +
      `<div class="rm-url">${h.ssid}</div><p class="pa-note">Mot de passe : <b>${h.psk}</b></p></div></div>`);
    for (const a of r.addresses) {
      const box = document.createElement("div");
      box.className = "rm-addr";
      box.innerHTML = `${a.qr}<div><label>${a.label}</label><div class="rm-url">${a.ui}</div>` +
        `<p class="pa-note">Pages Multicam : ${a.mc}</p></div>`;
      $("rm-list").appendChild(box);
    }
    const n = r.network;
    let net = n.mode === "hotspot" ? `Point d'accès « ${n.hotspot ? n.hotspot.ssid : "?"} » (${n.hotspot ? n.hotspot.band_label : ""}), ${n.clients.length} appareil(s) connecté(s)`
      : n.mode === "client" ? `Wi-Fi « ${n.ssid || n.connection} »` : "Wi-Fi coupé";
    net += ` · flux RAW en cours : ${r.raw_clients}`;
    $("rm-net").textContent = net;
    $("rm-https").textContent = r.https ? "HTTPS actif : les pages Multicam calculent en WebGPU sur l'appareil distant."
      : "⚠ HTTPS non configuré (tools/rpicamera3-tls-setup) : les pages Multicam calculeront sur le processeur de l'appareil distant, sans WebGPU.";
  } catch (e) {}
}
setInterval(remoteRefresh, 5000);

// ── Disposition bureau / mobile ─────────────────────────────────────────
// Automatique selon la largeur (téléphone en portrait), ou choix forcé par
// le bouton, mémorisé sur cet appareil. L'écran 7" du Pi reste en bureau.
const mqNarrow = matchMedia("(max-width: 760px)");
const layoutPref = () => { try { return localStorage.getItem("layout") || "auto"; } catch (e) { return "auto"; } };
function applyLayout() {
  const pref = layoutPref();
  const mobile = !ON_PI && (pref === "mobile" || (pref === "auto" && mqNarrow.matches));
  document.body.classList.toggle("mobile", mobile);
  $("layout-toggle").textContent = mobile ? "🖥" : "📱";
  $("layout-toggle").title = mobile ? "Passer en disposition bureau" : "Passer en disposition mobile";
}
$("layout-toggle").hidden = ON_PI;
$("layout-toggle").addEventListener("click", () => {
  const next = document.body.classList.contains("mobile") ? "desktop" : "mobile";
  try { localStorage.setItem("layout", next); } catch (e) {}
  applyLayout();
});
mqNarrow.addEventListener("change", applyLayout);
applyLayout();
