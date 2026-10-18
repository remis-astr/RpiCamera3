"""Bascule réseau local ↔ distant (point d'accès Wi-Fi Rpicamera3).

- **local** : wlan0 client d'un Wi-Fi connu (maison) ; écran tactile, LAN.
- **distant / terrain** : wlan0 en point d'accès `Rpicamera3AP`
  (192.168.4.1, DHCP fourni par NetworkManager en mode partagé) ; téléphone,
  PC et MiniCam s'y connectent.

Le profil du point d'accès est généré par deploy/usr/local/bin/rpicamera3-net-init
(depuis config.toml [wifi]). Une bascule demandée ici depuis l'UI pose
/run/rpicamera3/hotspot-forced, qui empêche rpicamera3-wifi-watch de
revenir tout seul au Wi-Fi maison.

Basculer wlan0 coupe les clients qui passent par lui : la réponse HTTP part
d'abord, la bascule a lieu ~1 s après (thread). eth0 n'est jamais touché.
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/network")

AP_PROFILE = "Rpicamera3AP"
FORCED_FLAG = "/run/rpicamera3/hotspot-forced"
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
        info = _run("nmcli", "-g", "802-11-wireless.mode,802-11-wireless.ssid,802-11-wireless.band",
                    "connection", "show", name).stdout.splitlines()
        mode, ssid, band = (info + ["", "", ""])[:3]
        out.append({"name": name, "mode": mode, "ssid": ssid, "band": band,
                    "priority": int(parts[2] or 0)})
    return out


def _ap_clients() -> list[str]:
    """Voisins joignables sur wlan0 (appareils connectés au point d'accès)."""
    ips = []
    for line in _run("ip", "neigh", "show", "dev", "wlan0").stdout.splitlines():
        f = line.split()
        if f and f[-1] not in ("FAILED", "INCOMPLETE"):
            ips.append(f[0])
    return ips


def network_status() -> dict:
    active = _run("nmcli", "-g", "GENERAL.CONNECTION", "device", "show", "wlan0").stdout.strip()
    profiles = _wifi_profiles()
    ap = next((p for p in profiles if p["name"] == AP_PROFILE), None)
    current = next((p for p in profiles if p["name"] == active), None)
    mode = "off" if not active else ("hotspot" if current and current["mode"] == "ap" else "client")
    import os
    return {
        "mode": mode, "connection": active or None,
        "ssid": current["ssid"] if current else None,
        "wlan0_ip": _ipv4("wlan0"), "eth0_ip": _ipv4("eth0"),
        "clients": _ap_clients() if mode == "hotspot" else [],
        "hotspot": None if ap is None else {"ssid": ap["ssid"], "band": "5 GHz" if ap["band"] == "a" else "2,4 GHz"},
        "forced": os.path.exists(FORCED_FLAG),
        "known": [p["name"] for p in profiles if p["mode"] != "ap"],
        "last_switch": dict(_last_switch),
    }


def _do_switch(mode: str, profile: str | None) -> None:
    with _switch_lock:
        time.sleep(1.0)   # laisser partir la réponse HTTP avant de couper wlan0
        t0 = time.monotonic()
        if mode == "hotspot":
            _run("sudo", "-n", "install", "-d", "-m", "755", "/run/rpicamera3")
            _run("sudo", "-n", "touch", FORCED_FLAG)
            r = _nm("-w", "30", "connection", "up", AP_PROFILE)
        else:
            _run("sudo", "-n", "rm", "-f", FORCED_FLAG)
            if profile:
                r = _nm("-w", "40", "connection", "up", profile, "ifname", "wlan0")
            else:
                # Couper le point d'accès : NetworkManager reprend de lui-même
                # le meilleur Wi-Fi connu visible.
                r = _nm("-w", "20", "connection", "down", AP_PROFILE)
        _last_switch.clear()
        _last_switch.update({"mode": mode, "profile": profile, "ok": r.returncode == 0,
                             "detail": (r.stderr or r.stdout).strip()[:300],
                             "seconds": round(time.monotonic() - t0, 1), "at": time.time()})
        log.info("Bascule réseau → %s : %s", mode, _last_switch)


@router.get("")
async def status() -> JSONResponse:
    return JSONResponse(network_status())


class ModeBody(BaseModel):
    mode: Literal["hotspot", "client"]
    profile: str | None = None    # client : profil à activer (défaut : le meilleur visible)


@router.post("/mode")
async def set_mode(body: ModeBody, request: Request) -> JSONResponse:
    st = network_status()
    if body.mode == "hotspot" and st["hotspot"] is None:
        return JSONResponse({"error": "profil Rpicamera3AP absent : lancer rpicamera3-net-init"}, status_code=409)
    if body.profile and body.profile not in st["known"]:
        return JSONResponse({"error": f"profil Wi-Fi inconnu : {body.profile}"}, status_code=404)
    if _switch_lock.locked():
        return JSONResponse({"error": "bascule déjà en cours"}, status_code=409)
    threading.Thread(target=_do_switch, args=(body.mode, body.profile), daemon=True,
                     name="net-switch").start()
    port = request.url.port or 8000
    hint = (f"Connectez-vous au Wi-Fi « {st['hotspot']['ssid']} » puis ouvrez http://192.168.4.1:{port}/"
            if body.mode == "hotspot" else
            "Retour au Wi-Fi connu ; l'interface reste joignable par l'Ethernet et l'écran local")
    return JSONResponse({"switching": body.mode, "hint": hint})
