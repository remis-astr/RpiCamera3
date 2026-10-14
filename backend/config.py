"""Configuration persistante de Rpicamera3.

Même partition config/état que Multicam : un fichier TOML pour les réglages
de déploiement (capteur, réseau, rôle), un fichier JSON pour l'état mutable
en cours de session (dernier mode utilisé, réglages fins par mode...).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib  # type: ignore[no-redef]

log = logging.getLogger(__name__)

CONFIG_PATH = Path("/etc/rpicamera3/config.toml")
STATE_PATH = Path("/var/lib/rpicamera3/state.json")

_DEFAULTS: dict[str, Any] = {
    # 1080p_bin par défaut (pas "native") : à 3856x2180, l'encodage JPEG de
    # la preview plafonne à ~5 fps sur CPU (PIL) — goulot d'encodage, pas de
    # cadence capteur. "native" reste réservé aux captures ponctuelles.
    "camera": {"sensor": "imx585", "default_gain": 1.0, "default_exposure_ms": 100.0, "raw_mode": "1080p_bin"},
    "network": {"usb_ip": "192.168.7.3", "usb_prefix": 24},
    "api": {"host": "0.0.0.0", "port": 8000, "ws_deflate": False},
    # Rôle de cette instance dans l'infra M8S : "standalone" (page HTML locale
    # + distant), ou "m8s-guide" (en plus, répond au contrat /guide/frame et
    # /ws/control attendu par m8s-ctrl à la place de Multicam).
    "role": {"mode": "standalone"},
    # Nom affiché par l'UI (titre d'onglet, logo) — seule valeur distinguant
    # deux déploiements du même code (caméra principale vs MiniCam distante).
    "ui": {"name": "Rpicamera3"},
    # Appareil MiniCam secondaire (Pi Zero sous Minicam = Multicam + IMU). Il a
    # sa propre UI web complète (finder/AstroHopper/GoTo) ; Rpicamera3 s'y
    # connecte en client pour le flux finder inline (via son /guide/frame, même
    # contrat que Rpicamera3 expose) et renvoie vers son UI. address vide =
    # pas de MiniCam configuré. ui_url : page web du MiniCam (son AP WiFi).
    "minicam": {"address": "", "ui_url": "http://192.168.4.1/"},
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
