"""Configuration persistante de Rpicamera3.

Même partition config/état que Multicam : un fichier TOML pour les réglages
de déploiement (capteur, réseau, rôle), un fichier JSON pour l'état mutable
en cours de session (dernier mode utilisé, réglages fins par mode...).
"""
from __future__ import annotations

import json
import os
import logging
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib  # type: ignore[no-redef]

log = logging.getLogger(__name__)

CONFIG_PATH = Path("/etc/rpicamera3/config.toml")
# Réglages gardés d'un démarrage à l'autre (orientation…) : dans le dossier
# de l'utilisateur du service (/var/lib n'est pas accessible en écriture au
# service utilisateur).
STATE_PATH = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "rpicamera3" / "state.json"

_DEFAULTS: dict[str, Any] = {
    # 1080p_bin par défaut (pas "native") : à 3856x2180, l'encodage JPEG de
    # la preview plafonne à ~5 fps sur CPU (PIL) — goulot d'encodage, pas de
    # cadence capteur. "native" reste réservé aux captures ponctuelles.
    "camera": {"sensor": "imx585", "default_gain": 1.0, "default_exposure_ms": 100.0, "raw_mode": "1080p_bin"},
    "network": {"usb_ip": "192.168.7.3", "usb_prefix": 24},
    # ws_deflate=false : pas de permessage-deflate (goulot du flux /ws/raw).
    # https_port : 0 = HTTP seul ; 8443 = HTTPS en plus (WebGPU des pages
    # Multicam sur téléphone), certificats créés par tools/rpicamera3-tls-setup.
    "api": {"host": "0.0.0.0", "port": 8000, "ws_deflate": False,
            "https_port": 0, "tls_dir": "/etc/rpicamera3/tls"},
    # Racine du stockage local (photos/vidéos/stacks/sessions). Sur le Pi 5,
    # ~ est déjà sur NVMe → débit RAW12 OK. Voir backend/storage.py pour
    # l'arborescence. Chemin absolu pour pointer un autre disque si besoin.
    "storage": {"base": str(Path.home() / "rpicamera3")},
    # Rôle de cette instance dans l'infra M8S : "standalone" (page HTML locale
    # + distant), ou "m8s-guide" (en plus, répond au contrat /guide/frame et
    # /ws/control attendu par m8s-ctrl à la place de Multicam).
    "role": {"mode": "standalone"},
    # Nom affiché par l'UI (titre d'onglet, logo) — seule valeur distinguant
    # deux déploiements du même code (caméra principale vs MiniCam distante).
    "ui": {"name": "Rpicamera3"},
    # Source du flux finder MiniCam, relayé inline par Rpicamera3.
    # Deux topologies selon l'infra :
    #  - MiniCam joignable en direct (même LAN / USB-gadget) : address = son
    #    IP:port, frame_path = "/preview_frame.jpg".
    #  - MiniCam = caméra de guidage derrière une M8S (cas infra M8S : la
    #    Minicam est sur un lien USB 192.168.7.3 non routable, seule la M8S est
    #    sur le LAN) : address = IP:port de la M8S, frame_path =
    #    "/guide/preview.jpg" (disponible pendant une session de guidage).
    # address vide = chercheur = caméra guide derrière le M8S ([m8s] address,
    # port 8000 du M8S → Minicam en USB : images et IMU) pour Polar ; l'onglet
    # MiniCam reste masqué. ui_url : UI complète du MiniCam
    # (son AP WiFi), pour le bouton d'accès.
    "minicam": {"address": "", "frame_path": "/preview_frame.jpg",
                "ui_url": "http://192.168.4.1/"},
    # API du M8S (m8s-ctrl), relayée sous /m8s/ pour la page Guidage
    # (monture, suivi, catalogue GoTo…). Adresses essayées dans l'ordre, la
    # dernière qui a répondu est gardée : 192.168.4.2 = client Wi-Fi du point
    # d'accès MULTICAM (comme avec la Multicam A7S) ; 192.168.1.56 = réseau de
    # la maison par CPL (bail DHCP de la Livebox).
    "m8s": {"address": ["192.168.4.2:8080", "192.168.1.56:8080"]},
}


def load_config() -> dict[str, Any]:
    cfg = {section: dict(values) for section, values in _DEFAULTS.items()}
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "rb") as f:
            overrides = tomllib.load(f)
        for section, values in overrides.items():
            cfg.setdefault(section, {})
            cfg[section].update(values)
    return cfg


def read_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except Exception:
            log.warning("État illisible (%s), redémarrage à vide", STATE_PATH)
    return {}


def write_state(data: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(STATE_PATH)
