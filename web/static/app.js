"use strict";

const $ = (id) => document.getElementById(id);
const api = (path, opts) => fetch(path, opts).then((r) => r.json());

// ── Navigation par onglets ──────────────────────────────────────────────
function showView(view) {
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
  $("view-" + view).classList.add("active");
  if (view === "gallery") loadGallery();
  if (view === "lucky") loadSerFiles("lk-serfile");
  if (view === "live") loadSerFiles("ls-serfile");
  if (view === "jsk") loadSerFiles("jsk-serfile");
  if (view === "galaxy") { loadGalaxyFiles(); galaxySync(); }
  if (view === "collim") { loadCollimFiles(); collimRefresh(true); }
}

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    showView(tab.dataset.view);
    tab.classList.add("active");   // après showView, qui retire l'état actif
  });
});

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

$("gain-slider").addEventListener("input", (e) => {
  const v = parseFloat(e.target.value); $("gain-value").textContent = v.toFixed(1); sendGain(v);
});
$("exp-slider").addEventListener("input", (e) => {
  const v = parseFloat(e.target.value); $("exp-value").textContent = v; sendExp(v);
});

// ── Capture photo ───────────────────────────────────────────────────────
document.querySelectorAll("[data-capture]").forEach((b) => {
  b.addEventListener("click", async () => {
    b.disabled = true;
    try { await fetch("/api/capture/" + b.dataset.capture); $("rec-status").textContent = "Photo enregistrée"; }
    finally { b.disabled = false; }
  });
});

// ── Enregistrement (vidéo / timelapse / allsky / stop) ──────────────────
document.querySelectorAll("[data-rec]").forEach((b) => {
  b.addEventListener("click", () => startRecording(b.dataset.rec));
});
async function startRecording(kind) {
  const duration = parseFloat($("rec-duration").value) || 30;
  const interval = parseFloat($("rec-interval").value) || 30;
  let res;
  if (kind === "stop") res = await api("/api/record/stop", { method: "POST" });
  else {
    let path, body;
    if (kind === "video-ser") { path = "/api/record/video"; body = { format: "ser", duration_s: duration }; }
    else if (kind === "video-h264") { path = "/api/record/video"; body = { format: "h264", duration_s: duration }; }
    else if (kind === "timelapse") { path = "/api/record/timelapse"; body = { interval_s: interval }; }
    else if (kind === "allsky") { path = "/api/record/allsky"; body = { interval_s: interval }; }
    res = await api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }
  $("rec-status").textContent = res.error ? "⚠ " + res.error : JSON.stringify(res);
}
async function refreshRecStatus() {
  try {
    const s = await api("/api/record/status");
    if (s.active) {
      $("rec-status").textContent = `● enreg. ${s.frames || 0} frames` +
        (s.gain ? ` gain ${s.gain}` : "") + (s.session_id ? ` [${s.session_id}]` : "");
    }
  } catch (e) {}
}
setInterval(refreshRecStatus, 2000);

// ── Galerie ─────────────────────────────────────────────────────────────
$("gallery-cat").addEventListener("change", loadGallery);
async function loadGallery() {
  const cat = $("gallery-cat").value;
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
      el.innerHTML = `${thumb}<div class="meta"><a href="${fileUrl}" download>${it.name}</a><br>${it.size_mb} Mo</div>`;
      grid.appendChild(el);
    }
  } catch (e) { $("gallery-grid").innerHTML = "<p style='color:var(--dim)'>Galerie indisponible</p>"; }
}

// ── Lucky Stack (mode de traitement, fonctionnel) ───────────────────────
$("lk-buffer").addEventListener("input", (e) => $("lk-buf-v").textContent = e.target.value);
$("lk-sr").addEventListener("input", (e) => $("lk-sr-v").textContent = e.target.value);

function luckyParams() {
  return { buffer_size: parseInt($("lk-buffer").value), search_radius: parseInt($("lk-sr").value) };
}
async function luckyPost(path, body) {
  const r = await api("/api/lucky/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
  });
  $("lk-status").textContent = r.error ? "⚠ " + r.error : JSON.stringify(r);
  return r;
}
$("lk-live").addEventListener("click", () =>
  luckyPost("live", { ...luckyParams(), restack_interval_s: 5, record_ser: $("lk-recser").checked }));
$("lk-stop").addEventListener("click", () => luckyPost("stop"));
$("lk-save").addEventListener("click", () => luckyPost("save"));
$("lk-replay").addEventListener("click", () => {
  const rel = $("lk-serfile").value;
  if (!rel) { $("lk-status").textContent = "Choisir un fichier SER"; return; }
  luckyPost("replay", { rel, bl_scale: $("lk-ser-ext").checked ? 1.0 : 16.0, ...luckyParams() });
});

async function luckyRefresh() {
  if (!$("view-lucky").classList.contains("active")) return;
  try {
    const s = await api("/api/lucky/status");
    const p = s.progress || {};
    let txt = `${s.mode || "arrêté"} — ${p.ingested || 0}` + (p.total ? "/" + p.total : "") + ` frames, ${p.stacks || 0} stacks`;
    if (s.last) txt += ` · dernier: ${s.last.n_frames}f ${s.last.n_aps}AP q=${s.last.mean_quality} ${s.last.elapsed_ms}ms`;
    $("lk-status").textContent = txt;
    if (p.stacks > 0) $("lucky-stack").src = "/api/lucky/stack.jpg?t=" + Date.now();
  } catch (e) {}
}
setInterval(luckyRefresh, 2000);

// Peupler la liste des SER quand on ouvre l'onglet Lucky
async function loadSerFiles(selId) {
  try {
    const d = await api("/api/gallery/list/videos");
    const sel = $(selId);
    const cur = sel.value;
    sel.innerHTML = '<option value="">— choisir —</option>';
    for (const it of d.items.filter((i) => i.type === "ser")) {
      const o = document.createElement("option");
      o.value = it.rel; o.textContent = `${it.name} (${it.size_mb} Mo)`;
      sel.appendChild(o);
    }
    sel.value = cur;
  } catch (e) {}
}

// ── Live Stack (mode de traitement, fonctionnel) ────────────────────────
$("ls-stars").addEventListener("input", (e) => $("ls-stars-v").textContent = e.target.value);
function liveParams() {
  return {
    alignment_mode: $("ls-align").value,
    stacking_method: $("ls-stack").value,
    min_stars: parseInt($("ls-stars").value),
  };
}
async function livePost(path, body) {
  const r = await api("/api/live/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
  });
  $("ls-status").textContent = r.error ? "⚠ " + r.error : JSON.stringify(r);
  return r;
}
$("ls-live").addEventListener("click", () => livePost("live", liveParams()));
$("ls-stop").addEventListener("click", () => livePost("stop"));
$("ls-save").addEventListener("click", () => livePost("save"));
$("ls-replay").addEventListener("click", () => {
  const rel = $("ls-serfile").value;
  if (!rel) { $("ls-status").textContent = "Choisir une source"; return; }
  livePost("replay", { rel, bl_scale: 1.0, ...liveParams() });
});
// Étirement : libellés en direct, envoi au relâchement, ré-affichage immédiat
// côté serveur (même après l'arrêt de l'empilement).
const LS_ST = { black: 1, white: 2, gamma: 2, asinh: 0, D: 2, b: 2, SP: 3, LP: 3, HP: 3 };
function lsStretchVisible() {
  const m = $("ls-st-method").value;
  document.querySelectorAll("#ls-stretch [data-for]").forEach((d) => d.hidden = d.dataset.for !== m);
}
function lsShowStretch(p) {
  if (!p) return;
  $("ls-st-method").value = p.method;
  const map = { black: "black_pct", white: "white_pct", gamma: "gamma", asinh: "asinh_factor",
    D: "ghs_D", b: "ghs_b", SP: "ghs_SP", LP: "ghs_LP", HP: "ghs_HP" };
  for (const [id, k] of Object.entries(map)) {
    $("ls-st-" + id).value = p[k];
    $("ls-st-" + id + "-v").textContent = Number(p[k]).toFixed(LS_ST[id]);
  }
  lsStretchVisible();
}
async function lsStretchPost(body) {
  const r = await api("/api/live/stretch", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (r.detail) { $("ls-status").textContent = "⚠ réglage refusé"; return; }
  lsShowStretch(r.stretch);
  $("livestk-stack").src = "/api/live/stack.jpg?t=" + Date.now();
}
Object.keys(LS_ST).forEach((id) => {
  const el = $("ls-st-" + id);
  el.addEventListener("input", () => $("ls-st-" + id + "-v").textContent = Number(el.value).toFixed(LS_ST[id]));
  el.addEventListener("change", () => lsStretchPost({ [el.dataset.key]: parseFloat(el.value) }));
});
$("ls-st-method").addEventListener("change", () => { lsStretchVisible(); lsStretchPost({ method: $("ls-st-method").value }); });
lsStretchVisible();
function drawLiveHist(h) {
  const c = $("ls-hist"), g = c.getContext("2d");
  g.clearRect(0, 0, c.width, c.height);
  if (!h || !h.length) return;
  const mx = Math.max(...h.slice(1, -1), 1), bw = c.width / h.length;
  g.fillStyle = getComputedStyle(document.body).getPropertyValue("--accent");
  h.forEach((v, i) => { const hh = Math.min(1, v / mx) * c.height; g.fillRect(i * bw, c.height - hh, bw - 1, hh); });
}
let lsStretchSynced = false;

async function liveRefresh() {
  if (!$("view-live").classList.contains("active")) return;
  try {
    const s = await api("/api/live/status");
    if (!lsStretchSynced) { lsShowStretch(s.stretch); lsStretchSynced = true; }
    drawLiveHist(s.hist);
    const p = s.progress || {};
    $("ls-status").textContent = `${s.mode || "arrêté"} — ${p.seen || 0}` +
      (p.total ? "/" + p.total : "") + ` vues, ${p.stacked || 0} empilées, ${p.rejected || 0} rejetées`;
    if (p.stacked > 0) $("livestk-stack").src = "/api/live/stack.jpg?t=" + Date.now();
  } catch (e) {}
}
setInterval(liveRefresh, 2000);

// ── JSK Live (mode de traitement, fonctionnel) ──────────────────────────
[["jsk-sc","jsk-sc-v"],["jsk-bc","jsk-bc-v"],["jsk-ds","jsk-ds-v"]].forEach(([s,v]) =>
  $(s).addEventListener("input", (e) => $(v).textContent = e.target.value));
function jskParams() {
  return {
    stack_count: parseInt($("jsk-sc").value),
    hdr_method: parseInt($("jsk-hdr").value),
    hdr_bits_clip: parseInt($("jsk-bc").value),
    denoise_type: parseInt($("jsk-dn").value),
    denoise_strength: parseInt($("jsk-ds").value),
  };
}
async function jskPost(path, body) {
  const r = await api("/api/jsk/" + path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
  });
  $("jsk-status").textContent = r.error ? "⚠ " + r.error : JSON.stringify(r);
  return r;
}
$("jsk-live").addEventListener("click", () => jskPost("live", jskParams()));
$("jsk-stop").addEventListener("click", () => jskPost("stop"));
// Réglages à chaud pendant le live (sans redémarrer)
["jsk-hdr","jsk-dn","jsk-sc","jsk-bc","jsk-ds"].forEach((id) =>
  $(id).addEventListener("change", () => jskPost("config", jskParams())));
$("jsk-replay").addEventListener("click", () => {
  const rel = $("jsk-serfile").value;
  if (!rel) { $("jsk-status").textContent = "Choisir un SER"; return; }
  jskPost("replay", { rel, ...jskParams() });
});
async function jskRefresh() {
  if (!$("view-jsk").classList.contains("active")) return;
  try {
    const s = await api("/api/jsk/status");
    const p = s.progress || {};
    const rec = s.active ? "⏺ " : "";
    $("jsk-status").textContent = `${rec}${s.mode || "arrêté"} — ${p.frames || 0}` +
      (p.total ? "/" + p.total : "") + ` frames, ${p.written || 0} écrites` + (s.out ? ` → ${s.out}` : "");
    if (p.frames > 0) $("jsk-image").src = "/api/jsk/image.jpg?t=" + Date.now();
  } catch (e) {}
}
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
$("gx-live").addEventListener("click", () => galaxyPost("source/live"));
$("gx-stop").addEventListener("click", () => galaxyPost("stop"));
$("gx-load").addEventListener("click", () => {
  const rel = $("gx-file").value;
  if (!rel) { $("gx-status").textContent = "Choisir une image"; return; }
  galaxyPost("source/file", { rel });
});
$("gx-save").addEventListener("click", async () => {
  const r = await galaxyPost("save");
  if (r.saved) $("gx-status").textContent = "Sauvé : " + r.saved.png;
});
// Comparaison avant/après : maintenir le bouton affiche l'image non filtrée
let gxBefore = false;
const gxShow = () => { $("gx-image").src = `/api/galaxy/image.jpg?before=${gxBefore ? 1 : 0}&t=${Date.now()}`; };
["pointerdown"].forEach((ev) => $("gx-before").addEventListener(ev, () => { gxBefore = true; gxShow(); }));
["pointerup", "pointerleave", "pointercancel"].forEach((ev) =>
  $("gx-before").addEventListener(ev, () => { if (gxBefore) { gxBefore = false; gxShow(); } }));

async function loadGalaxyFiles() {
  const sel = $("gx-file");
  const cur = sel.value;
  sel.innerHTML = '<option value="">— image de la galerie —</option>';
  const groups = [["live", "Stacks Live"], ["lucky", "Stacks Lucky"], ["photos", "Photos"], ["galaxy", "Galaxy"]];
  for (const [cat, label] of groups) {
    try {
      const d = await api("/api/gallery/list/" + cat);
      if (!d.items || !d.items.length) continue;
      const og = document.createElement("optgroup");
      og.label = label;
      for (const it of d.items) {
        const o = document.createElement("option");
        o.value = it.rel; o.textContent = `${it.name} (${it.size_mb} Mo)`;
        og.appendChild(o);
      }
      sel.appendChild(og);
    } catch (e) {}
  }
  sel.value = cur;
}
// Aligne les curseurs sur l'état serveur (preset/params) à l'ouverture
async function galaxySync() {
  try {
    const s = await api("/api/galaxy/status");
    $("gx-preset").value = String(s.preset);
    gxShowParams(s.params);
  } catch (e) {}
}
let gxLastPasses = -1;
async function galaxyRefresh() {
  if (!$("view-galaxy").classList.contains("active")) return;
  try {
    const s = await api("/api/galaxy/status");
    let txt = s.source ? `${s.source === "live" ? "● " : ""}${s.source_name}` : "aucune source suivie";
    if (s.size) txt += ` ${s.size[0]}×${s.size[1]}`;
    if (s.live_stacked !== null && s.live_stacked >= 0) txt += ` · ${s.live_stacked} empilées`;
    txt += s.busy || s.pending ? " · traitement…" : (s.passes ? ` · filtré en ${s.elapsed_ms} ms` : "");
    if (s.source === "live" && s.live_stacked < 0) txt += " · en attente du Live Stack";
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
$("cl-load").addEventListener("click", async () => {
  const rel = $("cl-file").value;
  if (!rel) { $("cl-status").textContent = "Choisir une photo"; return; }
  const r = await collimPost("file", { rel });
  if (!r.error) $("cl-image").src = "/api/gallery/file?rel=" + encodeURIComponent(rel);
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

// Gain / exposition (mêmes routes que l'onglet Capture)
$("cl-gain").addEventListener("input", (e) => {
  const v = parseFloat(e.target.value); $("cl-gain-v").textContent = v.toFixed(1); sendGain(v);
});
$("cl-exp").addEventListener("input", (e) => {
  const v = parseFloat(e.target.value); $("cl-exp-v").textContent = v; sendExp(v);
});

async function loadCollimFiles() {
  const sel = $("cl-file");
  const cur = sel.value;
  sel.innerHTML = '<option value="">— photo de la galerie —</option>';
  try {
    const d = await api("/api/gallery/list/photos");
    for (const it of d.items.filter((i) => ["png", "jpg", "jpeg"].includes(i.type))) {
      const o = document.createElement("option");
      o.value = it.rel; o.textContent = `${it.name} (${it.size_mb} Mo)`;
      sel.appendChild(o);
    }
  } catch (e) {}
  sel.value = cur;
}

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
