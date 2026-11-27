// Vue Guidage : monture M8S (OnStep, plate solve, autoguidage), API du M8S
// relayée sous /m8s/ par le serveur (backend/api/routes_m8s.py). Reprise de
// la page Guidage de la Multicam A7S (web/multicam/guidage.html), dans le
// style de Rpicamera3 ; le catalogue GoTo est le même module
// (/mc/goto_catalog.js). Tout le calcul se fait sur le M8S. La caméra guide
// (Minicam reliée au M8S) se règle sur sa propre carte : seule la focale,
// réglage du M8S, est ici. Les appels ne tournent que vue ouverte.
import { initGotoCatalog } from "/mc/goto_catalog.js";

const $ = (id) => document.getElementById(id);
const API = "/m8s";

async function m8s(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(API + path, opt);
  const txt = await r.text();
  let data; try { data = JSON.parse(txt); } catch { data = { detail: txt }; }
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail || `HTTP ${r.status}`));
  return data;
}
const active = () => $("view-guide").classList.contains("active") && !document.hidden;
function msg(el, text, cls) { el.textContent = text; el.className = "gd-msg" + (cls ? " gd-" + cls : ""); }
function act(el, path, body, okText) {
  return m8s(path, body).then(() => msg(el, okText || "OK", "ok")).catch((e) => msg(el, e.message, "err"));
}

// ── Formats ─────────────────────────────────────────────────────────────
function hms(h) {
  if (h == null) return "—";
  const t = Math.round(((h % 24) + 24) % 24 * 3600);
  return `${String(Math.floor(t / 3600)).padStart(2, "0")}h${String(Math.floor(t / 60) % 60).padStart(2, "0")}m${String(t % 60).padStart(2, "0")}s`;
}
function dms(d) {
  if (d == null) return "—";
  const s = d < 0 ? "−" : "+", t = Math.round(Math.abs(d) * 3600);
  return `${s}${Math.floor(t / 3600)}°${String(Math.floor(t / 60) % 60).padStart(2, "0")}′${String(t % 60).padStart(2, "0")}″`;
}
function parseSexa(str) {   // "12:34:56", "12 34 56", "12.5" -> décimal
  const m = String(str).trim().replace(",", ".").match(/^([+-−]?)(\d+(?:\.\d+)?)(?:[:\sh°]+(\d+(?:\.\d+)?))?(?:[:\sm′']+(\d+(?:\.\d+)?))?/);
  if (!m) return NaN;
  const v = +m[2] + (m[3] ? +m[3] / 60 : 0) + (m[4] ? +m[4] / 3600 : 0);
  return (m[1] === "-" || m[1] === "−") ? -v : v;
}

// ── Monture ─────────────────────────────────────────────────────────────
let mountType = null;
async function pollMount() {
  try {
    const s = await m8s("/status");
    $("gd-badge").textContent = "M8S"; $("gd-badge").className = "gd-badge gd-ok";
    const alert = $("gd-alert");
    if (!s.connected) { alert.hidden = false; alert.className = "gd-msg gd-err"; alert.textContent = "Monture non connectée au M8S : " + (s.error || ""); return; }
    alert.hidden = true;
    mountType = s.mount_type;
    updatePadLabels();
    $("gd-type").textContent = { ALTAZM: "ALT-AZ", GEM: "EQ allemande", FORK: "EQ fourche" }[s.mount_type] || s.mount_type || "—";
    $("gd-track").textContent = s.tracking ? "actif" : "arrêté";
    $("gd-track").className = s.tracking ? "pa-ok" : "";
    $("gd-ra").textContent = hms(s.ra_h); $("gd-dec").textContent = dms(s.dec_deg);
    $("gd-alt").textContent = s.alt_deg != null ? s.alt_deg.toFixed(1) + "°" : "—";
    $("gd-az").textContent = s.az_deg != null ? s.az_deg.toFixed(1) + "°" : "—";
    $("gd-ctrl").textContent = `${s.product || ""} ${s.version || ""}`.trim() || "—";
    if (s.alt_deg > 75 && s.mount_type === "ALTAZM") {
      alert.hidden = false; alert.className = "gd-msg gd-warn";
      alert.textContent = "Proche du zénith : rotation de champ très rapide, guidage ALT-AZ déconseillé au-dessus de ~75°.";
    }
  } catch (e) {
    $("gd-badge").textContent = "M8S injoignable"; $("gd-badge").className = "gd-badge gd-err";
    $("gd-badge").title = e.message + " — activer MULTICAM dans la vue 📶 si le M8S est sur le terrain";
  }
}
async function pollTime() {
  try {
    const t = await m8s("/mount/site");
    window.mountSite = t;   // catalogue GoTo : hauteur des objets depuis le site de la monture
    document.dispatchEvent(new CustomEvent("mount-site", { detail: t }));
    $("gd-utc").textContent = t.utc ? t.utc.slice(11, 19) : "—";
    const badSid = Math.abs(t.sidereal_error_s || 0) > 5, badClock = t.mount_clock_ok === false;
    const el = $("gd-time-alert");
    el.hidden = !(badSid || badClock);
    if (badClock) {
      const e = t.mount_clock_error_s, a = Math.abs(e);
      const txt = a >= 86400 ? `${(a / 86400).toFixed(1)} j` : a >= 60 ? `${Math.round(a / 60)} min` : `${a.toFixed(1)} s`;
      el.textContent = `Horloge de la monture ${e < 0 ? "en retard" : "en avance"} de ${txt}.`;
    } else if (badSid) el.textContent = `Heure/site de la monture incohérents (temps sidéral décalé de ${t.sidereal_error_s} s).`;
  } catch { /* M8S absent : déjà signalé */ }
}
$("gd-track-on").onclick = () => act($("gd-mount-msg"), "/mount/track", { action: "start" }, "Suivi démarré");
$("gd-track-off").onclick = () => act($("gd-mount-msg"), "/mount/track", { action: "stop" }, "Suivi arrêté");
$("gd-stop").onclick = async () => {
  padRelease();
  await Promise.allSettled([m8s("/mount/stop", {}), m8s("/guide/stop", {}), m8s("/align/abort", {})]);
  msg($("gd-mount-msg"), "STOP envoyé (monture, guidage, alignement)", "ok");
};

// ── GoTo ────────────────────────────────────────────────────────────────
function gotoTarget() {
  const ra = parseSexa($("goto-ra").value), dec = parseSexa($("goto-dec").value);
  if (!(ra >= 0 && ra < 24) || !(dec >= -90 && dec <= 90)) throw new Error("coordonnées invalides");
  return { ra_h: ra, dec_deg: dec };
}
$("gd-goto").onclick = () => {
  let tgt; try { tgt = gotoTarget(); } catch (e) { return msg($("gd-mount-msg"), e.message, "err"); }
  act($("gd-mount-msg"), "/mount/slew", tgt, "GoTo lancé");
};
$("gd-center").onclick = async () => {
  let tgt; try { tgt = gotoTarget(); } catch (e) { return msg($("gd-mount-msg"), e.message, "err"); }
  msg($("gd-mount-msg"), "GoTo + centrage en cours…");
  try {
    const r = await m8s("/center", tgt);
    const steps = (r.steps || []).map((s) => `${s.iteration}: ${s.error_arcsec}″`).join(", ");
    msg($("gd-mount-msg"), (r.ok ? "Centré — " : "Centrage incomplet — ") + steps + (r.error ? " — " + r.error : ""), r.ok ? "ok" : "err");
  } catch (e) { msg($("gd-mount-msg"), e.message, "err"); }
};

// ── Raquette ────────────────────────────────────────────────────────────
// ALT-AZ : OnStepX déplace directement les axes (n = hauteur +, w = azimut +) ;
// EQ : Déc et AD.
const PAD_LABELS = {
  ALTAZM: { n: ["▲", "Haut"], s: ["▼", "Bas"], e: ["◀", "Az −"], w: ["▶", "Az +"] },
  EQ: { n: ["N", "Déc +"], s: ["S", "Déc −"], e: ["E", "AD +"], w: ["O", "AD −"] },
};
let padLabelsFor = null;
function updatePadLabels() {
  const kind = mountType === "ALTAZM" ? "ALTAZM" : "EQ";
  if (padLabelsFor === kind) return;
  padLabelsFor = kind;
  document.querySelectorAll(".gd-pad button[data-dir]").forEach((b) => {
    const [lbl, sub] = PAD_LABELS[kind][b.dataset.dir];
    b.querySelector("b").textContent = lbl; b.querySelector("small").textContent = sub;
  });
}
let padRatesLoaded = false;
async function loadPadRates() {
  try {
    const rates = await m8s("/paddle/rates");
    for (const [k, v] of Object.entries(rates)) $("gd-pad-rate").add(new Option(v, k));
    $("gd-pad-rate").value = "5";
    padRatesLoaded = true;
  } catch { /* réessayé à la prochaine ouverture */ }
}
let padTimer = null, padDir = null;
async function padPress(dir) {
  try { await m8s("/paddle/press", { direction: dir, rate: +$("gd-pad-rate").value }); }
  catch (e) { padRelease(); msg($("gd-mount-msg"), e.message, "err"); }
}
function padRelease() {
  if (!padDir) return;
  clearInterval(padTimer); padTimer = null;
  document.querySelectorAll(".gd-pad button.held").forEach((b) => b.classList.remove("held"));
  const dir = padDir; padDir = null;
  m8s("/paddle/release", { direction: dir }).catch(() => {});
}
document.querySelectorAll(".gd-pad button[data-dir]").forEach((b) => {
  b.addEventListener("pointerdown", (ev) => {
    ev.preventDefault();
    padRelease();
    b.setPointerCapture(ev.pointerId);
    padDir = b.dataset.dir; b.classList.add("held");
    padPress(padDir);
    padTimer = setInterval(() => padDir && padPress(padDir), 250);   // renouvelle l'appui
  });
  for (const t of ["pointerup", "pointercancel", "lostpointercapture"]) b.addEventListener(t, padRelease);
  b.addEventListener("contextmenu", (ev) => ev.preventDefault());
});
$("gd-pad-stop").onclick = () => { padRelease(); m8s("/paddle/release", {}).catch(() => {}); m8s("/mount/stop", {}).catch(() => {}); };
document.addEventListener("visibilitychange", () => { if (document.hidden) padRelease(); });

// ── Caméra guide (Minicam du M8S, relayée par /api/guidecam/) ───────────
async function camApi(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch("/api/guidecam/" + path, opt);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
  return d;
}
function camShow(st) {
  const sel = $("gd-cam-mode");
  if (!sel.options.length && st.raw_modes) st.raw_modes.forEach((m) => sel.add(new Option(m, m)));
  if (st.raw_mode) sel.value = st.raw_mode;
  if (document.activeElement !== $("gd-cam-expo") && st.exposure_ms != null) $("gd-cam-expo").value = Math.round(st.exposure_ms * 10) / 10;
  if (document.activeElement !== $("gd-cam-gain") && st.gain != null) $("gd-cam-gain").value = st.gain;
  if (st.gain_max) $("gd-cam-gain").max = st.gain_max;
}
const loadCam = () => camApi("status").then(camShow).catch((e) => msg($("gd-cam-msg"), e.message, "err"));
function camSet(body, what) {
  msg($("gd-cam-msg"), what + "…");
  camApi("set", body).then((st) => { camShow(st); msg($("gd-cam-msg"), what + " : appliqué", "ok"); })
    .catch((e) => { msg($("gd-cam-msg"), e.message, "err"); loadCam(); });
}
$("gd-cam-mode").onchange = () => camSet({ mode: $("gd-cam-mode").value }, "Changement de mode");
$("gd-cam-expo").onchange = () => camSet({ exposure_ms: +$("gd-cam-expo").value }, "Pose");
$("gd-cam-gain").onchange = () => camSet({ gain: +$("gd-cam-gain").value }, "Gain");
$("gd-cam-box").addEventListener("toggle", () => { if ($("gd-cam-box").open) loadCam(); });

// Mise au point : images directes de la caméra guide (~4 par seconde, une à
// la fois). Seul flux lourd du Wi-Fi : s'arrête en revenant en Guidage, en
// quittant la vue, ou après 5 min sans toucher la page.
const FOCUS_IDLE_MS = 5 * 60 * 1000;
let focusOn = false, focusIdle = null, focusUrl = null, focusLoop = null;
async function focusFrame() {
  if (!focusOn || !active()) return;
  const t0 = performance.now();
  try {
    const r = await fetch("/api/guidecam/frame.jpg", { cache: "no-store" });
    if (r.ok) {
      const url = URL.createObjectURL(await r.blob());
      $("gd-focus").src = url;
      if (focusUrl) URL.revokeObjectURL(focusUrl);
      focusUrl = url;
    } else msg($("gd-msg"), "Caméra guide injoignable", "err");
  } catch { msg($("gd-msg"), "Caméra guide injoignable", "err"); }
  if (focusOn) focusLoop = setTimeout(focusFrame, Math.max(0, 250 - (performance.now() - t0)));
}
function setFocus(on, note) {
  focusOn = on;
  $("gd-view-guide").classList.toggle("on", !on); $("gd-view-focus").classList.toggle("on", on);
  $("gd-preview").hidden = on; $("gd-focus").hidden = !on;
  $("gd-hint").textContent = on ? "Image directe de la caméra guide (mise au point du chercheur)"
    : "Touchez l'image pour placer le pivot (axe de l'instrument principal)";
  clearTimeout(focusIdle); clearTimeout(focusLoop);
  if (on) { armFocusIdle(); focusFrame(); loadCam(); $("gd-cam-box").open = true; }
  else refreshPreview();
  if (note) msg($("gd-msg"), note);
}
function armFocusIdle() {
  clearTimeout(focusIdle);
  focusIdle = setTimeout(() => setFocus(false, "Mise au point arrêtée après 5 min sans action (Wi-Fi libéré)"), FOCUS_IDLE_MS);
}
$("gd-view-guide").onclick = () => { if (focusOn) setFocus(false); };
$("gd-view-focus").onclick = () => { if (!focusOn) setFocus(true); };
document.addEventListener("pointerdown", () => { if (focusOn) armFocusIdle(); }, true);
document.addEventListener("visibilitychange", () => { if (document.hidden && focusOn) setFocus(false); });

// ── Plate solve, focale, alignement ─────────────────────────────────────
let focalMm = null;
const loadOptics = () => m8s("/optics").then((o) => { focalMm = o.focal_mm; $("gd-focal").value = o.focal_mm; }).catch(() => {});
$("gd-focal").onchange = () => m8s("/optics", { focal_mm: +$("gd-focal").value })
  .then((o) => { focalMm = o.focal_mm; msg($("gd-cam-msg"), `Focale réglée à ${o.focal_mm} mm`, "ok"); })
  .catch((e) => msg($("gd-cam-msg"), e.message, "err"));
function solveText(r) {
  const cam = `${r.sensor} ${r.raw_mode}, pose ${Math.round(r.exposure_ms)} ms, gain ${r.gain}`;
  if (!r.solved) return `Non résolu : ${r.message} (${cam}, champ ${r.fov_height_deg}°). Allonger la pose ou passer en mode large.`;
  let t = `Résolu en ${r.solve_s} s : AD ${hms(r.ra_jnow_h)} Déc ${dms(r.dec_jnow_deg)} (JNow), angle ${r.rotation_deg != null ? r.rotation_deg.toFixed(1) + "°" : "—"}, ${r.scale_arcsec_px}″/px${r.synced ? " — monture recalée" : ""} (${cam})`;
  if (r.measured_focal_mm && focalMm && Math.abs(r.measured_focal_mm / focalMm - 1) > 0.05)
    t += ` — focale mesurée ${r.measured_focal_mm} mm ≠ réglage ${focalMm} mm : corriger le réglage`;
  return t;
}
async function doSolve(sync) {
  msg($("gd-solve-res"), "Capture et résolution…");
  try { const r = await m8s("/solve", { sync }); msg($("gd-solve-res"), solveText(r), r.solved ? "ok" : "err"); }
  catch (e) { msg($("gd-solve-res"), e.message, "err"); }
}
$("gd-solve").onclick = () => doSolve(false);
$("gd-solve-sync").onclick = () => doSolve(true);
function alignModeUi() {
  const auto = $("gd-align-mode").value === "auto";
  $("gd-align-auto").hidden = !auto;
  $("gd-align-help").textContent = auto
    ? "Automatique : les GoTo s'enchaînent vers la zone choisie, hauteurs variées. La raquette est bloquée pendant l'alignement."
    : "Manuel : lancer, puis viser une zone dégagée à la raquette et « Ajouter ce point ». Écarter les points d'au moins 60° et varier les hauteurs.";
}
$("gd-align-mode").onchange = alignModeUi;
$("gd-align").onclick = async () => {
  const n = +$("gd-align-n").value, auto = $("gd-align-mode").value === "auto";
  if (!confirm(`Alignement ${auto ? "automatique" : "manuel"} ${n} point(s) : la monture doit être en position HOME${auto ? " ; les GoTo vont s'enchaîner automatiquement" : ""}. Continuer ?`)) return;
  try {
    if (auto) {
      const [amin, amax] = $("gd-align-alts").value.split(",").map(Number);
      await m8s("/align/start", { points: n, az_center: +$("gd-align-az").value, az_span: +$("gd-align-span").value, alt_min: amin, alt_max: amax });
    } else {
      await m8s("/align/manual/start", { points: n });
      $("gd-pad-box").open = true;
    }
    pollAlign();
  } catch (e) { msg($("gd-solve-res"), e.message, "err"); }
};
$("gd-align-add").onclick = async () => {
  $("gd-align-add").disabled = true;
  msg($("gd-solve-res"), "Capture et résolution du point…");
  try {
    const r = await m8s("/align/manual/add", {});
    msg($("gd-solve-res"), r.added ? `Point ${r.point.index} ajouté (${solveText(r.point.solve)})` : solveText(r.point.solve), r.added ? "ok" : "err");
  } catch (e) { msg($("gd-solve-res"), e.message, "err"); }
  $("gd-align-add").disabled = false;
  pollAlign();
};
$("gd-align-abort").onclick = () => m8s("/align/abort", {}).catch(() => {});
let alignTimer = null;
async function pollAlign() {
  clearTimeout(alignTimer);
  try {
    const a = await m8s("/align/status");
    const running = a.state === "running", manual = a.state === "manual";
    $("gd-align-abort").hidden = !(running || manual); $("gd-align-add").hidden = !manual;
    $("gd-align").hidden = running || manual;
    $("gd-align-log").hidden = !(a.log && a.log.length);
    if (manual) {
      const done = (a.points || []).length, sep = a.current_separation;
      let t = `Point ${done + 1} / ${a.n_points} : viser à la raquette puis « Ajouter ce point ».`;
      if (sep && sep.separations_deg.length) {
        t += ` Écart avec les points pris : ${sep.separations_deg.map((d) => d + "°").join(", ")}`;
        if (sep.too_close) t += ` — trop proche (< ${sep.min_recommended_deg}°), s'écarter davantage`;
      }
      msg($("gd-align-sep"), t, sep && sep.too_close ? "err" : "");
    } else msg($("gd-align-sep"), "");
    $("gd-align-log").textContent = (a.log || []).join("\n");
    $("gd-align-log").scrollTop = 1e6;
    if (a.state === "done") msg($("gd-solve-res"), "Alignement terminé et enregistré", "ok");
    if (a.state === "error") msg($("gd-solve-res"), "Alignement échoué : " + a.error, "err");
    if ((running || manual) && active()) alignTimer = setTimeout(pollAlign, 2000);
  } catch { if (active()) alignTimer = setTimeout(pollAlign, 4000); }
}

// ── Autoguidage ─────────────────────────────────────────────────────────
let lastFrame = null, previewBusy = false, previewUrl = null;
const STATE_TXT = { idle: "à l'arrêt", calibrating: "calibration", guiding: "guidage", lost: "étoiles perdues", error: "erreur" };
async function refreshPreview() {
  if (previewBusy) return;
  previewBusy = true;
  try {
    const r = await fetch(API + "/guide/preview.jpg", { cache: "no-store" });
    if (r.ok) {
      const url = URL.createObjectURL(await r.blob());
      $("gd-preview").src = url;
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      previewUrl = url;
    }
  } catch { /* pas encore d'image */ }
  previewBusy = false;
}
function drawChart(hist) {
  const cv = $("gd-chart"), dpr = window.devicePixelRatio || 1;
  const W = cv.clientWidth, H = cv.clientHeight;
  if (!W || !H) return;
  cv.width = W * dpr; cv.height = H * dpr;
  const c = cv.getContext("2d"); c.scale(dpr, dpr); c.clearRect(0, 0, W, H);
  const pts = hist.slice(-100);
  const lim = Math.ceil(Math.max(2, ...pts.flatMap((p) => [Math.abs(p.ra_arcsec), Math.abs(p.dec_arcsec)])));
  const y = (v) => H / 2 - v / lim * (H / 2 - 8), x = (i) => 34 + i * (W - 40) / Math.max(99, pts.length - 1);
  c.font = "10px system-ui"; c.fillStyle = "#777"; c.strokeStyle = "#2a2a2a"; c.lineWidth = 1;
  for (const v of [-lim, -lim / 2, 0, lim / 2, lim]) {
    c.beginPath(); c.moveTo(34, y(v)); c.lineTo(W, y(v)); c.stroke();
    c.fillText((v > 0 ? "+" : "") + v.toFixed(1) + "″", 0, y(v) + 3);
  }
  const maxMs = Math.max(500, ...pts.flatMap((p) => [Math.abs(p.ra_pulse_ms), Math.abs(p.dec_pulse_ms)]));
  c.fillStyle = "#444";
  pts.forEach((p, i) => {
    c.fillRect(x(i) - 2, H / 2, 2, -p.ra_pulse_ms / maxMs * (H / 4));
    c.fillRect(x(i), H / 2, 2, -p.dec_pulse_ms / maxMs * (H / 4));
  });
  for (const [key, col] of [["ra_arcsec", "#4aa3ff"], ["dec_arcsec", "#ff6a5a"]]) {
    c.strokeStyle = col; c.lineWidth = 1.6; c.beginPath();
    pts.forEach((p, i) => (i ? c.lineTo(x(i), y(p[key])) : c.moveTo(x(i), y(p[key]))));
    c.stroke();
  }
}
const SETTINGS = [
  ["ra_aggressiveness", "Agressivité AD", 0, 1.5, 0.05],
  ["ra_hysteresis", "Hystérésis AD", 0, 0.9, 0.05],
  ["dec_aggressiveness", "Agressivité Déc", 0, 1.5, 0.05],
  ["dec_mode", "Mode Déc", ["auto", "north", "south", "off"]],
  ["min_move_px", "Déplacement minimal (px natifs)", 0, 5, 0.05],
  ["max_pulse_ms", "Impulsion maximale (ms)", 100, 10000, 100],
  ["skip_frames_after_pulse", "Trames ignorées après impulsion", 0, 3, 1],
  ["dec_backlash_comp", "Compensation du jeu Déc", "bool"],
  ["calib_step_ms", "Pas de calibration (ms)", 100, 5000, 100],
  ["calib_target_px", "Déplacement de calibration (px natifs)", 5, 100, 1],
];
let settingsBuilt = false;
function buildSettings(cur) {
  const box = $("gd-settings"); box.innerHTML = "";
  for (const [key, label, a, b, step] of SETTINGS) {
    const l = document.createElement("label"); l.textContent = label; l.htmlFor = "gd-set-" + key;
    let inp;
    if (Array.isArray(a)) { inp = document.createElement("select"); a.forEach((v) => inp.add(new Option(v, v))); inp.value = cur[key]; }
    else if (a === "bool") { inp = document.createElement("input"); inp.type = "checkbox"; inp.checked = cur[key]; }
    else { inp = document.createElement("input"); inp.type = "number"; inp.min = a; inp.max = b; inp.step = step; inp.value = cur[key]; }
    inp.id = "gd-set-" + key;
    inp.onchange = () => {
      const v = a === "bool" ? inp.checked : Array.isArray(a) ? inp.value : +inp.value;
      m8s("/guide/settings", { [key]: v }).then(() => msg($("gd-msg"), `${label} = ${v}`, "ok")).catch((e) => msg($("gd-msg"), e.message, "err"));
    };
    box.append(l, inp);
  }
  settingsBuilt = true;
}
async function pollGuide() {
  let g;
  try { g = await m8s("/guide/status?points=100"); } catch { return; }
  lastFrame = g.frame;
  $("gd-sim").hidden = !g.simulated;
  $("gd-sim-toggle").checked = g.simulated;
  $("gd-state").textContent = STATE_TXT[g.state] || g.state;
  if (g.message) msg($("gd-msg"), g.message, g.state === "error" || g.state === "lost" ? "err" : "");
  if (g.frame) {
    $("gd-stars").textContent = g.frame.stars;
    $("gd-frame").textContent = `${g.frame.raw_mode}, ${Math.round(g.frame.exposure_ms)} ms`;
  }
  $("gd-rms-ra").textContent = g.rms.ra != null ? g.rms.ra + "″" : "—";
  $("gd-rms-dec").textContent = g.rms.dec != null ? g.rms.dec + "″" : "—";
  $("gd-rms-tot").textContent = g.rms.total != null ? g.rms.total + "″" : "—";
  drawChart(g.history);
  const c = g.calibration;
  $("gd-calib-info").textContent = c
    ? `Calibration du ${new Date(c.time * 1000).toLocaleString("fr-FR")} — ${c.mount_type || ""}, Déc ${c.dec_deg.toFixed(1)}°, orthogonalité ${c.ortho_error_deg}°, jeu Déc ${c.backlash_ms} ms`
    : "Pas encore de calibration.";
  if (!settingsBuilt && g.settings) buildSettings(g.settings);
  if (!focusOn && (g.state !== "idle" || !$("gd-preview").getAttribute("src"))) refreshPreview();
}
$("gd-calib").onclick = () => act($("gd-msg"), "/guide/calibrate", {}, "Calibration lancée (suivi actif requis)");
$("gd-guide").onclick = () => act($("gd-msg"), "/guide/start", {}, "Guidage lancé");
$("gd-guide-stop").onclick = () => act($("gd-msg"), "/guide/stop", {}, "Arrêt demandé");
$("gd-pivot").onclick = () => m8s("/guide/settings", { pivot_dx: 0, pivot_dy: 0 }).then(refreshPreview).catch((e) => msg($("gd-msg"), e.message, "err"));
$("gd-preview").onclick = (ev) => {
  // clic -> pixels du mode -> pixels natifs depuis le centre du capteur
  if (!lastFrame) return;
  const img = ev.currentTarget, r = img.getBoundingClientRect();
  const scale = Math.min(r.width / img.naturalWidth, r.height / img.naturalHeight);
  const ox = (r.width - img.naturalWidth * scale) / 2, oy = (r.height - img.naturalHeight * scale) / 2;
  const fx = (ev.clientX - r.left - ox) / (img.naturalWidth * scale), fy = (ev.clientY - r.top - oy) / (img.naturalHeight * scale);
  if (fx < 0 || fx > 1 || fy < 0 || fy > 1) return;
  const k = lastFrame.native_per_px;
  const dx = (fx - 0.5) * lastFrame.width * k, dy = (fy - 0.5) * lastFrame.height * k;
  m8s("/guide/settings", { pivot_dx: Math.round(dx * 10) / 10, pivot_dy: Math.round(dy * 10) / 10 })
    .then(() => { msg($("gd-msg"), `Pivot placé (${dx.toFixed(0)}, ${dy.toFixed(0)}) px natifs depuis le centre`, "ok"); refreshPreview(); })
    .catch((e) => msg($("gd-msg"), e.message, "err"));
};
$("gd-sim-toggle").onchange = async (ev) => {
  try {
    await m8s("/guide/simulation", { enabled: ev.target.checked, mount_type: mountType === "GEM" ? "GEM" : "ALTAZM" });
    settingsBuilt = false; $("gd-preview").removeAttribute("src");
  } catch (e) { ev.target.checked = !ev.target.checked; msg($("gd-msg"), e.message, "err"); }
};

// ── Ouverture de la vue, boucles ────────────────────────────────────────
// Heure : à la première ouverture, le serveur passe l'heure du Pi (si elle
// est sûre) à la caméra guide, sur laquelle le M8S se recale (routes_m8s.py).
let timeSynced = false;
function onOpen() {
  if (!timeSynced) { timeSynced = true; m8s("/time/sync", {}).then(pollTime).catch(() => { timeSynced = false; }); }
  if (!padRatesLoaded) loadPadRates();
  loadOptics();
  pollMount(); pollTime(); pollGuide(); pollAlign();
}
new MutationObserver(() => { if (active()) onOpen(); else { padRelease(); if (focusOn) setFocus(false); } })
  .observe($("view-guide"), { attributes: true, attributeFilter: ["class"] });
alignModeUi();
initGotoCatalog();
setInterval(() => { if (active()) pollMount(); }, 3000);
setInterval(() => { if (active()) pollTime(); }, 30000);
setInterval(() => { if (active()) pollGuide(); }, 1500);
