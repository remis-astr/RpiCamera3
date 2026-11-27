"""Bascule réseau local ↔ distant (point d'accès Wi-Fi Rpicamera3).

- **local** (au démarrage, toujours) : wlan0 client du Wi-Fi de la maison —
  heure par NTP ; écran tactile, LAN.
- **distant** (à la demande, depuis l'UI) : wlan0 en point d'accès
  `Rpicamera3AP` (192.168.4.1, DHCP fourni par NetworkManager en mode
  partagé), en 2,4 GHz (MiniCam Pi Zero compatible) ou 5 GHz (débit).

Le profil est généré par deploy/usr/local/bin/rpicamera3-net-init (depuis
config.toml [wifi]) avec autoconnect=false : il n'est jamais activé au
démarrage, seulement par POST /api/network/mode.

Basculer wlan0 coupe les clients qui passent par lui : la réponse HTTP part
d'abord, la bascule a lieu ~1 s après (thread). eth0 n'est jamais touché.

**MULTICAM** (monture M8S) : point d'accès de la Multicam A7S (même nom, même
clé, 5 GHz canal 149, DHCP 192.168.4.10-100, M8S en 192.168.4.2), servi par
hostapd sur une clé Wi-Fi USB (wlan1, MT7921AU) : le M8S (BCM4335, firmware
2013) refuse le point d'accès de la puce du Pi (ASSOC-REJECT status 16 sur 36,
44, 149 et 2,4 GHz, 27/11/2026) mais accepte l'A7S et cette clé. wlan0 reste
au Wi-Fi maison. Services rpicamera3-multicam-ap/-dhcp (deploy/), démarrés à
la demande par POST /api/network/multicam. Rpicamera3AP et MULTICAM prennent
tous deux 192.168.4.1 : un seul à la fois. Ne jamais allumer en même temps
MULTICAM sur l'A7S et sur le Pi (même nom de réseau, même adresse).
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/network")

AP_PROFILE = "Rpicamera3AP"
# Bandes proposées : canal 36 en 5 GHz (36-48 : pas de détection radar, qui
# imposerait une minute d'écoute avant d'émettre) ; canal 6 en 2,4 GHz (le
# plus compatible ; l'automatique choisissait le 13, ignoré par certains
# appareils — et nmcli refuse « 0 » en changeant de bande).
BANDS = {"bg": {"label": "2,4 GHz", "channel": 6}, "a": {"label": "5 GHz", "channel": 36}}
MC_IFACE = "wlan1"
MC_UNIT = "rpicamera3-multicam-ap.service"
MC_M8S_IP = "192.168.4.2"
_switch_lock = threading.Lock()
_last_switch: dict = {}


def _run(*args: str, timeout: float = 20.0) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)


def _nm(*args: str, timeout: float = 45.0) -> subprocess.CompletedProcess:
    """nmcli en écriture : sudo -n (le service tourne sans session polkit)."""
    return _run("sudo", "-n", "nmcli", *args, timeout=timeout)


def _ipv4(dev: str) -> str | None:
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", _run("ip", "-4", "addr", "show", dev).stdout)
    return m.group(1) if m else None


def _wifi_profiles() -> list[dict]:
    out = []
    for line in _run("nmcli", "-t", "-f", "NAME,TYPE,AUTOCONNECT-PRIORITY", "connection", "show").stdout.splitlines():
        parts = line.rsplit(":", 2)
        if len(parts) != 3 or parts[1] != "802-11-wireless":
            continue
        name = parts[0].replace("\\:", ":")
        info = _run("nmcli", "-g", "802-11-wireless.mode,802-11-wireless.ssid,802-11-wireless.band,"
                    "802-11-wireless.channel", "connection", "show", name).stdout.splitlines()
        mode, ssid, band, channel = (info + ["", "", "", ""])[:4]
        out.append({"name": name, "mode": mode, "ssid": ssid, "band": band,
                    "channel": int(channel or 0), "priority": int(parts[2] or 0)})
    return out


def _ap_clients(dev: str = "wlan0") -> list[str]:
    """Voisins joignables sur dev (appareils connectés au point d'accès)."""
    ips = []
    for line in _run("ip", "neigh", "show", "dev", dev).stdout.splitlines():
        f = line.split()
        if f and f[-1] not in ("FAILED", "INCOMPLETE"):
            ips.append(f[0])
    return ips


def multicam_status() -> dict:
    """Point d'accès MULTICAM (clé USB) : présent, installé, actif, clients."""
    present = Path(f"/sys/class/net/{MC_IFACE}").exists()
    installed = Path(f"/etc/systemd/system/{MC_UNIT}").is_file()
    active = installed and _run("systemctl", "is-active", MC_UNIT).stdout.strip() in ("active", "activating")
    clients = _ap_clients(MC_IFACE) if active else []
    return {"present": present, "installed": installed, "active": active,
            "clients": clients, "m8s": MC_M8S_IP in clients}


def network_status() -> dict:
    active = _run("nmcli", "-g", "GENERAL.CONNECTION", "device", "show", "wlan0").stdout.strip()
    profiles = _wifi_profiles()
    ap = next((p for p in profiles if p["name"] == AP_PROFILE), None)
    current = next((p for p in profiles if p["name"] == active), None)
    mode = "off" if not active else ("hotspot" if current and current["mode"] == "ap" else "client")
    band = (ap or {}).get("band") or "bg"
    return {
        "mode": mode, "connection": active or None,
        "ssid": current["ssid"] if current else None,
        "wlan0_ip": _ipv4("wlan0"), "eth0_ip": _ipv4("eth0"),
        "clients": _ap_clients() if mode == "hotspot" else [],
        "hotspot": None if ap is None else {"ssid": ap["ssid"], "band": band,
                                            "band_label": BANDS.get(band, BANDS["bg"])["label"],
                                            "channel": ap["channel"]},
        "known": [p["name"] for p in profiles if p["mode"] != "ap"],
        "last_switch": dict(_last_switch),
        "multicam": multicam_status(),
    }


def _do_switch(mode: str, profile: str | None, band: str | None) -> None:
    with _switch_lock:
        time.sleep(1.0)   # laisser partir la réponse HTTP avant de couper wlan0
        t0 = time.monotonic()
        if mode == "hotspot":
            if band:
                # Bande choisie à la bascule (gardée dans le profil jusqu'au
                # prochain démarrage, où rpicamera3-net-init remet celle de
                # config.toml) ; reprise si le point d'accès tournait déjà.
                _nm("connection", "modify", AP_PROFILE, "802-11-wireless.band", band,
                    "802-11-wireless.channel", str(BANDS[band]["channel"]))
            r = _nm("-w", "30", "connection", "up", AP_PROFILE)
        else:
            if profile:
                r = _nm("-w", "40", "connection", "up", profile, "ifname", "wlan0")
            else:
                # Couper le point d'accès : NetworkManager reprend de lui-même
                # le meilleur Wi-Fi connu visible.
                r = _nm("-w", "20", "connection", "down", AP_PROFILE)
        _last_switch.clear()
        _last_switch.update({"mode": mode, "profile": profile, "band": band, "ok": r.returncode == 0,
                             "detail": (r.stderr or r.stdout).strip()[:300],
                             "seconds": round(time.monotonic() - t0, 1), "at": time.time()})
        log.info("Bascule réseau → %s : %s", mode, _last_switch)


def _is_local(request: Request) -> bool:
    """Requête de l'écran du Pi lui-même (kiosk), pas d'un appareil du réseau."""
    return bool(request.client and request.client.host in ("127.0.0.1", "::1"))


def _hotspot_credentials() -> tuple[str, str] | None:
    """(nom, mot de passe) du point d'accès, lus dans son profil NetworkManager."""
    r = _nm("-s", "-g", "802-11-wireless.ssid,802-11-wireless-security.psk",
            "connection", "show", AP_PROFILE, timeout=10.0)
    lines = r.stdout.strip().splitlines()   # un champ par ligne
    return (lines[0], lines[1]) if r.returncode == 0 and len(lines) == 2 else None


@router.get("")
async def status(request: Request) -> JSONResponse:
    st = network_status()
    # Mot de passe du point d'accès : seulement pour l'écran du Pi
    if st["hotspot"] and _is_local(request):
        cred = _hotspot_credentials()
        if cred:
            st["hotspot"]["psk"] = cred[1]
    return JSONResponse(st)


@router.get("/remote")
async def remote(request: Request) -> JSONResponse:
    """Adresses auxquelles se connecter depuis un autre appareil — affichées
    par le « mode distant » de l'écran local, avec un QR code par adresse.
    HTTPS seulement s'il est réellement servi (même condition que
    backend/__main__.py) : sans lui, pas de WebGPU dans les pages Multicam."""
    import socket
    from pathlib import Path

    import segno

    from backend.config import load_config

    api = load_config()["api"]
    https_port = int(api.get("https_port", 0) or 0)
    tls = Path(api.get("tls_dir", "/etc/rpicamera3/tls"))
    if https_port and not ((tls / "server.crt").is_file() and (tls / "server.key").is_file()):
        https_port = 0
    net = network_status()
    hosts = [(lbl, ip) for lbl, ip in (("Wi-Fi", net["wlan0_ip"]), ("Ethernet", net["eth0_ip"])) if ip]
    hosts.append(("Nom réseau", socket.gethostname() + ".local"))
    out = []
    for label, host in hosts:
        ui = f"http://{host}:{api['port']}/"
        mc = f"https://{host}:{https_port}/mc/" if https_port else f"http://{host}:{api['port']}/mc/"
        out.append({"label": label, "host": host, "ui": ui, "mc": mc,
                    "qr": segno.make(ui, error="m").svg_inline(scale=4, border=2, dark="#000", light="#fff", omitsize=True)})
    # Accès au point d'accès (nom, mot de passe, QR code Wi-Fi à scanner) :
    # seulement pour l'écran du Pi lui-même, pas pour un appareil du réseau.
    hotspot = None
    cred = _hotspot_credentials() if _is_local(request) else None
    if cred:
        ssid, psk = cred
        esc = lambda v: re.sub(r'([\\;,:"])', r"\\\1", v)   # échappement du format WIFI:
        hotspot = {"ssid": ssid, "psk": psk,
                   "qr": segno.make(f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(psk)};;", error="m")
                              .svg_inline(scale=4, border=2, dark="#000", light="#fff", omitsize=True)}
    return JSONResponse({"addresses": out, "https": bool(https_port), "network": net,
                         "hotspot": hotspot,
                         "raw_clients": getattr(request.app.state, "raw_clients", 0)})


class ModeBody(BaseModel):
    mode: Literal["hotspot", "client"]
    profile: str | None = None    # client : profil à activer (défaut : le meilleur visible)
    band: Literal["bg", "a"] | None = None   # hotspot : 2,4 GHz (bg) ou 5 GHz (a) ; défaut : celle du profil


@router.post("/mode")
async def set_mode(body: ModeBody, request: Request) -> JSONResponse:
    st = network_status()
    if body.mode == "hotspot" and st["hotspot"] is None:
        return JSONResponse({"error": "profil Rpicamera3AP absent : lancer rpicamera3-net-init"}, status_code=409)
    if body.mode == "hotspot" and st["multicam"]["active"]:
        return JSONResponse({"error": "MULTICAM actif (même adresse 192.168.4.1) : l'arrêter d'abord"},
                            status_code=409)
    if body.profile and body.profile not in st["known"]:
        return JSONResponse({"error": f"profil Wi-Fi inconnu : {body.profile}"}, status_code=404)
    if _switch_lock.locked():
        return JSONResponse({"error": "bascule déjà en cours"}, status_code=409)
    threading.Thread(target=_do_switch, args=(body.mode, body.profile, body.band), daemon=True,
                     name="net-switch").start()
    port = request.url.port or 8000
    band_label = BANDS[body.band or st["hotspot"]["band"] if st["hotspot"] else "bg"]["label"] if body.mode == "hotspot" else ""
    hint = (f"Connectez-vous au Wi-Fi « {st['hotspot']['ssid']} » ({band_label}) puis ouvrez http://192.168.4.1:{port}/"
            if body.mode == "hotspot" else
            "Retour au Wi-Fi connu ; l'interface reste joignable par l'Ethernet et l'écran local")
    return JSONResponse({"switching": body.mode, "hint": hint})


class MulticamBody(BaseModel):
    on: bool


@router.post("/multicam")
async def set_multicam(body: MulticamBody) -> JSONResponse:
    """Démarre / arrête le point d'accès MULTICAM (clé USB). wlan0 n'est pas
    touché : la réponse part normalement."""
    import asyncio

    from backend.api import routes_m8s

    mc = multicam_status()
    if body.on:
        if not mc["installed"]:
            return JSONResponse({"error": "MULTICAM non installé (voir deploy/README.md)"}, status_code=409)
        if not mc["present"]:
            return JSONResponse({"error": f"clé Wi-Fi USB absente ({MC_IFACE})"}, status_code=409)
        if network_status()["mode"] == "hotspot":
            return JSONResponse({"error": "point d'accès Rpicamera3 actif (même adresse 192.168.4.1) : "
                                          "revenir d'abord au Wi-Fi"}, status_code=409)
    r = await asyncio.to_thread(_run, "sudo", "-n", "systemctl", "start" if body.on else "stop", MC_UNIT,
                                timeout=30.0)
    if r.returncode != 0:
        return JSONResponse({"error": (r.stderr or r.stdout).strip()[:300]}, status_code=500)
    routes_m8s.reset_address()   # page Monture : rechercher le M8S (Wi-Fi d'abord) à la prochaine requête
    return JSONResponse({"multicam": body.on,
                         "hint": "MULTICAM actif : le M8S s'y connecte en une minute environ"
                                 if body.on else "MULTICAM arrêté"})
