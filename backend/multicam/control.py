"""Canal de réglages /ws/control et routes /system/* au protocole Multicam
(api/routes_control.py), pour ses pages Live/Lucky Stack.

Commandes reprises : ping, set_gain, set_exposure, set_wb, set_mode, status
(INDI, timelapse et réglages ISP de Multicam ne sont pas portés). L'ancienne
forme {"action": ...} de Rpicamera3 reste acceptée — aucun client connu
(la M8S ne lit que /guide/frame), gardée par prudence.
"""
from __future__ import annotations

import json
import logging
import subprocess
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel

log = logging.getLogger(__name__)
router = APIRouter()

_CLOCK_SKEW_TOLERANCE_S = 5.0
# Heure reçue d'un navigateur depuis le démarrage (pas de RTC fiable ni de
# NTP sur le terrain : chaque page Multicam envoie l'heure du navigateur).
_client_synced = False
# Heure reçue d'un navigateur d'un AUTRE appareil (téléphone, PC) : celle de
# l'écran du Pi n'est que l'horloge du Pi relue. Seule celle-là (ou NTP) est
# transmise au M8S par backend/api/routes_m8s.py.
_remote_synced = False


def clock_trusted() -> bool:
    """Heure du Pi sûre : NTP, ou donnée par le navigateur d'un autre appareil."""
    if _remote_synced:
        return True
    return subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                          capture_output=True, text=True).stdout.strip() == "yes"


def _health() -> dict[str, Any]:
    """Température CPU et alarme de sous-tension (barre d'état des pages)."""
    out: dict[str, Any] = {"cpu_temp_c": None, "undervoltage": None}
    try:
        out["cpu_temp_c"] = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except (OSError, ValueError):
        pass
    for hw in Path("/sys/class/hwmon").glob("hwmon*"):
        try:
            if (hw / "name").read_text().strip() == "rpi_volt":
                out["undervoltage"] = (hw / "in0_lcrit_alarm").read_text().strip() == "1"
        except OSError:
            pass
    return out


def _handle(camera: Any, msg: dict[str, Any], app: Any) -> dict[str, Any]:
    cmd = msg.get("cmd")
    if cmd is None:   # ancienne forme Rpicamera3
        action = msg.get("action")
        if action == "set_exposure":
            camera.set_exposure_us(int(msg["exposure_us"]))
        elif action == "set_gain":
            camera.set_gain(float(msg["gain"]))
        return {"ok": True, "action": action}
    if cmd == "ping":
        return {"cmd": "pong"}
    if cmd == "set_gain":
        camera.set_gain(float(msg["value"]))
        return {"cmd": "ack", "gain": camera.gain, "hcg": getattr(camera, "hcg", False)}
    if cmd == "set_exposure":
        camera.set_exposure_us(int(float(msg["value_ms"]) * 1000))
        return {"cmd": "ack", "exposure_us": camera.exposure_us, "exposure_ms": camera.exposure_us / 1000}
    if cmd == "set_wb":
        camera.set_wb(float(msg["red"]), float(msg["blue"]))
        return {"cmd": "ack", "wb_red": camera.wb_red, "wb_blue": camera.wb_blue}
    if cmd == "set_mode":
        try:
            camera.set_mode(str(msg["value"]))
        except ValueError as e:
            return {"cmd": "error", "detail": str(e)}
        return {"cmd": "ack", "raw_mode": camera.raw_mode}
    if cmd == "status":
        return {"cmd": "status", **camera.status(),
                "camera_error": getattr(app.state, "camera_error", None)}
    return {"cmd": "error", "detail": f"commande inconnue : {cmd}"}


@router.websocket("/ws/control")
async def ws_control(websocket: WebSocket) -> None:
    await websocket.accept()
    camera = websocket.app.state.camera
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_text(json.dumps({"cmd": "error", "detail": "invalid json"}))
                continue
            try:
                resp = _handle(camera, msg, websocket.app)
            except Exception as e:
                log.error("/ws/control %r : %s", msg.get("cmd") or msg.get("action"), e)
                resp = {"cmd": "error", "detail": str(e)}
            await websocket.send_text(json.dumps(resp))
    except WebSocketDisconnect:
        pass


@router.get("/api/gain_info")
async def gain_info(request: Request) -> JSONResponse:
    """Plafond du gain et bascule LCG/HCG (gain_badge.js des pages Multicam) :
    gain effectif, hcg null si le driver n'a pas la bascule."""
    camera = request.app.state.camera
    thr = camera.profile.hcg_threshold if camera.hcg_available else None
    return JSONResponse({"gain": camera.gain, "gain_max": camera.gain_max,
                         "hcg": {"threshold": thr, "active": bool(camera.hcg)} if thr else None})


@router.get("/system/health")
async def system_health() -> dict[str, Any]:
    return _health()


@router.get("/system/name")
async def system_name() -> JSONResponse:
    from backend.config import load_config
    return JSONResponse({"name": load_config()["ui"]["name"]})


@router.get("/system/time")
async def system_time_status() -> JSONResponse:
    synced = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                            capture_output=True, text=True).stdout.strip() == "yes"
    return JSONResponse({"ok": True, "synchronized": synced, "client_synced": _client_synced,
                         "epoch_ms": round(time.time() * 1000)})


class _TimeBody(BaseModel):
    epoch_ms: int


@router.post("/system/time")
async def system_time_set(body: _TimeBody, request: Request) -> JSONResponse:
    """Met l'horloge du Pi à l'heure du navigateur si l'écart dépasse 5 s
    (comme Multicam : pas d'Internet au jardin)."""
    global _client_synced, _remote_synced
    client_s = body.epoch_ms / 1000
    if abs(client_s - time.time()) <= _CLOCK_SKEW_TOLERANCE_S:
        resp = {"ok": True, "action": "unchanged"}
    else:
        try:
            subprocess.run(["sudo", "-n", "date", "-s", f"@{client_s:.3f}"], check=True, capture_output=True)
        except subprocess.CalledProcessError as e:
            return JSONResponse({"ok": False, "detail": e.stderr.decode().strip()}, status_code=500)
        log.info("Horloge système réglée sur le navigateur : epoch %.3f", client_s)
        resp = {"ok": True, "action": "set", "epoch_ms": round(time.time() * 1000)}
    _client_synced = True
    if request.client and request.client.host not in ("127.0.0.1", "::1"):
        _remote_synced = True
    return JSONResponse(resp)
