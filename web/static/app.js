"use strict";

const $ = (id) => document.getElementById(id);
const api = (path, opts) => fetch(path, opts).then((r) => r.json());

// ── Navigation par onglets ──────────────────────────────────────────────
const MODE_INFO = {
  lucky:  ["Lucky Stack RAW", "Moteur prêt (score pyrDown + alignement NCC multi-points + stacking Halide, validé sur Jupiter réel). UI dédiée à venir — pilotage live et réglages fins."],
  live:   ["Live Stack", "Moteur prêt (alignement sur étoiles + empilement incrémental mean/kappa-sigma Halide). UI dédiée à venir."],
  jsk:    ["JSK Live", "Moteur prêt (HDR single-frame + débruitage, chemin Halide). UI dédiée à venir."],
  galaxy: ["Galaxy", "Moteur prêt (Frangi/LoG/USM multi-échelle, flou pyramidal + kernel Halide). UI dédiée à venir."],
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
