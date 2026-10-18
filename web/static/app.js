"use strict";

const $ = (id) => document.getElementById(id);
const api = (path, opts) => fetch(path, opts).then((r) => r.json());

// ── Navigation par onglets ──────────────────────────────────────────────
const MODE_INFO = {
  lucky:  ["Lucky Stack RAW", "Moteur prêt (score pyrDown + alignement NCC multi-points + stacking Halide, validé sur Jupiter réel). UI dédiée à venir — pilotage live et réglages fins."],
  live:   ["Live Stack", "Moteur prêt (alignement sur étoiles + empilement incrémental mean/kappa-sigma Halide). UI dédiée à venir."],
  jsk:    ["JSK Live", "Moteur prêt (HDR single-frame + débruitage, chemin Halide). UI dédiée à venir."],
  collim: ["Collimation", "Moteur prêt (détection de cercles concentriques Newton + score). UI dédiée à venir."],
};

function showView(view, mode) {
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
  $("view-" + view).classList.add("active");
  if (view === "modes" && mode) {
    const [title, note] = MODE_INFO[mode] || ["Mode", ""];
    $("mode-title").textContent = title;
    $("mode-note").textContent = note;
  }
  if (view === "gallery") loadGallery();
  if (view === "lucky") loadSerFiles("lk-serfile");
  if (view === "live") loadSerFiles("ls-serfile");
  if (view === "jsk") loadSerFiles("jsk-serfile");
  if (view === "galaxy") { loadGalaxyFiles(); galaxySync(); }
}

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    tab.classList.add("active");
    showView(tab.dataset.view, tab.dataset.mode);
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
async function liveRefresh() {
  if (!$("view-live").classList.contains("active")) return;
  try {
    const s = await api("/api/live/status");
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
