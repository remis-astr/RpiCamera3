async function refreshHealth() {
  const res = await fetch("/api/health");
  const data = await res.json();
  document.getElementById("ui-name").textContent = data.ui_name;
  const status = data.ok
    ? `Capteur: ${data.sensor} / mode ${data.raw_mode} / rôle ${data.role}`
    : `Caméra indisponible: ${data.camera_error}`;
  document.getElementById("status").textContent = status;
}

refreshHealth();
setInterval(refreshHealth, 5000);

const slider = document.getElementById("gain-slider");
const gainValue = document.getElementById("gain-value");
let pending = null;

function sendGain(value) {
  fetch("/api/control/gain", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ gain: Math.round(value * 10) / 10 }),
  });
}

slider.addEventListener("input", () => {
  const value = parseFloat(slider.value);
  gainValue.textContent = value.toFixed(1);
  // Throttle network calls pendant le drag tactile — un slider qui tire
  // une requête HTTP à chaque pixel de déplacement est le premier endroit
  // où un geste tactile se met à ramer, pas le rendu de l'image elle-même.
  if (pending) clearTimeout(pending);
  pending = setTimeout(() => sendGain(value), 80);
});

// ── MiniCam : finder inline (polling) + lien vers l'UI complète ──────────────
let minicamTimer = null;

async function initMiniCam() {
  const info = await (await fetch("/api/minicam/info")).json();
  const panel = document.getElementById("minicam-panel");
  if (!info.configured) {
    panel.hidden = true;
    if (minicamTimer) { clearInterval(minicamTimer); minicamTimer = null; }
    return;
  }
  panel.hidden = false;
  const link = document.getElementById("minicam-ui-link");
  link.href = info.ui_url || "#";
  const finder = document.getElementById("minicam-finder");
  const status = document.getElementById("minicam-status");
  // Polling de la frame finder : cache-bust par timestamp, ~4 fps suffisent
  // pour pointer. onerror → MiniCam injoignable (éteint / hors réseau).
  if (!minicamTimer) {
    minicamTimer = setInterval(() => {
      finder.src = "/api/minicam/finder_frame.jpg?t=" + Date.now();
    }, 250);
    finder.onerror = () => { status.textContent = "MiniCam injoignable"; };
    finder.onload = () => { status.textContent = ""; };
  }
}

initMiniCam();
setInterval(initMiniCam, 10000);  // re-détecte si le MiniCam apparaît/disparaît

