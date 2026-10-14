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

