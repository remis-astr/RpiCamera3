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
