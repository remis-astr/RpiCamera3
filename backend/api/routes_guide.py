"""Contrat de guidage compatible M8S-AstroCtrl.

m8s-ctrl (guidecam.py) consomme aujourd'hui Multicam/MiniCam via une route
HTTP brute — pas WebSocket, mesuré ~6x plus rapide sur le lien USB-gadget
(~20 Mo/s vs ~3,4 Mo/s) — et un canal WebSocket séparé pour les réglages
de pose. Pour que Rpicamera3 puisse se substituer à Multicam dans cette
infra SANS changement côté M8S, on expose exactement le même contrat :

- GET /guide/frame : RAW empaqueté brut (jamais dépaqueté côté serveur),
  métadonnées dans des en-têtes HTTP, corps = octets bruts.
- WS /ws/control : set_exposure / set_gain (jamais via /guide/frame).

Effet de bord requis : toute requête sur /guide/frame met en pause la
boucle de preview JPEG pendant GUIDE_HOLD_S secondes, pour ne pas voler de
CPU au Pi pendant une session de guidage.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Request, Response, WebSocket, WebSocketDisconnect

router = APIRouter()

GUIDE_HOLD_S = 10.0


@router.get("/guide/frame")
async def guide_frame(request: Request) -> Response:
    camera = request.app.state.camera
    request.app.state.guide_hold_until = time.monotonic() + GUIDE_HOLD_S

    frame = camera.capture_raw_packed()  # (bytes, FrameMeta) — voir controller.py
    payload, meta = frame

    headers = {
        "X-Width": str(meta.width),
        "X-Height": str(meta.height),
        "X-Stride": str(meta.stride),
        "X-Bits": str(meta.bits),
        "X-Bayer": meta.bayer,
        "X-Raw-Mode": meta.raw_mode,
        "X-Binned": "1" if meta.binned else "0",
        "X-Sensor": meta.sensor,
        "X-Exposure-Us": str(meta.exposure_us),
        "X-Gain": str(meta.gain),
        "X-Sensor-Timestamp-Ns": str(meta.sensor_timestamp_ns),
        "X-Wall-Time": str(meta.wall_time),
    }
    return Response(content=payload, media_type="application/octet-stream", headers=headers)


def guide_hold_active(request: Request) -> bool:
    until = getattr(request.app.state, "guide_hold_until", 0.0)
    return time.monotonic() < until


@router.websocket("/ws/control")
async def ws_control(websocket: WebSocket) -> None:
    await websocket.accept()
    camera = websocket.app.state.camera
    try:
        while True:
            msg = await websocket.receive_json()
            action = msg.get("action")
            if action == "set_exposure":
                camera.set_exposure_us(int(msg["exposure_us"]))
            elif action == "set_gain":
                camera.set_gain(float(msg["gain"]))
            await websocket.send_json({"ok": True, "action": action})
    except WebSocketDisconnect:
        pass
